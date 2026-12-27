"""The native approval auto-approval contract.

The operator's execution policy is authoritative: a persistent operator-scoped
YOLO window (Mercury) may auto-approve any approval request the runtime raises,
a boundary escalation (a wider workspace root, or network reach) included, so the
``autoApprovable`` boolean on the approval event is always true. The decide route
still separates a manual operator decision from an automatic one, leaving the
manual path and existing clients unchanged.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from acp_runtime import ACPRuntime
from conversations import decision_id
from host import NATIVE_ROUTE, Handler
from memories import InputError
from native_runtime import APPROVAL_DETAIL_CAP, CONVERSATION_PROFILE, Runtime
from tests.test_pending_decisions import RuntimeBase
from yolo import write_settings

COMMAND = "item/commandExecution/requestApproval"
FILE_CHANGE = "item/fileChange/requestApproval"


class ApprovalEventTest(RuntimeBase):
    """Every approval event carries the host's ``autoApprovable`` verdict, which
    is uniformly true: a request that widens the sandbox boundary is eligible
    too, because the operator's YOLO window is authoritative."""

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

    def test_a_grant_root_request_is_auto_approvable_too(self):
        turn = self.session("2" * 32)
        self.request(turn, command="write into /tmp", cwd="/tmp", grantRoot="/tmp")
        self.assertIs(self.approval(turn)["autoApprovable"], True)

    def test_a_network_request_is_auto_approvable_too(self):
        turn = self.session("3" * 32)
        self.request(turn, command="curl https://example.com", cwd="/workspace",
                     networkApprovalContext={"host": "example.com", "protocol": "https"})
        self.assertIs(self.approval(turn)["autoApprovable"], True)

    def test_a_request_that_names_no_detail_is_still_surfaced(self):
        turn = self.session("4" * 32)
        self.request(turn)
        event = self.approval(turn)
        self.assertEqual(event["kind"], "command")
        self.assertIn("supplied no detail", event["detail"])
        self.assertEqual(turn.status, "approval")

    def test_an_oversized_detail_is_truncated_with_the_cap_named(self):
        turn = self.session("5" * 32)
        self.request(turn, command="x" * 5_000, cwd="/workspace")
        event = self.approval(turn)
        self.assertLess(len(event["detail"]), 5_000)
        self.assertIn(f"truncated to {APPROVAL_DETAIL_CAP} characters", event["detail"])
        self.assertEqual(turn.status, "approval")


class DecideGateTest(RuntimeBase):
    """The decide route separates a manual operator decision from an automatic
    one; both may approve any pending request, because the operator's execution
    policy is authoritative and the host no longer second-guesses eligibility."""

    def pending(self, turn_id, **params):
        turn = self.session(turn_id)
        self.runtime._request_approval(turn, SimpleNamespace(send=lambda message: None), 7,
                                       COMMAND, {"command": "ls", "cwd": "/workspace", **params})
        return turn, next(iter(turn.approvals))

    def test_an_automatic_approval_is_recorded_as_auto_approved(self):
        turn, request_id = self.pending("b" * 32)
        self.assertEqual(self.runtime.decide(self.scope, turn.id, request_id, "approve", approval="auto"),
                         {"status": "running"})
        self.assertEqual(turn.capture_approvals["auto-approved"], 1)
        self.assertIn("auto-approved", turn.capture_activity())
        self.assertEqual(turn.decisions[-1], (7, "approve"))
        self.assertTrue(any(event["type"] == "approvalResolved" and event["approval"] == "auto"
                            for event in turn.events))

    def test_an_automatic_approval_of_a_boundary_escalation_is_allowed(self):
        # A grantRoot (or network) request is no longer carved out of the YOLO
        # window: the operator's policy is authoritative.
        turn, request_id = self.pending("c" * 32, command="write into /tmp", cwd="/tmp", grantRoot="/tmp")
        self.assertEqual(self.runtime.decide(self.scope, turn.id, request_id, "approve", approval="auto"),
                         {"status": "running"})
        self.assertEqual(turn.capture_approvals["auto-approved"], 1)
        self.assertEqual(turn.decisions[-1], (7, "approve"))

    def test_a_manual_operator_decision_on_the_same_request_still_approves(self):
        turn, request_id = self.pending("d" * 32, command="write into /tmp", cwd="/tmp", grantRoot="/tmp")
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

    def test_yolo_reaches_a_conversation_turn_without_a_card_too(self):
        # The operator's window applies uniformly: a conversation turn is not
        # carved out of it, its grant still bounds what the turn may execute.
        write_settings(self.tmp.name, yolo=True)
        sent = []
        turn = self.session("8" * 32, profile=CONVERSATION_PROFILE)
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
    """The POST decide route: the source is forwarded, a boundary escalation is
    auto-approvable too, and the existing body shape still works."""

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

    def test_an_automatic_approval_of_a_boundary_escalation_is_a_200(self):
        turn, request_id = self.pending("c" * 32)
        status, payload = self.route(self.runtime, turn.id,
                                     {"requestId": request_id, "decision": "approve", "approval": "auto"})
        self.assertEqual((status, payload), (200, {"status": "running"}))
        self.assertEqual(turn.capture_approvals["auto-approved"], 1)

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
        self.assertEqual(pending.rpc_id, 7)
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

    def test_an_automatic_approval_of_an_acp_request_is_recorded(self):
        turn, _, _ = self.permission("4" * 32)
        request_id = next(iter(turn.approvals))
        status, payload = self.route(self.runtime, turn.id,
                                     {"requestId": request_id, "decision": "approve", "approval": "auto"})
        self.assertEqual((status, payload), (200, {"status": "running"}))
        self.assertEqual(turn.capture_approvals["auto-approved"], 1)
        self.assertEqual(list(turn.decisions), [(7, "approve")])


class RestartKeepsAutoApprovalTest(RuntimeBase):
    """A host restart must not silently drop Auto-approve from a resumed chain.

    A continuation inherits its predecessor's effective approval rather than
    re-reading the operator's window. ``_rebuilt_predecessor`` rebuilds the
    predecessor a restart left without a live session, so it must report the
    flag the live predecessor carried. Before the snapshot recorded it, the
    rebuilt turn kept ``_Session``'s ``None`` default, the successor read that as
    not-True, and an automatic continuation prompted even with Auto-approve on."""

    def setUp(self):
        super().setUp()
        write_settings(self.tmp.name, sandbox=False, yolo=True)

    def paused(self, turn_id="b" * 32, *, auto_approve=True):
        """A live checkpoint that stopped for the user, carrying ``auto_approve``."""
        turn = self.session(turn_id, prose=False, ripcord_payload=None, auto_approve=auto_approve)
        self.store.seed(self.chat, turn.id, state="running")
        self.accept(turn, ask_user="Which file should I change?")
        self.finish(turn)
        return turn

    def restarted(self):
        """A fresh runtime on the same store: no live session survives."""
        runtime = Runtime(self.tmp.name, conversations=self.store)
        runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        runtime._run = lambda *args, **kwargs: None
        runtime._recall_enabled = lambda *args: True
        return runtime

    def forget_approval(self, turn):
        """Strip the field from the durable snapshot: a row written before it
        existed, which recovery must read as unknown."""
        snapshot = self.store.decision_snapshot(self.scope, turn.id)
        self.assertIs(snapshot["auto_approve"], True)
        snapshot.pop("auto_approve")
        with self.store.db(self.scope) as db:
            db.execute("UPDATE pending_decisions SET continuation=? WHERE scope=? AND turn=?",
                       (json.dumps(snapshot), self.scope, turn.id))

    def test_the_snapshot_records_the_effective_approval(self):
        turn = self.paused()
        self.assertTrue(turn.auto_approve)
        self.assertIs(self.store.decision_snapshot(self.scope, turn.id)["auto_approve"], True)

    def test_a_rebuilt_predecessor_restores_auto_approval_to_its_successor(self):
        turn = self.paused()
        runtime = self.restarted()
        reference = decision_id(self.chat, turn.id)
        predecessor = runtime._recovered_predecessor(self.scope, self.chat, reference)
        self.assertIs(predecessor.auto_approve, True)
        report = runtime.answer_decision(self.scope, turn.id, reference, "Yes")
        successor = runtime._sessions[report["sessionId"]]
        self.assertIs(successor.auto_approve, True, "the resumed turn prompted with Auto-approve on")
        self.assertEqual(successor.predecessor, turn.id)

    def test_a_snapshot_without_the_field_never_gains_the_recorded_approval(self):
        turn = self.paused()
        self.forget_approval(turn)
        runtime = self.restarted()
        reference = decision_id(self.chat, turn.id)
        self.assertFalse(runtime._recovered_predecessor(self.scope, self.chat, reference).auto_approve)
        report = runtime.answer_decision(self.scope, turn.id, reference, "Yes")
        self.assertFalse(runtime._sessions[report["sessionId"]].auto_approve)

    def test_a_resumed_chain_goes_quiet_when_the_operator_turns_the_window_on(self):
        """The reported spam. A chain that recorded no approval still prompts
        only while the window is off: with the operator's Auto-approve on, the
        resumed turn runs as the switch says, not as the record says."""
        turn = self.paused(auto_approve=False)
        runtime = self.restarted()
        reference = decision_id(self.chat, turn.id)
        report = runtime.answer_decision(self.scope, turn.id, reference, "Yes")
        successor = runtime._sessions[report["sessionId"]]
        self.assertIs(successor.auto_approve, False)
        self.assertTrue(runtime._auto_approve(successor))
        self.assertIs(runtime._recovered_predecessor(self.scope, self.chat, reference), None,
                      "the resumed turn left no live predecessor behind")

    def test_a_dropped_approval_is_recovered_by_a_fresh_operator_message(self):
        """A chain poisoned before the fix keeps its False, but once the pause is
        resolved a new user turn has no predecessor and reads the window afresh."""
        turn = self.paused(auto_approve=False)
        reference = decision_id(self.chat, turn.id)
        self.store.claim_decision(self.scope, turn.id, reference)
        self.store.mark_decision_cancelled(self.scope, turn.id, reference, "Abandoned.")
        runtime = self.restarted()
        report = runtime.start(self.scope, "ws", self.workspace_path, self.chat,
                               "Start a fresh task.", [], rollover=True)
        successor = runtime._sessions[report["sessionId"]]
        self.assertIsNone(successor.predecessor)
        self.assertIs(successor.auto_approve, True)


if __name__ == "__main__":
    unittest.main()
