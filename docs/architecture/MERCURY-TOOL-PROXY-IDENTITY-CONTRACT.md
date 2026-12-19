# Mercury tool-proxy identity contract — host-issued conversation and turn identity

Scope: the wire contract a Mercury tool proxy must enforce to accept the
host-issued identity of a Control Room conversation turn, and the rules Control
Room follows when it issues that identity. Evidence base: `personal/identity_bridge.py`,
its wiring in `personal/acp_runtime.py` (`ACPRuntime._identity_bridge`,
`_redirect_card_provider`) and `personal/native_runtime.py` (`_Session.identity_bridge`),
covered by `personal/tests/test_conversation_identity.py`.

The Mercury-side verification of this contract is documented here; its
implementation lives in the Mercury checkout (`mercury/identity.py`,
`mercury/core_routes.py`, `mercury/proxy.py`, and
`docs/mercury/IDENTITY.md`), which is tested there, not in this repository.

## Why the identity exists

A conversation-profile turn runs its agent inside the Bubblewrap sandbox with the
card's model endpoint reachable. The sandbox must not hold the endpoint bearer
(the shared secret the tool proxy authenticates the installation with), and the
tool proxy must not trust any identity the model or prompt text could fabricate.

Control Room therefore puts a loopback bridge in the model path for
conversation-profile turns only. The sandbox holds a **per-turn capability**; the
bridge proves it, stamps the **host-owned** identity of the admitted mycelium,
conversation and turn, signs it with the endpoint bearer the bridge keeps
host-side, strips every inbound identity header and the capability, and relays
request and response byte-for-byte.

The identity is derived from host session state
(`session.mycelium`, `session.conversation`, `session.id`), never from
model-visible text, and is presented to the endpoint as untrusted until its
signature verifies.

## Request headers

The bridge adds exactly these headers to every forwarded request:

| Header | Meaning |
| --- | --- |
| `X-Control-Room-Mycelium` | The admitted mycelium id. |
| `X-Control-Room-Conversation` | The admitted conversation id. |
| `X-Control-Room-Turn` | The admitted turn id (the native session id). |
| `X-Control-Room-Issued` | Unix seconds at issuance, as decimal digits. |
| `X-Control-Room-Core-Registry` | The trusted core registry id to route by, or empty for a personal card. |
| `X-Control-Room-Core-Endpoint` | That registry's own endpoint id to route by, or empty for a personal card. |
| `X-Control-Room-Signature` | Lowercase hex HMAC-SHA256 (see below). |

All six identity fields and the signature are always present together, including
both core-route fields — they are sent **even when empty** (a personal card),
so an empty pair is a version 2 claim and never the version 1 five-header form.
There is no partially-signed form, and one core-route field without the other is
refused. The bridge **drops** every inbound header whose name
starts with `x-control-room-`, plus the capability, `Authorization`, `Host`,
`x-forwarded-*`, `Forwarded` and the hop-by-hop set, before forwarding — an
identity that arrives from the sandbox never reaches the endpoint. The bridge
replaces `Authorization` with `Bearer <endpoint-bearer>` for the upstream leg.

The sandbox's own credential is `CONTROL_ROOM_TURN_CAPABILITY`; it is presented
to the bridge as `Authorization: Bearer <capability>`, proven with
`hmac.compare_digest`, and never forwarded.

## Canonical string and signature

```
control-room-identity:<version>:<mycelium>:<conversation>:<turn>:<issued>:<registry>:<endpoint>
```

- `version` is `2` (`IDENTITY_VERSION`).
- The fields are the header values, verbatim; `<registry>` and `<endpoint>` are
  `[A-Za-z0-9_.-]{0,64}`, both empty for a personal card, both non-empty for a
  routed turn.
- The string is encoded ASCII.
- Version `1` — the five headers without the core-route fields — is **no longer
  accepted**: the proxy refuses it `401` naming the required version, so an
  un-upgraded Control Room fails explicitly instead of running unrouted.

The signature is:

```
hex(HMAC-SHA256(key = endpoint-bearer, message = canonical string))
```

`endpoint-bearer` is the card's saved provider key — the same secret the tool
proxy already authenticates the installation with, and the only secret shared
between Control Room and the proxy. The signing shape mirrors
`pairing.Pairing.sign` (colon-separated, purpose-prefixed data; `hmac.digest`
SHA-256, hex).

## Core registry route

A core card resolved from a trusted core registry keeps its real upstream while
its turn runs through a loopback tool proxy: the host does not duplicate the
registry's credentials, it tells the proxy which registry endpoint the turn
belongs to. The route is `(registry id, that registry's endpoint id)` and is
carried **only to a loopback intermediary** — a remote endpoint is the
destination itself, so no internal registry id ever leaves the machine.

The proxy resolves `base_url` + `api_key` from that registry's own read-only
provider store (`<data_root>/openai-compatible.json`) and posts the turn there.
A named route that does not resolve — unknown registry or endpoint, an unreadable
or malformed store, a missing base URL or key, an unusable URL, or a route back
to the proxy's own port — is an explicit `502` that **never** falls back to the
default upstream. Both route fields empty selects the default upstream, as does a
request with no identity claim at all.

A registry card behind a loopback proxy whose identity cannot be issued (its
endpoint bearer is unavailable) fails the turn explicitly rather than running
unrouted.

**Keying rule.** The signature is keyed by the endpoint bearer and nothing else.
A card with no bearer (`auth: none`, keyless) has no shared secret to sign with
and no credential to withhold, so **no identity is issued** there and the turn
keeps its direct endpoint route unchanged. The same is true for workspace and IDE
turns: they never enter the bridge and carry no identity headers.

## Turn and rollover semantics

- **Turn id is the native session id.** Each started turn gets a fresh
  `session.id`; it is also the `turnId` the host reports to the caller.
- **One bridge per turn.** The bridge is built when the turn launches and closed
  in the turn's `finally`; the capability is single-turn.
- **Rollover** starts a successor turn in the **same conversation** with a
  **distinct turn id**, hence a distinct canonical string and a distinct
  signature. A proxy that binds identity per conversation therefore sees a new
  turn on the same conversation at rollover, never a reused turn id.
- **Replay after close is refused.** A closed bridge refuses further requests
  (its sockets are drained and its per-turn request budget spent); the capability
  does not outlive its turn.

## What the proxy MUST reject

The proxy verifies before it trusts any field. It **MUST reject**:

1. **Unsigned identity** — any identity header present without
   `X-Control-Room-Signature`, or a signature that does not verify.
2. **Bad signature** — recomputed HMAC-SHA256 over the canonical string (with the
   header values as received) does not equal `X-Control-Room-Signature`. Compare
   in constant time.
3. **Unknown or foreign mycelium** — `X-Control-Room-Mycelium` is not a mycelium
   this proxy serves, or the caller is not authorized for it.
4. **Conversation mismatch** — `X-Control-Room-Conversation` does not name the
   conversation the request claims to belong to, or is not owned by that
   mycelium.
5. **Turn reuse** — `X-Control-Room-Turn` was already seen for that conversation,
   or a turn id arrives for a conversation other than the one it was issued for.
6. **Stale or malformed fields** — a missing/blank field, a field that is not
   `[A-Za-z0-9_-]{1,128}`, a non-digit `X-Control-Room-Issued`, or an `Issued`
   outside the accepted clock window.
7. **Version 1 claim** — the five original headers with neither core-route
   header. The proxy answers `401` naming version 2, so an un-upgraded host fails
   explicitly instead of being routed to the default upstream.
8. **Incomplete or malformed route** — only one of the two core-route fields
   named (empty values count as named), or a value outside `[A-Za-z0-9_.-]{0,64}`.

A request that carries no identity headers at all is **not** an identity claim:
a keyless endpoint still accepts its direct route. The proxy treats the identity
headers as an assertion that must verify, not as optional metadata — presenting
any of them obliges the sender to satisfy rules 1–8.

## Boundary guarantees (host side)

- The bridge binds `127.0.0.1:0`; its base URL mirrors the card endpoint's base
  path so the provider's URL shape is preserved.
- A request is refused `403` unless `Host` is exactly `127.0.0.1:<port>` and
  neither `Origin` nor a cross-site/same-site `Sec-Fetch-Site` is present.
- A wrong or missing capability is refused `401`; the per-turn request budget is
  enforced (`429`).
- The bridge relays the response byte-identically, close-framed, streaming, and
  logs nothing that could carry the capability, identity headers or bodies.
