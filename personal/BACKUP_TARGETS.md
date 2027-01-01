# Control Room backup targets

Centralised backup administration over registered applications, per the design
document's "Centralised administration for registered applications": one binding
per application id, each target driven through **its own administration
interface** against **its own active store**. Selecting a target never switches
this installation's active mind, core card or workspace grant; an unavailable
target is reported and its actions stay disabled — there is no fallback onto
another store.

Implementation: `personal/backup_targets.py` wired into `personal/host.py`
(`TARGETS_ROUTE` dispatched beside the dashboard routes, `prune`/`preview`/
`checkpoint` joining `DASHBOARD_WRITES`, `server.backup_targets = BackupTargets(library, server.app_registry)`
at startup and closed on shutdown). The route is the operator plane alone: it
sits behind the browser session and app credentials never administer targets.
A corrupt state file fails loudly at load, like every other store here.

## Adapters

| Adapter | Class | What it drives | Binding requirement |
| --- | --- | --- | --- |
| `local` | `LocalLibraryAdapter` | The bound mind's scope through this installation's Library | A `scope` naming a registered mind |
| `mercury` | `MercuryAdapter` | The application's own `/admin/*` interface over loopback HTTP | The registration's `endpoint` — never the request's |

The extension map is `ADAPTERS`: register an adapter class and every target
route serves it. Hygieia's future administration joins these two.

Every operation re-checks the registration **and** its enrolment, so a
revocation since binding closes every gate until fresh approval (the registry's
fail-closed semantics). An unreachable or refusing target answers 503
(`TargetUnavailable`); one answering as another service answers 409
(`TargetMismatch`). Neither falls back.

## Routes

| Route | Method | Body | Answer |
| --- | --- | --- | --- |
| `/api/targets` | GET | — | `{"targets": [...]}`, each a binding plus a live description, or `unavailable` when the target does not answer |
| `/api/targets` | POST | `{appId, adapter, scope?, intervalHours?}` | `{"target": ...}`; binds one registered app to one store scope. `local` requires a registered mind id; `intervalHours` is 0–8760 (0 disables the schedule) |
| `/api/targets/<app_id>` | GET | — | The binding plus description, or `unavailable` |
| `/api/targets/<app_id>` | DELETE | — | `{"unbound": <app_id>}`; any sent body is consumed first |
| `/api/targets/<app_id>/operations` | POST | `{name, payload?}` | `{"result": ...}`; the payload must be a JSON object |

Error mapping: no session 401 ("Sign in to Control Room to administer backup
targets."); unknown target or unregistered app 404; unreachable/refused/revoked
target 503; service mismatch 409; `InputError` 400 and unknown keys 404 through
the host's own mapping. Other methods on each route answer 405 naming the
allowed ones.

## Operations

The nine operation names: `status`, `policy`, `backup`, `prune`,
`previewRestore`, `restore`, `quicksave`, `quickload`, `checkpoint`. The
`local` adapter drives these through this installation's Library against the
bound scope. Through the `mercury` adapter they map onto Control Room hub
storage routes:

| Operation | Confirmed? | Hub call | Notes |
| --- | --- | --- | --- |
| `status` | — | `GET /api/storage/backups` | Current policy and archive listing |
| `policy` | — | `POST /api/storage/backups {intervalHours?, retention?}` | Only named fields travel; the hub applies them and answers with the current policy (an empty body changes nothing) |
| `backup` | — | `POST /api/storage/backups {action: "backup", mind?}` | No `mind` backs up every mind |
| `prune` | **confirm required** | `POST /api/storage/prune {confirm: true, mind?}` | Confirm is forced before the adapter call; an absent `mind` resolves to the active mind at the hub |
| `previewRestore` | — | `GET /api/personal-ai`, then `POST /api/storage/preview {mind, archive, digest?}` | The active mind is resolved **only** when the payload names none; with none bound the operation refuses 400 ("Name the mind to preview, or bind an active one.") |
| `restore` | **confirm required** | Same resolution, then `POST /api/storage/restore {mind, archive, digest?, confirm: true}` | Replaces the target's memory store; refusal message "Name the mind to restore, or bind an active one." |
| `quicksave` | — | `POST /api/storage/quicksave {mind?}` | |
| `quickload` | **confirm required** | `POST /api/storage/quickload {confirm: true, mind?}` | Confirm forced; the hub falls back to the active mind and refuses while a turn is still active in that workspace |
| `checkpoint` | — | `POST /api/storage/checkpoint {mind?, name?}` | The hub resolves an absent `mind` to the active one |

Confirmation is enforced by the manager **before** the adapter call for
`prune`, `restore` and `quickload`, mirroring the Library's own guards; a
payload that does not carry `confirm: true` is refused 400 with the operation's
message even when it carries `confirm: false`.

The hub routes behind them (this installation's storage plane):

| Route | Required | Optional | Behaviour |
| --- | --- | --- | --- |
| `POST /api/storage/backups` | — | `root`, `intervalHours`, `retention`, `action`, `mind` | No `action`: set policy (omitted fields unchanged); `action: "backup"`: one mind or every mind |
| `POST /api/storage/prune` | `confirm` must be `true` | `mind` | "Confirm pruning before archives are removed."; absent `mind` falls back to the active one, else "Name the mind to prune, or bind an active mind." |
| `POST /api/storage/preview` | `mind`, `archive` | `digest` | `library.preview_restore` |
| `POST /api/storage/checkpoint` | — | `mind`, `name` | Absent `mind` falls back to the active one |

## Secrets and trust

- **Control Room → target**: header `X-Control-Room-Admin-Key`; the secret comes
  from the environment only — `CONTROL_ROOM_MERCURY_ADMIN_SECRET`. It must
  differ from `CONTROL_ROOM_MERCURY_NOTIFY_SECRET`: a missing or reused secret
  disables administration (no fallback to the notify credential). Requests
  carry a 30 s bound (`ADMIN_TIMEOUT`); connection failures become
  `TargetUnavailable`, never a retry storm.
- **Mercury `/admin/*`**: the same header, with Mercury's own chain —
  `CONTROL_ROOM_MERCURY_ADMIN_SECRET`, then `MERCURY_ADMIN_SECRET`, then the
  identity config's `admin_secret`. A value equal to the resolved notify
  secret (same chain, `notify_secret`) disables both planes. Unset: 503
  "Backup administration is not configured." Wrong or missing key: 401
  "Not authorised to administer backups."
  Request bodies are capped at 8192 bytes and must be one strict JSON operation
  of shape `{name, payload}` — anything else is refused 400 before any hub call.
- **Identity**: `GET /admin/describe` answers `{"service": "mercury",
  "activeStore": ...}` with **no hub call**; the adapter rejects an endpoint
  answering as another service (409) rather than trusting it.
- Hub refusals surface as 400 carrying the hub's text; an unreachable or failing
  hub surfaces as 503 ("The Control Room hub did not serve this operation ...").

## State file

`<data root>/backup_targets.json`, `version: 1`, atomic writes (temp file +
`os.replace`) under one lock. Per target:

- `appId`, `adapter`, `scope`
- `policy.intervalHours` — schedule interval; the manager's scheduler thread
  sweeps due targets and records each run in the cursor and history
- `cursor` — `state` (`idle`, `running`, `interrupted`, `complete`, `error`),
  `detail`, `lastRun`, `lastError`, `nextDue`, `lastAttempt`, `retryAt`,
  `interval`; a `running` cursor left by a crash reloads as `interrupted`
- `destination` — `{root, folder}` once a local backup produced an archive, else `null`
- `history` — `[{at, operation, ok, detail}]`, newest last, bounded at 32 entries;
  error details are truncated to 256 bytes

## Verification

- `personal/tests/test_backup_targets.py` — unit suite: manager gates, adapters,
  the route matrix and the state file.
- `personal/tests/test_backup_targets_integration.py` — cross-service: CR
  manager → Mercury admin routes → a real `ControlRoomClient` (pairing file,
  derived session cookie, external-client write marker) → a scripted hub;
  revocation, outage and recovery included. Skipped unless the mercury-next
  source tree is present.
- `/home/aomukai/mercury-next/tests/test_mercury_admin_route.py` — Mercury's
  side: secret chain, auth, operation mapping, refusal and outage mapping.