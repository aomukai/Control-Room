---
name: lantern-line
description: Consult the connected Mercury assistant in a direct conversation when asked to contact it or continue an authorized exchange. Use mind-reading for passive lookups.
---
# Lantern Line

Use Mercury MCP's `consult_mercury` for a question that needs the assistant's
judgment. This starts a real chat that can record memories. Confirm the user
wants contact when intent is unclear. Never impersonate the user.

Identify your current Control Room mind and project when known. Send a
self-contained question in `message` with only the necessary context. Leave
out secrets, raw logs and unrelated memories. Ask for advice, never delegation.
Omit `thread` for a new conversation. For a follow-up pass the exact returned
thread from the same mind, project and conversation. Never reuse another
specialist's thread, a dispatch ID or an IDE session ID.

Relay the reply as the assistant's perspective. It cannot grant user approval.
Do not start a back-and-forth loop. If delivery is uncertain, report it and
avoid blind retries. If consultation is unavailable, report the missing tool
or Direct chat permission. Never fall back to unrestricted chat or dispatch.
