# Mercury approval contract — host-determined auto-approval and the decide route

Scope: the wire contract a Mercury client uses to answer a turn's approval
request — the native (Codex) contract and the ACP / Oh My Pi permission contract
share it — including its persistent, operator-scoped YOLO window. The host
exposes `requestId`, `kind` and `detail`; this document adds the authoritative
`autoApprovable` verdict on the approval event and the `approval` source on the
decision request. It is the surface a Mercury client depends on to decide, itself,
which approvals an operator's timed YOLO window may grant.

Evidence base: `personal/native_runtime.py` (`Runtime._request_approval`,
`Runtime.decide`), `personal/acp_runtime.py`
(`ACPRuntime._request_permission`) and `personal/host.py` (the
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
- `autoApprovable` — **the host's own verdict**, a boolean, always `true`: the
  operator's execution policy is authoritative, so a persistent operator-scoped
  YOLO window may grant any approval request the runtime raises, a boundary
  escalation included. The host does not second-guess the runtime it was told to
  run. The field is kept for the wire contract and is never derived from the
  model's prose, from command text, or from any field a client or model can set.

A decision the client makes does not change the pending event's verdict; a new
request is resolved anew.

### Host policy behind `autoApprovable`

- Every approval request the runtime raises is eligible. The host keeps no method
  allowlist and treats no field as a mandatory human confirmation: a `grantRoot`
  (a wider workspace root) or a `networkApprovalContext` (network reach) does not
  remove eligibility, because the operator's YOLO window is authoritative over
  the runtime the operator chose to run.
- The sandbox is unchanged: eligibility is a display-time verdict, not an
  execution grant, and the runtime's sandbox still enforces the real boundary
  regardless of who answered the prompt.

An ACP / Oh My Pi runtime's approval is the `session/request_permission` method;
its pending request carries the same verdict. Both producers store the identical
pending-approval representation, so the decide route is one path, not two.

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
- **`auto` approves like `operator`.** Both sources may approve any pending
  request; the host no longer refuses an automatic approval, because the
  operator's execution policy is authoritative. The `approval` label is a
  self-declaration, not a verification of human presence, and it never widens
  what the caller may do.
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
  approval; its operator-scoped YOLO uses this `auto` route.

## Non-goals

- The host does not verify that a human performed an `operator` decision; it
  records the declared source. It imposes no eligibility gate on either source.
- The `autoApprovable` verdict is not a model- or client-supplied hint, and a
  client must not re-derive it from `detail` or command text.
