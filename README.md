# Oasis + IOX iMessage Integration (Phase 1: Discovery & Round-Trip Echo)

Phase 1 proves end-to-end iMessage round-trip delivery through Oasis before starting Phase 2 (IOX intent matching).

## Quick Setup

1. Create a dedicated workspace API key in Oasis (**Settings → API**, label: `imessage-integration`).
2. Configure `.env` locally (never committed):
   ```bash
   cp .env.example .env
   # Set OASIS_API_KEY=<your-key> in .env
   ```

## Step 1: Run Phase 1.1 Discovery (~5 min)

1. **Inspect workspace, teammates, rooms, and schedules/triggers:**
   ```bash
   .venv/bin/python -m oasis_imessage.discover check
   ```
2. **Watch rooms while sending a test iMessage from an iPhone (saves redacted fixture):**
   ```bash
   .venv/bin/python -m oasis_imessage.discover watch --save-fixture
   ```
   *(If you already sent the text, add `--inspect-latest --duration 0` to inspect & redact the latest message.)*
3. **Test whether `POST /rooms/{room_id}/messages` delivers back to iMessage:**
   ```bash
   .venv/bin/python -m oasis_imessage.discover reply --room <room_id> --text "echo: discovery test"
   ```
4. Record answers 1–5 at the top of `NOTES.md`.

## Step 2: Run Phase 1.3 Echo Worker & Phone Tests (Tests #1–#3)

Set `OASIS_ROOM_ID=<room_id>` (optional; defaults to watching active rooms) and `OASIS_AGENT_ID=<agent_id>` in `.env`, then start the worker:

```bash
.venv/bin/python -m oasis_imessage
```

- **Test 1:** Send `"ping"` from iPhone → expect `"echo: ping"` in the same thread within ~10s.
- **Test 2:** Send 3 fast texts (`"one"`, `"two"`, `"three"`) → expect 3 echoes in order, no duplicates.
- **Test 3:** Stop (`Ctrl+C`) and restart the worker → expect zero old messages reprocessed.

### Switching Inbound / Reply Modes After Discovery

- **Option A (Event trigger webhook):** set `OASIS_INBOUND_MODE=webhook` (listens on `POST /inbound/oasis`).
- **Option B (Teammate HTTP tool):** set `OASIS_INBOUND_MODE=teammate-tool` (listens on `POST /tools/echo`).
- **If REST room posts don't reach iMessage (`FALLBACK: teammate-sends`):** set `OASIS_REPLY_MODE=teammate-sends`.
- **Default (`FALLBACK: polling`):** `OASIS_INBOUND_MODE=polling` polls `GET /rooms/{room_id}/messages` every 2.5s.

## Running Automated Tests

```bash
.venv/bin/pytest -v
```
