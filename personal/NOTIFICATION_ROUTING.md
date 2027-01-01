# Notification routing (personal/)

Hygieia posts one strict event per health check. Control Room validates it, stores a
fixed template message derived from its severity — never the report's own text — and
hands it to the connected Mercury assistant over a shared-secret header: no browser
session, cookie or loopback pairing travels on that path. When Mercury is unreachable,
unconfigured or answers nothing, the alert stays **pending** in a durable local queue
and is retried on a bounded exponential backoff until it expires. Each failed delivery
also raises **at most one desktop alert per event**, ever — across retries and
restarts — through an injected notifier. Nothing here spawns processes or runs a model:
the only I/O is the store file, the injected notifier and the bridge transport.

This backend does not import `personal/notifications.py`; the host wires that module's
default notifier in as the router's `notifier`, so tests pass a fake and production gets
the real `notify-send` desktop notifier. The two modules stay independent.

## Model and store

`<data root>/notification_routing.json`: `{"version": 1, "alerts": {<event id>: <record>}}`,
written atomically (tmp file + `os.replace`). A corrupt or unknown-version file fails
loudly at startup; nothing is silently reset. Every stored record must carry exactly the
key set below — an unexpected field fails startup too.

| Field | Meaning |
| --- | --- |
| `id` | The event id: a lowercase slug, at most 64 characters. Deduplication key. |
| `type` | Event type slug (e.g. `health-check`). Published metadata; grants nothing. |
| `severity` | `green`, `yellow` or `red` — the only field that drives the message and urgency. |
| `reportId` | An opaque handle for the producer's own report, 1-128 printable ASCII characters with no spaces. Never interpreted, never stored alongside report content. |
| `complete` | The real boolean sent at ingest. An incomplete check can never be green (400 at ingest); it is stored verbatim and travels to Mercury unchanged. |
| `message` | The fixed template for the severity (table below). The producer's text never enters the store, and it never crosses the wire — Mercury re-derives its own template from the severity. |
| `createdAt` | When the event was ingested (UTC ISO-8601). |
| `attempts` | Delivery attempts made so far. |
| `nextAttemptAt` | When the next retry is due; `null` once terminal. |
| `status` | `pending`, `delivered`, `acked` or `expired`. |
| `deliveredAt` | When Mercury confirmed delivery; `null` until then. |
| `via` | `mercury`, `local` or `null` — which route the last attempt took. |
| `lastError` | The most recent failure text, truncated to 256 bytes; `null` after success. |
| `ackedAt` | When an operator (or any registered app) acknowledged the alert. |
| `localNotifiedAt` | The durable desktop-alert flag: set only when the notifier actually fired. `null` while an inert notifier has not delivered, so a later attempt may still raise the alert; once stamped it is never repeated — across retries and restarts. |

Retention: alerts are pruned to the newest `MAX_STORED = 512` **terminal** records
(`delivered`, `acked`, `expired`); pending work is never pruned, so the file cannot
grow without bound while keeping every undelivered alert.

## Authentication

Mirrors the application registry (`APP_REGISTRY.md`): enrolment comes only from the
operator session plane (`POST /api/enrollments` with `{"id", "roles"}`), and roles are `metadata`,`
`availability`, `notify`.

| Operation | Accepted credentials | Refused |
| --- | --- | --- |
| `POST /api/notifications/events` | The producing app's own `X-App-Id`/`X-App-Secret` — the credential its enrolment issued — **and** an active enrolment granting the `notify` role. | Session alone (401); half a credential pair (400); wrong or stale secret (403); unknown id (404); enrolled without `notify` (403); revoked or spent enrolment (403); unbound legacy enrolment (403). |
| `GET /api/notifications` | Operator session **or** any registered app's credential. | Nothing (401), mismatched, stale or unknown credentials; a revoked, spent or unbound enrolment is not authorised (401). |
| `POST /api/notifications/<id>/ack` | Operator session **or** any registered app's credential. | Mismatched, stale, unknown or revoked credentials (401); unknown alert id (404). |

Error texts: 401 carries `WRITE_AUTH_ERROR` (ingest) or `READ_AUTH_ERROR` (read/ack);
403 distinguishes `The app credential does not match this registration.`,
`No operator enrolment for id '<id>'.`, `The enrolment for '<id>' does not grant the notify role.` and
`The enrolment for '<id>' carries no approved credential; re-approve it.` (a legacy, unbound approval);
404 distinguishes `No registered application with id '<id>'.` from
`No notification with id '<id>'.`; 405 names the allowed method.

## Endpoints and body contract

`POST /api/notifications/events` — exactly these keys, no others:

```json
{"id": "evt-2026-12-31-01", "type": "health-check", "severity": "yellow",
 "reportId": "hygieia-run-4471", "complete": true}
```

- `id`, `type`: lowercase slugs `[a-z0-9][a-z0-9._-]{0,63}`.
- `severity`: `green`, `yellow`, `red`.
- `reportId`: 1-128 printable ASCII characters with no spaces; opaque.
- `complete`: a real boolean. An incomplete check can never be green:
  `complete: false` with `severity: "green"` is refused (400,
  `An incomplete health check cannot be green; send yellow or red.`).

New event → `201 {"alert": {...}, "duplicate": false}`. Resubmitted id →
`200 {"alert": {...}, "duplicate": true}` with the stored record untouched and **no
redelivery**. `GET /api/notifications` → `200 {"alerts": [...]}`, oldest first.
`POST /api/notifications/<id>/ack` → `200 {"acked": "<id>"}`, idempotent: a re-ack
does not re-stamp `ackedAt`.

## Templates and urgency

| Severity | Message (exact) | Urgency |
| --- | --- | --- |
| `green` | `Hygieia has conducted a health check.` | `low` |
| `yellow` | `Hygieia has conducted a health check and found possible issues.` | `normal` |
| `red` | `Hygieia has conducted a health check and recommends immediate action.` | `critical` |

The desktop fallback uses the same table for its message and maps severity to urgency:
`green → low`, `yellow → normal`, `red → critical`. Mercury's own templates are a
separate copy of the same strings (`mercury/notifications.py`); whichever side renders,
the operator sees one of these three sentences.

## Delivery transport

`MercuryBridge(key, transport=None)` delivers through
`mercury_settings.notify(base_url(), key, event)`:

- `POST <base_url>/notifications`, JSON body = one strict event, header
  `X-Control-Room-Notify-Key: <key>`. No cookie, no loopback session name — the shared
  secret is the only credential, so an unrelated Control Room port cannot deliver.
- `base_url()` reads `CONTROL_ROOM_MERCURY_PROXY` or defaults to
  `http://127.0.0.1:8878`. The notify timeout is 15 s (`NOTIFY_TIMEOUT`): delivery
  waits on the gateway's own send, not a browser round trip. HTTP errors come back as
  `(status, payload)` without raising; connection failures raise `OSError`/`HTTPException`.
- Only a 2xx answer counts as success — **including the duplicate confirmation**. Any
  other status raises `DeliveryRefused(status, message)` carrying Mercury's own reason;
  the router records it verbatim in `lastError` (`"<Type>: <detail>"`, truncated to
  256 bytes), exactly as it records a raised connection failure.

**Wire schema.** At delivery time the router sends (notification_routing.py, pump):

```json
{"eventId": "<the stored id>", "type": "...", "severity": "...",
 "reportId": "...", "complete": true}
```

The ingest key `id` is renamed to `eventId` for the wire; every other key travels
unchanged. The producer's message never crosses — Mercury renders its own fixed template
from `severity`.

## The Mercury-side endpoint

Implemented in the mercury-next tool proxy (`src/mercury/proxy.py`,
`POST /notifications`; gateway side `src/mercury/bridges.py` + `notifications.py`):

- **Secret resolution, in order:** environment `CONTROL_ROOM_MERCURY_NOTIFY_SECRET`,
  then `MERCURY_NOTIFY_SECRET`, then the identity config's `notify_secret`. A
  value equal to the resolved admin secret (same chain, `admin_secret`) disables
  both planes. Unset → **503**; the key is compared in constant time.
- **401** on a wrong key; **400** on a malformed body — not strict JSON, over 8192
  bytes, or an event that is not exactly `{eventId, type, severity, reportId, complete}`
  (the incomplete-green rule is enforced here too); the error carries its own message.
- **200** `{"delivered": <bool>, "duplicate": <bool>}` once the gateway has sent it.
- **502** when the gateway is not connected or the send failed; a failed send is *not*
  recorded as delivered, so Control Room's bounded retry can still deliver.
- **Dedupe:** durable store `notifications.json` (version 1, newest `MAX_STORED = 512`
  pruned) keyed by `eventId`, checked **before** sending — a resubmitted id never
  re-sends and still answers `duplicate: true`. The gateway renders the fixed template
  for the severity and hands it to the configured chat channel through the bridges; no
  model is invoked anywhere on this path.

Set the same secret on both sides (`CONTROL_ROOM_MERCURY_NOTIFY_SECRET` on Control Room;
the environment variables above on Mercury). An unset or mismatched secret drives every
alert to the local fallback and eventually to expiry — never a silent loss.

## Delivery, retry, expiry, dedupe and ack

- **Attempt:** every ingest attempts delivery immediately. Success marks the alert
  `delivered`, `via: "mercury"`, with `deliveredAt`; `lastError` clears; no desktop
  alert fires.
- **Failure → local fallback:** no bridge configured, a raised exception or a falsy
  answer all keep the alert `pending` (`via: "local"`, `attempts + 1`, `lastError`
  set) and schedule the next retry at
  `now + min(backoff_cap=600, backoff_base=10 * 2^(attempts-1))` seconds — bounded
  growth, then capped. The same failure raises **at most one desktop alert per event**:
  - the notifier is called with title `Hygieia health check`, the severity's template
    text and its urgency;
  - `localNotifiedAt` is stamped **only when the notifier returns truthy**, so an inert
    notifier (mode off, no desktop session) leaves it unset and a later attempt may
    still fire; a delivered alert is never repeated across retries or restarts;
  - a raising notifier never breaks the pump or loses the retry — the whole path is
    guarded.
- **Pump:** retries run on ingest, list and ack, plus a sweeper daemon thread started
  by the host (`sweeper_interval = 60`). A host that sits idle with no traffic and no
  sweeper does not retry until something calls `pump()`; delivery state and expiry are
  derived from stored timestamps, so a restart resumes the same picture.
- **Expiry:** a pending alert older than `max_age = 86400` seconds becomes `expired`
  with no further retries; the record stays for audit.
- **Dedupe:** keyed by the event id alone — resubmission never changes the stored
  record, even with different severity or reportId, and never redelivers.
- **Ack:** marks `acked` with `ackedAt`; idempotent; unknown ids 404. An ack does not
  redeliver and does not revive an expired alert.

## Host wiring

`host.py` dispatches `NOTIFICATIONS_ROUTE` before the `/api/` session gate, and
`main()` builds:

```python
server.notification_router = NotificationRouter(
    library.root,
    bridge=MercuryBridge(os.environ.get("CONTROL_ROOM_MERCURY_NOTIFY_SECRET", "")),
    notifier=notifications.default(),
)
server.notification_router.start()
```

The secret must match what Mercury resolves (see above); an empty key makes Mercury
answer 503 and every alert falls back locally until it expires. `personal/notifications.py`
stays the standalone `notify-send` facts module — the router never imports it, and tests
inject a fake notifier instead of touching the desktop.

## Integration steps

1. The operator enrols Hygieia first: `POST /api/enrollments` with
   `{"id": "hygieia", "roles": ["metadata", "availability", "notify"]}` (session plane,
   `APP_REGISTRY.md`).
   That approval *is* the credential: its plaintext comes back once as `secret`
   and must be kept out of band.
2. Hygieia registers itself: `POST /api/apps` with the credential the approval
   issued (needs `metadata`).
3. Hygieia posts events: `POST /api/notifications/events` with the same credential
   (needs `notify`). One event per health check; reuse a stable, unique id per check.
4. Operators read and ack via the session or any registered app's credential.

Removing the `notify` role makes future ingests inert (403) without deleting stored
alerts; deregistering Hygieia removes its registration **and spends its enrolment**,
so it needs fresh operator approval — with a newly issued credential, under which
the old secret is stale (`APP_REGISTRY.md`, credential binding and
shutdown-and-removal semantics). An enrolment written before credential binding
carries no secret: ingest fails closed (403) until the operator re-approves it.
Revoking its enrolment closes ingestion and every other credential gate alike:
until fresh approval arrives, the old secret answers nothing (403 on writes,
401 on reads).

## Limitations

- Retry is pull-driven: without traffic and without the sweeper, pending alerts wait.
  The sweeper runs in-process; a host that never starts does not retry.
- The notify secret must be configured identically on both sides; unset or mismatched,
  Mercury answers 503/401 and every alert drives to expiry through the local fallback —
  never a silent loss, but also no chat delivery until the secret matches.
- The desktop fallback needs a working desktop session (`notify-send`); an inert
  notifier deliberately leaves `localNotifiedAt` unset so later attempts may still fire.
- No model call anywhere on this path: fixed templates only, on both sides.
- The loopback app secret travels in clear by design (loopback-only binding), exactly
  as in the application registry.
- `reportId` is opaque: Control Room stores it verbatim and never interprets it, so a
  producer may change its report format freely.
- Delivery is at-most-once per attempt with event-id deduplication on both sides; an
  ack or expiry never redelivers, and a restart never redelivers either.

## Tests

`personal/tests/test_notification_routing.py` — fake bridges only (record deliveries,
raise, return falsy, succeed after failure), injected clocks for backoff growth and
expiry, the local-fallback semantics (once per event, durable stamping across restarts,
inert and raising notifiers), a restart durability check over the same root, pruning at
`MAX_STORED`, a real sweeper smoke test at a 0.05 s interval, and HTTP tests through the
real host dispatch (auth matrix, strict validation, templates, dedupe, list/ack auth,
method shapes).

`personal/tests/test_notification_integration.py` — the whole path runs for real
except the two outermost endpoints: a fake Discord adapter stands in for the chat sink
and a fake desktop notifier for `notify-send`. The CR host speaks HTTP to the mercury-next
proxy, the proxy speaks its AF_UNIX control protocol to a gateway `Bridges`, and the
gateway hands the rendered template to the adapter — no model anywhere. Covers the happy
path, a wrong key (401), an outage followed by recovery (retry delivers, exactly one
desktop alert), a restart with no redelivery and a silent local stamp, a missing
destination (503) and a failed send that stays unrecorded so the retry delivers.

```sh
PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests -p "test_notification_routing.py"
PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests -p "test_notification_integration.py"
# Mercury side, from /home/aomukai/mercury-next:
.venv/bin/python -m pytest tests/test_mercury_notify_route.py tests/test_mercury_proxy.py tests/test_bridges.py -q
```