# Engineering & Discovery Notes — Oasis + IOX iMessage Integration

## Phase 1.1 Discovery Answers (Record Here During Live Probe)

> Run `uv run python -m oasis_imessage.discover check` and `uv run python -m oasis_imessage.discover watch --save-fixture` while sending a test iMessage from a real iPhone, then update items 1–5 below.

1. **How is iMessage attached to the teammate? Which identifier does a thread map to (`room_id`, phone/handle, or both)?**
   - Status: `PENDING LIVE DISCOVERY`
   - Finding: _TBD (check Oasis UI teammate channel settings + `discover check` output)_

2. **When a text arrives, where does it appear (`GET /organizations/{org_id}/rooms` & `GET /rooms/{room_id}/messages`)?**
   - Status: `PENDING LIVE DISCOVERY`
   - Finding: _TBD (run `discover watch --save-fixture` and send a test text)_

3. **Does `POST /rooms/{room_id}/messages` deliver back to iMessage, or only into the Oasis room?**
   - Status: `PENDING LIVE DISCOVERY`
   - Finding: _TBD (run `discover reply --room <room_id> --text "echo: test"` and check iPhone)_

4. **Is there an event trigger for "new message" (`list_workflow_trigger_types`)? Can its action call our HTTP endpoint or a teammate tool?**
   - Status: `PENDING LIVE DISCOVERY`
   - Finding: _TBD (check `discover check` schedule/trigger inspection + Oasis MCP `list_workflow_trigger_types`)_

5. **What does the message object look like (`id`, `sender`, `text`/`content`, `timestamp`)?**
   - Status: `PENDING LIVE DISCOVERY`
   - Raw redacted sample: `fixtures/inbound_message.json` _(generated automatically via `--save-fixture`)_

---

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
