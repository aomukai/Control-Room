"""The native approval auto-approval contract.

The host determines, per native approval request, whether a persistent
operator-scoped YOLO window (Mercury) may auto-approve it: the ``autoApprovable``
boolean on the approval event. It defaults to false and is true only for an
ordinary, in-boundary tool approval — keyed on the host-known approval method and
the runtime's own boundary-escalation declarations, never on the request's prose
or command text. The decide route then separates a manual operator decision from
an automatic one, refusing the automatic path for anything the host did not mark
eligible while leaving the manual path and existing clients unchanged.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from acp_runtime import ACPRuntime
from host import NATIVE_ROUTE, Handler
from memories import InputError
from native_runtime import (
    BOUNDARY_ESCALATIONS, CONVERSATION_PROFILE, auto_approvable,
)
from tests.test_pending_decisions import RuntimeBase
from yolo import write_settings

COMMAND = "item/commandExecution/requestApproval"
FILE_CHANGE = "item/fileChange/requestApproval"


class AutoApprovablePolicyTest(unittest.TestCase):
    """The verdict is a pure function of host-known structure, not of any field a
    model or client could set to claim its own request is safe."""

    def test_an_ordinary_tool_approval_is_eligible(self):
        self.assertTrue(auto_approvable(COMMAND, {"command": "ls -la", "cwd": "/workspace"}))
        self.assertTrue(auto_approvable(FILE_CHANGE, {"reason": "apply patch"}))

    def test_an_unknown_method_is_never_eligible(self):
        for method in ("item/permissions/requestApproval", "", None):
            self.assertFalse(auto_approvable(method, {}), method)

    def test_a_malformed_request_is_never_eligible(self):
        self.assertFalse(auto_approvable(COMMAND, None))
        self.assertFalse(auto_approvable(COMMAND, "ls -la"))

    def test_a_boundary_escalation_is_a_mandatory_human_confirmation(self):
        escalations = {"grantRoot": "/etc",
                       "networkApprovalContext": {"host": "example.com", "protocol": "https"}}
        for field in BOUNDARY_ESCALATIONS:
            self.assertFalse(auto_approvable(COMMAND, {"command": "x", field: escalations[field]}), field)

    def test_an_empty_escalation_field_keeps_eligibility(self):
        self.assertTrue(auto_approvable(COMMAND, {"command": "ls", "grantRoot": "",
                                                  "networkApprovalContext": None}))

    def test_command_text_that_reads_like_escalation_does_not_change_the_verdict(self):
        self.assertTrue(auto_approvable(COMMAND, {"command": "rm -rf / --no-preserve-root"}))


class ApprovalEventTest(RuntimeBase):
    """The approval event carries the host's own verdict; a request that widens
    the sandbox boundary is marked a mandatory human confirmation."""

    def request(self, turn, method=COMMAND, **params):
        self.runtime._request_approval(turn, SimpleNamespace(send=lambda message: None), 7, method, params)

    def approval(self, turn):
        return [event for event in turn.events if event["type"] == "approval"][-1]

    def test_an_ordinary_approval_is_marked_auto_approvable(self):
        turn = self.session("1" * 32)
        self.request(turn, command="ls -la", cwd="/workspace")
        event = self.approval(turn)
        self.assertEqual(event["kind"], "command")
        self.assertIs(event["autoApprovable"], True)

    def test_a_grant_root_request_is_not_auto_approvable(self):
        turn = self.session("2" * 32)
        self.request(turn, command="write into /tmp", cwd="/tmp", grantRoot="/tmp")
        self.assertIs(self.approval(turn)["autoApprovable"], False)

    def test_a_network_request_is_not_auto_approvable(self):
        turn = self.session("3" * 32)
        self.request(turn, command="curl https://example.com", cwd="/workspace",
                     networkApprovalContext={"host": "example.com", "protocol": "https"})
        self.assertIs(self.approval(turn)["autoApprovable"], False)


class DecideGateTest(RuntimeBase):
    """The runtime refuses an automatic approval of a non-eligible request, keeps
    it pending for a human, and never widens what a manual decision may approve."""

    def pending(self, turn_id, *, auto=True, **params):
        turn = self.session(turn_id)
        if auto:
            self.runtime._request_approval(turn, SimpleNamespace(send=lambda message: None), 7,
                                           COMMAND, {"command": "ls", "cwd": "/workspace", **params})
        else:
            self.runtime._request_approval(turn, SimpleNamespace(send=lambda message: None), 7,
                                           COMMAND, {"command": "write", "cwd": "/tmp",
                                                     "grantRoot": "/tmp", **params})
        request_id = next(iter(turn.approvals))
        return turn, request_id

    def test_an_eligible_request_is_auto_approved_and_recorded_as_such(self):
        turn, request_id = self.pending("b" * 32)
        self.assertEqual(self.runtime.decide(self.scope, turn.id, request_id, "approve", approval="auto"),
                         {"status": "running"})
        self.assertEqual(turn.capture_approvals["auto-approved"], 1)
        self.assertIn("auto-approved", turn.capture_activity())
        self.assertEqual(turn.decisions[-1], (7, "approve"))
        self.assertTrue(any(event["type"] == "approvalResolved" and event["approval"] == "auto"
                            for event in turn.events))

    def test_an_automatic_approval_of_a_mandatory_confirmation_is_refused_server_side(self):
        turn, request_id = self.pending("c" * 32, auto=False)
        with self.assertRaisesRegex(ValueError, "requires a human operator"):
            self.runtime.decide(self.scope, turn.id, request_id, "approve", approval="auto")
        # Refused before it was consumed: the request is still pending, and no
        # approval was sent to the runtime.
        self.assertEqual(turn.status, "approval")
        self.assertIn(request_id, turn.approvals)
        self.assertEqual(list(turn.decisions), [])
        self.assertEqual(turn.capture_approvals, {})

    def test_a_manual_operator_decision_on_the_same_request_still_approves(self):
        turn, request_id = self.pending("d" * 32, auto=False)
        self.assertEqual(self.runtime.decide(self.scope, turn.id, request_id, "approve"),
                         {"status": "running"})
        self.assertEqual(turn.capture_approvals["approved"], 1)
        self.assertEqual(turn.decisions[-1], (7, "approve"))

    def test_an_explicit_operator_source_is_the_default_for_existing_callers(self):
        turn, request_id = self.pending("e" * 32)
        self.runtime.decide(self.scope, turn.id, request_id, "approve", approval="operator")
        self.assertEqual(turn.capture_approvals["approved"], 1)

    def test_an_automatic_decision_cannot_decline(self):
        turn, request_id = self.pending("f" * 32)
        with self.assertRaisesRegex(ValueError, "can only approve"):
            self.runtime.decide(self.scope, turn.id, request_id, "decline", approval="auto")
        self.assertIn(request_id, turn.approvals)

    def test_an_unknown_source_is_refused(self):
        turn, request_id = self.pending("0" * 32)
        with self.assertRaisesRegex(ValueError, "operator or auto"):
            self.runtime.decide(self.scope, turn.id, request_id, "approve", approval="robot")
        # The request is untouched, so a stale or lying label cannot consume it.
        self.assertIn(request_id, turn.approvals)

    def test_a_conversation_turn_can_still_be_auto_approved(self):
        # Mercury drives a conversation turn; YOLO is its own operator-scoped
        # window, so an eligible request is auto-approvable there too.
        turn, request_id = self.pending("a" * 32)
        turn.profile = CONVERSATION_PROFILE
        self.runtime.decide(self.scope, turn.id, request_id, "approve", approval="auto")
        self.assertEqual(turn.capture_approvals["auto-approved"], 1)

    def test_a_resolved_request_expires_by_rpc_id_and_frees_the_session(self):
        turn, request_id = self.pending("9" * 32)
        self.runtime._notification(turn, "serverRequest/resolved", {"requestId": 7})
        self.assertNotIn(request_id, turn.approvals)
        self.assertEqual(turn.status, "running")

    def test_ide_yolo_still_answers_without_a_card(self):
        write_settings(self.tmp.name, yolo=True)
        sent = []
        turn = self.session("7" * 32)
        self.runtime._request_approval(turn, SimpleNamespace(send=sent.append), 7, COMMAND,
                                       {"command": "ls", "cwd": "/workspace"})
        self.assertEqual(sent, [{"id": 7, "result": {"decision": "approve"}}])
        self.assertEqual(turn.approvals, {})


class _DecideRoute(RuntimeBase):
    """Drive the real POST decide route through the host ``Handler``."""

    def route(self, runtime_ref, session_id, body):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(
            library=self.store.library, conversations=self.store,
            agents=SimpleNamespace(owns=lambda scope, sid: runtime_ref))
        handler.json = Mock()
        handler.command = "POST"
        handler.body = lambda required=(), optional=(): body
        path = f"/api/mycelia/{self.scope}/native/{session_id}/decide"

        def dispatch():
            try:
                handler.native(NATIVE_ROUTE.fullmatch(path), SimpleNamespace(path=path, query=""))
            except ValueError as error:
                raise InputError(str(error)) from error

        handler.dispatch = dispatch
        handler.handle_request()
        return handler.json.call_args.args


class DecideRouteTest(_DecideRoute):
    """The POST decide route: the source is forwarded, refused eligibility maps to
    the boundary's 400, and the existing body shape still works."""

    def pending(self, turn_id):
        turn = self.session(turn_id)
        self.runtime._request_approval(turn, SimpleNamespace(send=lambda message: None), 7,
                                       COMMAND, {"command": "write", "cwd": "/tmp", "grantRoot": "/tmp"})
        return turn, next(iter(turn.approvals))

    def test_the_route_forwards_the_approval_source(self):
        turn, request_id = self.pending("b" * 32)
        status, payload = self.route(self.runtime, turn.id,
                                     {"requestId": request_id, "decision": "approve", "approval": "operator"})
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "running"})

    def test_an_automatic_approval_of_a_non_eligible_request_is_a_400(self):
        turn, request_id = self.pending("c" * 32)
        status, payload = self.route(self.runtime, turn.id,
                                     {"requestId": request_id, "decision": "approve", "approval": "auto"})
        self.assertEqual(status, 400)
        self.assertIn("requires a human operator", payload["error"])
        self.assertIn(request_id, turn.approvals)

    def test_the_existing_body_shape_still_decides(self):
        turn, request_id = self.pending("d" * 32)
        status, _ = self.route(self.runtime, turn.id, {"requestId": request_id, "decision": "approve"})
        self.assertEqual(status, 200)
        self.assertEqual(turn.capture_approvals["approved"], 1)

    def test_an_unknown_source_is_a_400(self):
        turn, request_id = self.pending("e" * 32)
        status, _ = self.route(self.runtime, turn.id,
                               {"requestId": request_id, "decision": "approve", "approval": "robot"})
        self.assertEqual(status, 400)


class _Sent:
    """A minimal ACP transport that records every answer the host sends."""

    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message)


class AcpApprovalTest(_DecideRoute):
    """The ACP / Oh My Pi approval producer over the real decide route.

    The regression f2827a2 introduced: the shared ``decide`` route moved to the
    frozen ``_Approval`` representation, but this producer still stored a bare
    RPC id, so a decide raised ``AttributeError`` after consuming the request.
    These drive the actual ``session/request_permission`` handler and the actual
    HTTP decide route — never a hand-built pending approval — and prove the
    decision reaches the waiting agent."""

    def setUp(self):
        super().setUp()
        self.runtime = ACPRuntime(Path(self.tmp.name).resolve(), self.store, {
            "id": "acp-test", "name": "Test ACP", "command": "/bin/true",
            "args": [], "settings": [], "mounts": [], "env": {}})

    def permission(self, turn_id, *, title="Run ls -la", **params):
        turn = self.session(turn_id)
        turn.started_turn, turn.thread_id = True, "thread-1"
        server, permissions = _Sent(), {}
        message = {"id": 7, "method": "session/request_permission",
                   "params": {"sessionId": turn.thread_id, "toolCall": {"title": title},
                              "options": [{"kind": "allow_once", "optionId": "allow"},
                                          {"kind": "reject_once", "optionId": "reject"}],
                              **params}}
        self.runtime._request_permission(turn, server, message, permissions)
        return turn, server, permissions

    def test_the_producer_records_the_shared_approval_representation(self):
        turn, _, permissions = self.permission("1" * 32)
        request_id = next(iter(turn.approvals))
        pending = turn.approvals[request_id]
        self.assertEqual((pending.rpc_id, pending.auto_approvable), (7, True))
        self.assertEqual(permissions, {7: {"allow_once": "allow", "reject_once": "reject"}})
        event = [e for e in turn.events if e["type"] == "approval"][-1]
        self.assertEqual(event["kind"], "Agent tool")
        self.assertEqual(event["detail"], "Run ls -la")
        self.assertIs(event["autoApprovable"], True)
        self.assertEqual(turn.status, "approval")

    def test_the_http_decide_route_resolves_and_delivers_an_acp_approval(self):
        turn, server, permissions = self.permission("2" * 32)
        request_id = next(iter(turn.approvals))
        status, payload = self.route(self.runtime, turn.id,
                                     {"requestId": request_id, "decision": "approve"})
        self.assertEqual((status, payload), (200, {"status": "running"}))
        self.assertNotIn(request_id, turn.approvals)
        self.assertEqual(list(turn.decisions), [(7, "approve")])
        self.assertTrue(any(event["type"] == "approvalResolved" and event["requestId"] == request_id
                            and event["decision"] == "approve" and event["approval"] == "operator"
                            for event in turn.events))
        self.runtime._flush_decisions(turn, server, permissions)
        self.assertEqual(server.sent, [{"id": 7, "result": {"outcome": {
            "outcome": "selected", "optionId": "allow"}}}])

    def test_a_decline_reaches_the_agent_as_a_rejection(self):
        turn, server, permissions = self.permission("3" * 32)
        request_id = next(iter(turn.approvals))
        status, _ = self.route(self.runtime, turn.id, {"requestId": request_id, "decision": "decline"})
        self.assertEqual(status, 200)
        self.runtime._flush_decisions(turn, server, permissions)
        self.assertEqual(server.sent, [{"id": 7, "result": {"outcome": {
            "outcome": "selected", "optionId": "reject"}}}])

    def test_an_automatic_approval_of_an_acp_request_is_gated_and_recorded(self):
        turn, _, _ = self.permission("4" * 32)
        request_id = next(iter(turn.approvals))
        status, payload = self.route(self.runtime, turn.id,
                                     {"requestId": request_id, "decision": "approve", "approval": "auto"})
        self.assertEqual((status, payload), (200, {"status": "running"}))
        self.assertEqual(turn.capture_approvals["auto-approved"], 1)
        self.assertEqual(list(turn.decisions), [(7, "approve")])


if __name__ == "__main__":
    unittest.main()
