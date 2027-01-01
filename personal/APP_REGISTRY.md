# Control Room application registry

Optional applications — Mercury, Hygieia and anything else running beside
Control Room — announce themselves over loopback HTTP with a credential of
their own. The registry is metadata only: it never scans filesystems or
processes, bridges no secrets, grants no memory access and changes no active
store, core card or workspace grant.

Implementation: `personal/app_registry.py` wired into `personal/host.py`
(`APPS_ROUTE` and `ENROLLMENTS_ROUTE`, both dispatched **before** the
browser-session gate so app clients without a session work;
`server.app_registry = AppRegistry(library.root)` at startup). A corrupt
registry file fails startup loudly (`Startup failed.`).

## The three planes

An id is authorised by the operator before it may claim anything, and each
plane has its own lifetime. Nothing an app publishes about itself — `kind`,
`capabilities`, a name — grants a role.

| Plane | Who writes it | Fields | Lifetime |
| --- | --- | --- | --- |
| **Enrolment** | The operator session only (`/api/enrollments`) | `id`, `roles`, `approvedAt`, `updatedAt`, plus `credentialSalt`/`credentialHash` — the pair the approval issued (absent only in a store written before credential binding) | Until the id is deregistered, revoked or the file is removed. Survives restarts; **deregistration spends it** |
| **Registration** | The app's own credential (`POST /api/apps`) | `id`, `name`, `kind`, `capabilities`, `endpoint`, `ttlSeconds`, `secretSalt`, `secretHash` (copied from the enrolment at creation), `registeredAt`, `updatedAt` | Until `DELETE` (deregistration) or file removal. A normal shutdown does **not** remove it |
| **Availability** | The app's own credential (`POST /api/apps/<id>/availability`) | `reportedAt`, `available` (`true`/`false`/`null`), `offlineReason` | Every report expires after the registration's TTL; expiry is derived at read time, never stored |

Persistence: `<data root>/app_registry.json`, schema `version: 1` with `apps`
and `enrollments` mappings, atomic writes (temp file + `os.replace`), guarded
by an `RLock`. Both planes reload on startup; a missing `enrollments` section
is read as "nothing approved yet", while a malformed one fails loudly. An
enrolment's credential pair is optional in that schema so pre-binding stores
still load, but such an **unbound** enrolment gates nothing: every write that
needs it fails closed until the operator re-approves the id.

### Roles

The enrolment binds **one exact application id** to a fixed set of roles:

| Role | Grants |
| --- | --- |
| `metadata` | Create or update the registration (`POST /api/apps`) and replace capabilities (`POST /api/apps/<id>/capabilities`) |
| `availability` | Report liveness (`POST /api/apps/<id>/availability`) |
| `notify` | Reserved for the notification plane; nothing in the registry consumes it yet |

An enrolment with an empty role list is valid: the id is approved but inert.
Roles are never inferred — `kind: "monitor"` or a `notify` capability grants
nothing until the operator's enrolment says so, and a registration body cannot
carry a `roles` field at all (400). Revoking an enrolment leaves any existing
registration listed but answering nothing: every credential fails closed — reads,
role-gated writes and self-removal alike — until a fresh approval arrives.
Re-enrolling an already-approved id replaces its role set and
**keeps** the original `approvedAt`; revoking and re-enrolling is a new operator
decision with a new `approvedAt`.

### Credential binding

The approval *is* the credential. A fresh enrolment — and one over a legacy
unbound enrolment — issues a secret at that moment and returns its plaintext
exactly once, as `secret` in the `POST /api/enrollments` response:

- The issued plaintext is hashed (HMAC-SHA256 over a fresh per-enrolment salt)
  and stored as `credentialSalt`/`credentialHash`. Only the pair persists; no
  route ever returns the plaintext again.
- First registration verifies against the bound credential and **copies** that
  verifier into the registration; the copy records which approval issued it but
  never answers on its own — only the enrolment does.
- Re-enrolment (a role-set change) keeps `approvedAt` **and** the issued
  credential: nothing is re-issued and the app's secret stays valid.
- Revocation removes the enrolment only; with no active enrolment the copied
  verifier answers nothing at all, so reads return 401 and every write —
  self-removal included — returns 403 `No operator enrolment`. A fresh approval
  after revocation issues a **new** credential, and the previous one is stale by
  construction.
- Deregistration spends the approval: registration *and* enrolment are removed
  together, so reclaiming the id is a fresh operator decision with a new
  `approvedAt` and a new secret.
- An unbound (legacy) enrolment fails closed: every gated write raises
  `UnboundEnrollment` → 403 `The enrolment for '<id>' carries no approved
  credential; re-approve it.` Reads answer 401. Re-approving the id binds a
  credential and issues it once.

### Status derivation

Status is computed at **read** time from stored timestamps — no background
thread, restart-safe:

| Status | Meaning |
| --- | --- |
| `unreported` | Never reported availability. |
| `available` | Last report `available: true`, younger than the TTL. |
| `offline` | Last report `available: false`, younger than the TTL. A clean shutdown reports this and keeps its registration. |
| `expired` | Last report older than `ttlSeconds` (strictly). Applies to `true` **and** `false` reports; expiry beats every other state. The registration stays listed while expired until it is deregistered. |

Public records expose `id, name, kind, roles, capabilities, endpoint, status,
available, registeredAt, updatedAt, reportedAt, expiresAt,
availabilityTtlSeconds, offlineReason` — never the salt or hash. `roles` comes
from the enrolment (`[]` when the id is not enrolled).

## Authentication: three planes, three gates

- App clients send headers `X-App-Id` and `X-App-Secret` (both required; each
  shape-validated before anything else).
- Secrets are stored as HMAC-SHA256 over a per-app random salt and compared in
  constant time. The plaintext is issued once, by the operator's approval, and is
  never written to disk or returned by any route afterwards.
- **Session plane** (`/api/enrollments`): the operator session alone. An app
  credential — even a valid one — gets 401, so an app can never approve its own
  id or its own roles.
- **Write plane** (`/api/apps` writes): the credential the id's enrolment issued,
  *plus* that enrolment granting the role the operation needs. A registration's
  copied verifier never answers on its own: with no active enrolment — revoked or
  spent — every write, self-removal included, fails closed with 403 `No operator
  enrolment`. The session alone cannot write for an app. One app cannot update,
  report for or deregister another, and the credential of a spent approval is
  stale.
- **Read plane** (`GET /api/apps`, `GET /api/apps/<id>`): the operator session
  **or** any registered app's valid credential whose enrolment is active and
  bound. Reads are not role-gated and do not distinguish "wrong" from "unknown"
  credential (both 401); a revoked, spent or unbound enrolment is simply not
  authorised (401).

## Endpoints

Base URL: the host printed at startup (default `http://127.0.0.1:8765`).
`$ID`/`$SECRET` stand for the app's own provisioned credential; `-b cr_session=`
is the operator session cookie.

| Method | Path | Auth | Result |
| --- | --- | --- | --- |
| `GET` | `/api/enrollments` | session | `200 {"enrollments": [...]}` sorted by id |
| `POST` | `/api/enrollments` | session | Body `{"id", "roles"}`; `201` when the id was not enrolled, `200` when it replaces an existing grant (approval time **and** the issued credential are kept). The response carries `secret` — the plaintext, once — on a fresh approval or over a legacy unbound enrolment |
| `GET` | `/api/enrollments/<id>` | session | `200 {"enrollment": {...}}`; `404` unknown id |
| `DELETE` | `/api/enrollments/<id>` | session | `200 {"revoked": "<id>"}`; `404` when not enrolled. The registration survives but answers nothing — reads 401, writes and self-removal 403 — until re-enrolled, which issues a new credential and makes the old one stale |
| `GET` | `/api/apps` | session or any valid credential | `200 {"apps": [...]}` sorted by id |
| `POST` | `/api/apps` | app credential + `metadata` role | Create (`201`) or metadata-update (`200`) own registration; body `{"name", "kind", "capabilities"?, "endpoint"?, "ttlSeconds"?}` — on an update, omitted optional fields keep their registered value. `403` when the id is not enrolled, or when its enrolment carries no approved credential |
| `GET` | `/api/apps/<id>` | session or any valid credential | `200 {"app": {...}}`; `404` unknown id |
| `DELETE` | `/api/apps/<id>` | that app's credential | `200 {"deregistered": "<id>"}`; body may be absent or `{}`. Removes the registration **and spends its enrolment** — reclaiming the id needs fresh operator consent |
| `POST` | `/api/apps/<id>/capabilities` | that app's credential + `metadata` role | Replace the capability list; `200 {"app": {...}}` |
| `POST` | `/api/apps/<id>/availability` | that app's credential + `availability` role | Record a liveness report; body `{"available": bool, "reason"?: str}`; `200 {"app": {...}}` |

```sh
# Operator plane: approve one exact id with a fixed role set (session cookie).
# The approval *is* the credential: the response carries its plaintext once.
curl -sS -X POST http://127.0.0.1:8765/api/enrollments -b "cr_session=$SESSION" \
  -H "Content-Type: application/json" \
  -d '{"id": "mercury", "roles": ["metadata", "availability", "notify"]}' | jq -r .secret
# Keep that secret in the app's environment as $SECRET; no route returns it again.

# App plane: register (or refresh metadata) with the credential just issued.
curl -sS -X POST http://127.0.0.1:8765/api/apps \
  -H "X-App-Id: mercury" -H "X-App-Secret: $SECRET" \
  -H "Content-Type: application/json" \
  -d '{"name": "Mercury", "kind": "assistant", "capabilities": ["chat", "memory-read"],
       "endpoint": "http://127.0.0.1:9090", "ttlSeconds": 60}'

# Heartbeat inside the TTL; omit reason when available is true.
curl -sS -X POST http://127.0.0.1:8765/api/apps/mercury/availability \
  -H "X-App-Id: mercury" -H "X-App-Secret: $SECRET" \
  -H "Content-Type: application/json" -d '{"available": true}'

# Clean shutdown: report offline. This does NOT deregister.
curl -sS -X POST http://127.0.0.1:8765/api/apps/mercury/availability \
  -H "X-App-Id: mercury" -H "X-App-Secret: $SECRET" \
  -H "Content-Type: application/json" -d '{"available": false, "reason": "shutting down"}'

# Explicit removal: forgets the registration and spends its approval, so the id
# needs fresh operator consent (and a new secret) before it can register again.
curl -sS -X DELETE http://127.0.0.1:8765/api/apps/mercury \
  -H "X-App-Id: mercury" -H "X-App-Secret: $SECRET"

# Operator revokes an approval; the id may no longer register or report.
curl -sS -X DELETE http://127.0.0.1:8765/api/enrollments/mercury -b "cr_session=$SESSION"
```

## Validation bounds

| Field | Rule |
| --- | --- |
| app id | `[a-z0-9][a-z0-9._-]{0,63}` (header `X-App-Id`, enrolment `id`) |
| secret | printable ASCII `\x21`–`\x7e`, 8–256 chars, no spaces |
| roles | list of distinct members of `metadata`, `availability`, `notify`; an empty list is valid; duplicates are dropped on write and rejected when stored |
| kind | `[a-z0-9][a-z0-9_-]{0,63}` |
| name | nonempty after strip, ≤ 128 UTF-8 bytes |
| capabilities | list of `[a-z0-9][a-z0-9._:-]{0,127}`, at most 64, deduplicated order-preserving |
| endpoint | absolute `http(s)` URL with a host, **no userinfo** (`user:pass@`), ≤ 512 UTF-8 bytes; `null` clears a registered endpoint |
| ttlSeconds | integer 5–3600; default 60 when omitted at registration; an update omitting it keeps the registered window |
| reason | nonempty after strip, ≤ 256 UTF-8 bytes; cleared automatically when reporting `available: true` |

Request bodies: exactly one `Content-Type: application/json`, one
`Content-Length`, a JSON object whose keys are within the documented required +
optional sets (unique field names, no NaN/Infinity).

## Errors

| Code | When |
| --- | --- |
| 400 | Malformed shape: half credential pair, bad id/secret/kind/roles/capability/endpoint/ttl, missing or unexpected body fields, non-boolean `available`, invalid JSON. The `error` text names the rule broken. |
| 401 | A read with no session and no valid credential whose enrolment is active and bound — including one that was revoked, spent or carries no approved credential; any `/api/apps` write without both app headers (the session alone never writes for an app); **any** `/api/enrollments` request without the operator session, including one carrying a valid app credential. An unregistered credential on a read is also 401. |
| 403 | Credential does not match the approved credential for this id (impersonation, another app's secret, or a spent approval's stale secret); `No operator enrolment for id …` when the id has no active enrolment; `The enrolment for … does not grant the <role> role` when it does; `The enrolment for '<id>' carries no approved credential; re-approve it.` when the enrolment predates credential binding. Nothing is changed. |
| 404 | No registration carries that id (scoped writes, detail reads), or no enrolment carries it (`GET`/`DELETE /api/enrollments/<id>`). |
| 405 | Method not allowed for the route shape (`PUT /api/apps`, `GET .../capabilities`, bodyless-method mismatches); the error names the allowed methods. |

Asymmetry to note: a scoped write against an unknown id is **404** (the path
names no registration), while the same credential on a read is **401** (read
authorization only).

## Shutdown and removal semantics

- **Normal shutdown** reports `available: false` with a short reason and leaves
  everything in place. After a restart the registration is listed with its name,
  credential and enrolment intact, and reads as `offline` until its TTL lapses
  into `expired`. Expiry is derived from stored timestamps, so a host that
  restarted mid-outage reports exactly the state its peers saw before it went
  down; nothing is scheduled.
- **Re-registering** with the correct credential updates only the metadata
  fields present in its body — omitted ones keep their registered value — and
  does **not** refresh the availability plane or silently change the TTL window,
  so derived status cannot flip without a new report. Apps heartbeat through
  `/availability`; re-registration is not a heartbeat.
- **Deregistration** (`DELETE /api/apps/<id>`) is explicit removal: it deletes
  the registration **and spends its enrolment**, needs only that app's credential
  (no role — it can affect nothing but its own record). Reclaiming the id is a
  fresh operator decision: a new approval, a new `approvedAt` and a new secret,
  under which the previous credential is stale.
- **Revocation** (`DELETE /api/enrollments/<id>`) is the only way to un-approve
  an id. It leaves any registration listed but answering nothing: with no active
  enrolment every credential fails closed, so reads are 401 and every write —
  `metadata`, `availability` and self-removal alike — is refused with 403
  `No operator enrolment` until the operator enrols the id again, which is always
  a fresh decision with a new `approvedAt` **and** a newly issued credential; the
  old secret stops binding. Revocation closes every gate, across restarts.

## Security properties

- Secrets: per-enrolment random salt, HMAC-SHA256, constant-time comparison; the
  plaintext is issued once by the approval response and never persisted or
  re-served. A registration copies the approved verifier rather than holding an
  independent one.
- No self-granted privileges: roles come from the operator's enrolment alone, and
  the credential comes with it. An app cannot register an unenrolled id, cannot
  send `roles` in a body, and cannot manage `/api/enrollments` with its credential.
- The endpoint URL may not carry userinfo — bridge secrets stay with the app.
- No filesystem or process scanning; no implicit grants; memory access and the
  active Mycelium store are untouched by every operation (tests assert sibling
  store files stay byte-identical).
- Writes bind to authorised app identities: cross-app updates/reports/
  deregistrations are refused with 403 and leave the target record untouched, and
  so does a credential from a spent approval generation (stale after a fresh
  approval or a deregistration).
- Fail closed on legacy stores: an unbound enrolment refuses every gated write
  until re-approved, rather than authorising on trust.
- Revocation closes every gate: with no active enrolment reads answer 401 and
  writes — self-removal included — answer 403 `No operator enrolment`, before and
  after a restart, and only a fresh approval issues a credential that binds again.

## Integrating Mercury and Hygieia

1. **Enrol first.** The operator approves each exact id with its role set over
   the session plane (`POST /api/enrollments`). Without it, registration answers
   403 `No operator enrolment`.
2. **Keep the issued secret.** That response carries `secret` — the app's
   credential in plaintext, exactly once (8–256 printable-ASCII chars, no spaces).
   Put it in an environment variable or a local file outside any granted
   workspace; nothing returns it again, so losing it means revoking and
   re-enrolling the id.
3. **Register at startup** (`POST /api/apps`) with id, name, kind, capabilities
   and a sensible TTL. First registration answers 201; a repeat with the same
   credential updates metadata (200) and needs the `metadata` role.
4. **Heartbeat inside the TTL**: `POST .../availability {"available": true}` at
   least once per TTL (recommend half of it), which needs the `availability`
   role. Report `false` plus a short reason when going down for maintenance —
   that is the normal shutdown path.
5. **Capability changes**: replace the list via `POST .../capabilities`
   (`metadata` role).
6. **Metadata changes**: re-`POST /api/apps` with the same credential, sending
   only the fields to change; omitted optional fields are kept.
7. **Removal** is a separate decision: `DELETE /api/apps/<id>` forgets the app
   *and* spends its approval, so the id needs fresh operator consent (with a new
   secret) before it can register again; `DELETE /api/enrollments/<id>`
   un-approves the id and leaves the registration listed but answering nothing —
   reads 401, writes and self-removal 403 — until re-enrolled, which then issues
   a new credential and makes the old one stale.
8. **Error handling**: 403 `No operator enrolment` means wait for (or request)
   approval; 403 role text means the grant lacks that role; 403 credential text
   means the secret no longer matches the approved credential — take it from a
   fresh approval, or deregister + register to rotate; 403 "carries no approved
   credential" means the enrolment predates binding and must be re-approved; a
   scoped 404 means the id is unregistered.

## Limitations

- Availability is app-reported, not probed: an app that dies without reporting
  reads as `expired` after its TTL; there is no push notification — consumers
  poll. The `notify` role exists for the notification plane and is not yet
  consumed by any registry operation.
- Deregistration needs no role beyond an active enrolment: an enrolled app may
  always remove its own registration, but a revoked or spent enrolment fails
  closed even for self-removal (403 `No operator enrolment`) until the operator
  re-approves the id — revocation locks every door.
- One registry per installation, bound to the active data root; loopback-only
  host (the secret travels in clear on loopback HTTP by design).
- The issued secret cannot be recovered or rotated in band: it is shown once by
  the approval, so rotation means a fresh approval (revoke + re-enrol) or
  deregister + re-register, which also clears the availability plane.
- Deregistered ids are not reserved, and deregistration spends the enrolment —
  reclaiming an id always needs a new operator decision, with a new secret.
- A store written before credential binding loads with unbound enrolments: they
  fail closed (403 on every gated write, 401 on credential reads) until each id
  is re-approved.
- Enrolments carry no expiry and no per-operation rate limit; the operator plane
  is trust-on-first-use over loopback with the session cookie.