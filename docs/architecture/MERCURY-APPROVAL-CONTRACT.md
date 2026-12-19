# Mercury approval contract — host-determined auto-approval and the decide route

Scope: the wire contract a Mercury client uses to answer a turn's approval
request — the native (Codex) contract and the ACP / Oh My Pi permission contract
share it — including its persistent, operator-scoped YOLO window. The host
exposes `requestId`, `kind` and `detail`; this document adds the authoritative
`autoApprovable` verdict on the approval event and the `approval` source on the
decision request. It is the surface a Mercury client depends on to decide, itself,
which approvals an operator's timed YOLO window may grant and which must wait for
a human.

Evidence base: `personal/native_runtime.py` (`auto_approvable`,
`declared_escalation`, `Runtime._request_approval`, `Runtime.decide`),
`personal/acp_runtime.py` (`acp_auto_approvable`,
`ACPRuntime._request_permission`) and `personal/host.py` (the
`…/native/{turn}/decide` route), with the regression tests in
`personal/tests/test_auto_approval.py`.

## The approval event

A pending approval is streamed to the client as an `approval` event on the turn's
event feed (`GET …/native/{turn}/events`):

```json
{
  "type": "approval",
  "requestId": "<hex>",
  "kind": "command" | "file change",
  "detail": "command · ls -la\ncwd · /workspace",
  "autoApprovable": true
}
```

- `requestId` — opaque; the value to send back on the decide route.
- `kind`, `detail` — the operation and its display fields, as before.
- `autoApprovable` — **the host's own verdict**, a boolean. It defaults to
  `false` and is `true` only for an approval the host positively recognises as an
  ordinary tool approval, safe for a persistent operator-scoped YOLO window to
  grant. It is determined by host policy from the request's host-known approval
  method plus the runtime's own structural boundary-escalation declarations — see
  below. It is never derived from the model's prose, from command text, or from
  any field a client or model can set to claim its request is safe.

A decision the client makes does not change the pending event's verdict; a new
request is resolved anew.

### Host policy behind `autoApprovable`

- The approval method must be a host-known ordinary operation
  (`item/commandExecution/requestApproval`, `item/fileChange/requestApproval`).
  Any other or future method is **not** eligible until the host adds it.
- The request must not declare a boundary escalation. A `grantRoot` (a wider
  workspace root) or a `networkApprovalContext` (network reach) makes the request
  a **mandatory human confirmation**: `autoApprovable` is `false`.
- The sandbox is unchanged. The escalation fields only ever *remove* eligibility;
  a client cannot add or fake them to gain an approval, and the runtime's sandbox
  still enforces the real boundary regardless of who answered the prompt.

An ACP / Oh My Pi runtime's approval is the `session/request_permission` method,
which the host positively recognises as an ordinary tool approval; its pending
request carries the same frozen verdict, and the same escalation fields remove
eligibility. Both producers store the identical pending-approval representation,
so the decide route and its gate are one path, not two.

## The decide route

```
POST /api/mycelia/{mycelium}/native/{turn}/decide
Content-Type: application/json

{ "requestId": "<hex>", "decision": "approve" | "decline", "approval": "operator" | "auto" }
```

- `decision` — required, as before.
- `approval` — optional. `"operator"` (the default when omitted, so existing IDE
  and client callers are unchanged) or `"auto"` (a persistent, operator-scoped
  YOLO window acting on its own). Any other value is a `400`.

Success (`200`):

```json
{ "status": "running" | "approval" }
```

The turn also emits an `approvalResolved` event carrying the same source:

```json
{ "type": "approvalResolved", "requestId": "<hex>", "decision": "approve", "approval": "auto" }
```

### Rules

- **`auto` only approves.** `{"approval": "auto", "decision": "decline"}` is a
  `400`.
- **`auto` is gated on the frozen verdict.** The host refuses
  `{"approval": "auto"}` — with `400` and the message *"This request requires a
  human operator; it cannot be auto-approved."* — whenever the pending request's
  `autoApprovable` is `false`. It is refused **before** the request is consumed:
  the approval stays pending and answerable by a human.
- **`operator` is unchanged.** A manual decision approves any pending request,
  exactly as before, regardless of `autoApprovable`. This is the pre-existing
  authenticated-approval path; the `approval` label is a self-declaration, not a
  verification of human presence, and it never widens what the caller may do.
  The label only ever *narrows*: only the `auto` path is subject to the
  eligibility gate.
- Existing authentication and request-ownership checks are preserved: the route
  requires the paired browser's session and the host's own origin check, and the
  runtime resolves the turn through `agents.owns(mycelium, sessionId)` exactly as
  the `events`, `cancel` and `ripcord` operations do.

## Explicitly preserved

- **IDE approvals** are untouched: the IDE card and its Approve/Decline buttons
  keep sending `{requestId, decision}` and take the `operator` default. The
  existing IDE-wide Auto-approve ("YOLO") setting still answers the runtime's own
  requests without surfacing a card, on the same path as before.
- **Existing clients** that omit `approval` behave exactly as before.
- **Sandbox boundaries and workspace grants** are unaffected: eligibility is a
  display-time verdict, not an execution grant, and the runtime's sandbox and the
  conversation's revocable workspace grant are enforced where they always were.
- **Conversations never inherit the IDE's YOLO setting.** A conversation (the
  Mercury runtime) keeps routing its own permission requests to the host for
  approval; its operator-scoped YOLO uses this `auto` route, which is itself
  gated by the host's verdict.

## Non-goals

- The host does not verify that a human performed an `operator` decision; it
  records the declared source and enforces only the `auto` eligibility gate.
- The `autoApprovable` verdict is not a model- or client-supplied hint, and a
  client must not re-derive it from `detail` or command text.
