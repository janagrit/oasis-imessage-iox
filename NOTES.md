# Engineering & Discovery Notes — Oasis + IOX iMessage Integration

## Phase 1.1 Discovery Answers (Record Here During Live Probe)

> Run `uv run python -m oasis_imessage.discover check` and `uv run python -m oasis_imessage.discover watch --save-fixture` while sending a test iMessage from a real iPhone, then update items 1–5 below.

1. **How is iMessage attached to the teammate? Which identifier does a thread map to (`room_id`, phone/handle, or both)?**
   - Status: `CONNECTED (UI)` — confirmed 2026-12-11
   - Finding: The Oasis UI (Teammate page → card at the bottom → **Messaging → iMessage → ⋯**) shows **cairnblue** (`bac3ab97-c220-4541-b82c-8c9efcb7535b`) connected to iMessage, with its number shown there (ends in `3954`). The channel dialog says "Number assigned", the owner's phone is "Verified", and only phones registered in Oasis can DM the agent. In group chats, anyone can talk to it if at least one member is registered. The REST agent object still returns `imessage_phone_number: null`, so **don't use that field to detect iMessage**. The number is probably a shared Oasis line rather than one assigned to the agent. No room is tagged as iMessage yet (`mirror_kind=None` everywhere). Room mapping is still to be learned from the first live text.

2. **When a text arrives, where does it appear (`GET /organizations/{org_id}/rooms` & `GET /rooms/{room_id}/messages`)?**
   - Status: `NOT VISIBLE` (tested 2026-12-11 12:49–12:54)
   - Finding: The owner texted `ping` to cairnblue's iMessage number. Nothing new showed up in any room the API lists, and nothing showed up in the Oasis web chat either. The API doesn't see iMessage threads as rooms, which matches the brief's warning not to assume room APIs deliver iMessages. **Update (1:15 PM):** a blue-bubble iMessage `ping` from the owner's registered phone was Read, and the teammate replied `Pong again. Still here` in the same iMessage thread. The contact shows as "Oasis". So iMessage → teammate → iMessage **works**. The watcher still saw nothing, which confirms iMessage threads can't be seen through REST rooms.

3. **Does `POST /rooms/{room_id}/messages` deliver back to iMessage, or only into the Oasis room?**
   - Status: `NO — stays in the Oasis web room` (2026-12-11)
   - Finding: At 17:57:04 UTC, `echo: discovery test` was posted to the cairnblue web DM room (`d1c6b1d8-…`) through the API key. It arrived as `sender_type: human` with no idempotency key, which matches `discover reply`. This session didn't run it, so another session or tool must have. cairnblue answered in the same web room at 17:57:12 with `Echo: discovery test` (`extras.cortex_voice: "outbox"`). The owner confirmed **neither message arrived on the iPhone**. So REST room posts don't reach iMessage, and the teammate's answer to a web-room post stays in the web room. A side effect worth knowing: a human-type post through the API makes the teammate reply.

4. **Is there an event trigger for "new message" (`list_workflow_trigger_types`)? Can its action call our HTTP endpoint or a teammate tool?**
   - Status: `PARTIAL` (probed 2026-12-11)
   - Finding: `GET /organizations/{org_id}/workflows` exists (empty: `items=[]`, `schedules=[]`). `/schedules`, `/workflow-trigger-types` and `/openapi.json` return 404. Agents carry a `composio_triggers` list (empty), which is a possible trigger hook. The Oasis MCP (`mcp.joinoasis.com/mcp`) returns 401 with the workspace API key, because it needs separate auth. Until a trigger is confirmed, keep `FALLBACK: polling`.

5. **What does the message object look like (`id`, `sender`, `text`/`content`, `timestamp`)?**
   - Status: `PARTIAL` (probed 2026-12-11; still need a real iMessage sample)
   - Finding (web DM message shape): `id`, `room_id`, `sender_id`, `sender_type` (e.g. `chief_of_staff`), `message_type` (e.g. `system`), `content`, `sent_at`, `idempotency_key`, `reply_to_message_id`, `thread_root_message_id`, `attachments`, `extras`.
   - Raw redacted sample: `fixtures/inbound_message.json` _(generated automatically via `--save-fixture`)_

---

## IOX iMessage build (2026-12-11)

**Built and tested locally (rehearsal):**
- `src/oasis_imessage/iox_client.py`: matchIntent, claimOffer and getOffer over HTTP. Routes are **proposed** and configurable via `IOX_*_PATH`. `MockIoxClient` is for rehearsal only.
- `src/oasis_imessage/shop_flow.py`: Discover → Review → Claim → pass link. Replies are built only from IOX fields. CLAIM is tied to the offer version shown in that thread, with one idempotency key per (thread, offer, version). Repeated delivery IDs get the cached reply. Expired, sold-out, closed and stale offers get a state reply and no claim. Shopper text is never stored, and IDs are stored as HMACs.
- `POST /tools/shop` (needs the secret header, POST only, so a GET can't claim): `python -m oasis_imessage.shop_server serve`
- Local rehearsal: `python -m oasis_imessage.shop_server rehearse`. Every reply is prefixed "(rehearsal, not live IOX)".
- Teammate prompt draft: `docs/teammate_system_prompt.md` (not applied to any teammate).
- Tests: `tests/test_shop_flow.py` (match, no match, clarify, exactly one claim, double/retried CLAIM, states, stale version, TTL, pass link via PASS, IOX down, GET can't claim, WalletWallet key refused).

**Lead on the entry path (from the teammate itself, over iMessage):** asked "Are you connected to IOX?", cairnblue replied that IOX isn't an app it can connect directly, but *"If it has a custom connector, send me its server URL (no passwords or keys) and I'll set up a link for you to connect it."* That points to a **custom connector by server URL**, most likely an MCP server. Next step: expose `iox_shop` as a remote MCP tool at a public HTTPS URL, then confirm with Oasis how connector auth works.

**Step 3 done: custom connector built (2026-12-11).** `src/oasis_imessage/mcp_server.py` serves a minimal MCP (Streamable HTTP, JSON responses) at `POST /mcp/<MCP_PATH_TOKEN>` with one tool, `iox_shop`. The URL token is the only credential, because the teammate asked for a URL with "no passwords or keys". A wrong token gets a 404. The uvicorn access log is off because it printed the token. The first token was rotated after it leaked during the smoke test. Secrets are created with `shop_server init-secrets`. Tests: `tests/test_mcp_server.py`.

**IOX reply (2026-12-11):** Milestone 1 is **discovery only**: create one offer in the IOX dashboard, text through Oasis, and get that same offer back. IOX has no verified hosted URL yet. They'll send the exact route, request/response and a test offer once it's verified. The read-only credential will come through a secure channel. Offer lookup by ID, CLAIM and Wallet are **not** part of the first connection. Test replies must be labeled, and shopper phone numbers must never reach IOX.
→ Code: `SHOP_PHASE=discovery` (default) calls only matchIntent. It shows match or no-match with no CLAIM line, answers CLAIM/PASS with "not available yet", labels live replies "(IOX test)", and scrubs phone numbers from the text before it goes to IOX. `SHOP_PHASE=full` keeps the claim/Wallet flow ready for later.

**Architecture decision (2026-12-11, Allyn):** **IOX hosts the MCP connector, and cairnblue connects to it directly.** Path: iPhone → cairnblue → IOX hosted MCP → iMessage reply. No Cloudflare tunnel, and our own server is not in the path for milestone 1. (The tunnel attempt failed anyway, because this network blocks Cloudflare's port 7844 over both UDP and TCP.)
- Our deliverables now: `python -m oasis_imessage.iox_mcp_check` checks IOX's MCP URL (connect, list tools, send a sample request, `--expect` the dashboard offer title; it refuses claim/wallet tools and masks phone numbers). Also `docs/teammate_system_prompt.md` (the cairnblue prompt, not applied yet) and `docs/phone_test_checklist.md`.
- Kept as fallback / later phases: `mcp_server.py` + `shop_flow.py` (our own connector, with claim/Wallet logic behind `SHOP_PHASE=full`).

**IOX demo discovery contract (Reed, 2026-12-11). HTTP examples tested locally by IOX, NOT the MCP contract, and not hosted yet:**
`GET /demo/discover?intent=<text>` with `Authorization: Bearer <read-only-agent-token>` returns `{"mode":"demo","outcome":"match"|"no_match","offers":[{offerId, productSku, title, offerPrice, basePrice, expiresAt (ISO UTC), delivery{wallet,checkout}, keyId, issuer, signature}]}`.
→ Implemented as `DemoDiscoverIoxClient` (`IOX_API_STYLE=demo-discover`, the default) and tested with IOX's own examples in `tests/test_iox_demo_discover.py`. The reply shows only title, price in USD (`$89.99`; **USD only, confirmed 2026-12-11**; "was $X" if `basePrice` is higher) and "Offer ends" (`expiresAt` in `IOX_EVENT_TZ`). The signature is used as the offer version but is never shown or verified.
**Gaps vs. the brief (ask IOX):** no pickup place/time, no merchant display name (only `issuer` with a merchant ID), no details/Base44 link, and no "clarify" outcome. Is `expiresAt` the claim cutoff? `delivery.checkout: true` conflicts with "no checkout in this build". Also, the shopper's text goes in the URL query string, where it lands in access logs, so POST would be better. What MCP tool name and schema will the hosted version have?

**Rehearsal mode (2026-12-11):** without the IOX URL, cairnblue runs `docs/teammate_prompt_rehearsal.md`: one fixed demo offer (IOX's synthetic "Demo camp stove", $89.99), with every reply labeled "(rehearsal, not live IOX)". **Live IOX is not verified.** Go-live steps are in `docs/HANDOFF_when_iox_url_arrives.md`.

**IOX hosted HTTP discovery test (2026-12-11):** route is cairnblue → **our server-side handler** → `GET https://cairn-offer-demo-ekmrgacjeq-ue.a.run.app/demo/discover?intent=…` with the read-only bearer. Test phrases only: `Home Tour` (expect `offerId` `ofr_HOMETOURDEMO1`) and `ceramic mug` (expect no_match).
- **Updated note (full response shape):** discovery reply = `(IOX demo) <returned title>` **only**. No price (there's no currency field, so IOX asks us not to assume one; this overrides the earlier "USD only" display for this test), and no expiresAt (it isn't a claim cutoff). Signing metadata is never shown. Outcomes are match / no_match only. 400 → "send a short request" (never no-match). Blank or >250-character input is not sent. Other status, bad JSON or network errors are reported as a test failure with the HTTP status.
- Code: `SHOP_ALLOWED_INTENTS` makes sure only those exact phrases reach IOX. A 401/403 gives its own reply ("didn't accept our access"), never no-match. The label is "(IOX demo)". Price is optional. `shop_server probe` checks handler → IOX with a sanitized report.
- **PASS (2026-12-11 14:48 ET): handler → hosted IOX with the reader bearer.** `Home Tour` → 200 match, `offerId` = `ofr_HOMETOURDEMO1` (agrees), title "Home Tour (synthetic demo)". `ceramic mug` → 200 no_match. No token in any output. **The iPhone round trip is NOT verified yet**, because cairnblue can't reach the handler until it's hosted publicly.
- Checked: hosted IOX is reachable from this Mac. A request without a token returns HTTP 401, as expected.
- Waiting on: a **public address for our handler** so cairnblue can call it (tunnel blocked/declined; needs a cloud host).
- Secret store / runtime identity today: `.env` on the owner's Mac (mode 600, gitignored), and the process runs as the owner's macOS user. A hosted deploy should use the platform's secret manager instead.

**IOX hosted MCP found (2026-12-11):** `https://cairn-offer-demo-ekmrgacjeq-ue.a.run.app/mcp` (server `cairn-offer-demo-discovery` 0.1.0, protocol 2025-06-18). It needs the read-only bearer (401 without it) and has one tool, `search_offers(intent)`. Checked from the Mac: `Home Tour` → `ofr_HOMETOURDEMO1`, `ceramic mug` → no_match. **So cairnblue can connect to IOX directly through Oasis Settings → Connections → custom MCP, and our handler doesn't need hosting.** Open question: IOX must approve storing the bearer in the Oasis connection, because their note said server-side only and "not an MCP connection". The live prompt is `docs/teammate_system_prompt.md`.

**✅ LIVE iMessage round trip VERIFIED (2026-12-11):** the owner texted `Home Tour` from the registered iPhone, and cairnblue replied in the same thread with the IOX demo match. Path: Oasis connection (custom MCP, read-only bearer entered by the owner) → IOX `search_offers`. Setup: the connection was added in Settings → Connections and attached to cairnblue via Add tools ("Read + Write · Auto: Off"; the bearer is read-only and the server exposes only `search_offers`). cairnblue runs `docs/teammate_system_prompt.md`.
- Offer-ID agreement: the iMessage reply shows the title only (by design). `ofr_HOMETOURDEMO1` was confirmed for the same server and phrase from the Mac (both HTTP and MCP). Agreement on the phone path itself still needs IOX's logs or the Oasis tool-call trace.
- **`ceramic mug` from the phone: ✅ no-match reply landed in the same thread.** Both checks in the IOX test pass on the iPhone.

**GO-LIVE applied (2026-12-11):** Allyn (IOX) approved free-form shopper requests and dropping the "(IOX demo)" label, per the user. cairnblue's prompt is now `docs/teammate_prompt_golive.md`. Rollback: set `docs/teammate_system_prompt.md` again.

**iMessage group chats: NOT working (2026-12-11).** In an all-iPhone group (owner, who is registered, plus one unregistered iPhone user plus cairnblue's number), nobody got a reply, the owner included. There were no pending approvals. Asked in the web chat, cairnblue said no group message reached it ("the only iMessage thread I see is ours"). So the Oasis channel isn't delivering group messages, despite the settings text. Question sent to Oasis support. Direct messages only work from phones registered in Oasis. Demo fallback: the owner's phone, or add judges as workspace members with their phones registered.

**Blockers (we need answers from other people):**
1. **Oasis staff: what is the supported iMessage entry path?** The public docs give teammates Composio toolkits only (`composio_toolkits`). They document no custom HTTP tool, no per-agent MCP URL, no workflow HTTP action, and no iMessage trigger. Questions to ask:
   - Can a teammate call our HTTPS endpoint as a tool? If so, how are the URL and secret header configured?
   - Does the tool call give us a stable thread ID and message ID?
   - Is the tool's result sent back in the same iMessage thread?
   - Can outside phones (judges) message the teammate, or only phones registered in Oasis? The channel dialog says only registered phones can DM it, but group chats work if one member is registered.
2. **IOX team:** the real routes, auth scheme and response shapes for matchIntent, claimOffer and getOffer. Is the idempotency key accepted as a header? Does the claim response include `pass_install_url`, or does that arrive later?
3. **Public HTTPS URL** for `/tools/shop` (tunnel or deployment) once (1) is answered.

**Live iMessage round trip: NOT VERIFIED.** Until it is, everything above is a rehearsal.

## Chosen Inbound & Reply Path

- **Inbound Mode (`OASIS_INBOUND_MODE`):** Currently defaulting to **Option C (`FALLBACK: polling`)** until Discovery #4 confirms an event trigger (Option A) or teammate tool (Option B). Both `webhook` (`POST /inbound/oasis`) and `teammate-tool` (`POST /tools/echo`) endpoints are implemented and ready in `src/oasis_imessage/webhook_server.py`.
- **Reply Mode (`OASIS_REPLY_MODE`):** Defaulting to `rest-room` (`POST /rooms/{room_id}/messages` to the exact inbound `room_id`). If Discovery #3 shows REST room posts stay inside Oasis only, switch `OASIS_REPLY_MODE=teammate-sends` (`FALLBACK: teammate-sends`).

---

## Active & Available Labeled Fallbacks

| Label | Status | Where in Code | Purpose |
|---|---|---|---|
| `FALLBACK: polling` | **ACTIVE (default)** | `src/oasis_imessage/echo_worker.py` | Polls `GET /rooms/{room_id}/messages` every 2–3 s with persistent cursor/dedup until event trigger is confirmed |
| `FALLBACK: teammate-sends` | Standby (`OASIS_REPLY_MODE=teammate-sends`) | `src/oasis_imessage/webhook_server.py` | Returns reply text from `/tools/echo` so the Oasis teammate posts it into iMessage |
| `FALLBACK: room-only` | Standby | `NOTES.md` / `.env` (`OASIS_ROOM_ID`) | Drives the flow through an Oasis web UI room if iMessage attachment is unavailable |
| `FALLBACK: mock-IOX` | Phase 2 (not started) | — | Deferred until Phase 1 passes phone acceptance tests |
| `FALLBACK: mock-claim` | Phase 3 (not started) | — | Deferred until Phase 2 passes acceptance tests |

---

## Acceptance Tests

| # | Test | Mode | Status | Notes |
|---|---|---|---|---|
| 1 | Text `"ping"` -> `"echo: ping"` in same thread (~10s) | Manual (Phone) | `PENDING` | Phase 1 gate |
| 2 | 3 fast texts -> 3 replies, in order, no duplicates | Automated + Phone | `AUTOMATED PASS / PHONE PENDING` | Verified in `tests/test_echo_worker.py` |
| 3 | Restart worker -> no old messages reprocessed | Automated + Phone | `AUTOMATED PASS / PHONE PENDING` | Verified in `tests/test_echo_worker.py` |
| 4 | Valid request -> numbered list (3–5 items) | Phase 2 | `NOT STARTED` | Blocked on Phase 1 pass |
| 5 | Vague request -> 1 clarifying question, no IOX call | Phase 2 | `NOT STARTED` | Blocked on Phase 1 pass |
| 6 | No matches -> friendly reply + suggestion | Phase 2 | `NOT STARTED` | Blocked on Phase 1 pass |
| 7 | `CLAIM 2` -> IOX claim + confirmation | Phase 3 | `NOT STARTED` | Blocked on Phase 2 pass |
| 8 | `CLAIM 2` twice -> idempotent single claim | Phase 3 | `NOT STARTED` | Blocked on Phase 2 pass |
| 9 | `CLAIM 9` (out of range) -> `"Pick 1 to N"` | Phase 3 | `NOT STARTED` | Blocked on Phase 2 pass |
| 10 | CLAIM after list expired -> `"List expired"` | Phase 3 | `NOT STARTED` | Blocked on Phase 2 pass |
| 11 | Offer already taken -> `already_claimed` reply | Phase 3 | `NOT STARTED` | Blocked on Phase 2 pass |
| 12 | Revoked/wrong Oasis key -> fail fast, clear log, no crash loop | Automated | `AUTOMATED PASS` | Verified in `tests/test_oasis_client.py` |
| 13 | IOX down -> safe user error, details in logs | Phase 2/3 | `NOT STARTED` | Blocked on Phase 1 pass |
| 14 | Grep repo and logs for API key / raw phone handles | Automated | `AUTOMATED PASS` | Verified via `RedactingFilter` + repo scan |
