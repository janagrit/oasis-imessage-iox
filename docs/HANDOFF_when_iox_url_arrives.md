# When IOX sends the hosted MCP URL: go live in about 30 minutes

**Current state (2026-12-11):** cairnblue (Oasis teammate `bac3ab97-c220-4541-b82c-8c9efcb7535b`) runs the
**rehearsal prompt** (`docs/teammate_prompt_rehearsal.md`): one fixed demo offer, every reply labeled
"(rehearsal, not live IOX)". **Live IOX has NOT been verified.** Never present the rehearsal as live.

Verified so far: iPhone (registered in Oasis) → cairnblue iMessage number → reply in the same thread.
Not verified: cairnblue → IOX → the dashboard offer comes back.

## Steps

1. **Get from IOX:** the hosted MCP URL, plus any read-only credential through a secure channel (never email or chat).
   Ask IOX to create one test offer in the dashboard and write down its exact title, price and end time.

2. **Check IOX's connector from the Mac (5 min):**
   ```bash
   # add to .env:  IOX_MCP_URL=https://...   (and IOX_MCP_TOKEN=... only if IOX issued one)
   .venv/bin/python -m oasis_imessage.iox_mcp_check                      # lists tools
   .venv/bin/python -m oasis_imessage.iox_mcp_check --tool <discover tool> \
       --ask "I'm looking for a camp stove" --expect "<exact dashboard offer title>"
   ```
   It must print `OK  Found expected offer text`. If it fails, stop and send IOX the output.

3. **Connect cairnblue (5 min):** from the registered iPhone, text cairnblue the MCP URL and say
   "please add this as the IOX connector". Open the link it sends and approve.

4. **Switch to the live prompt (2 min):** ask Claude to "set cairnblue's prompt to docs/teammate_system_prompt.md"
   (Oasis API: `PUT /agents/{id}` with `system_prompt`), or paste that file's Prompt section into
   cairnblue → Notes & Instructions. Keep the "(IOX test)" label until the demo is declared live.

5. **Phone test (15 min):** run `docs/phone_test_checklist.md`. Pass = the camp-stove text returns the **same**
   offer as the dashboard, unrelated text gives no-match, CLAIM is blocked, and IOX confirms no phone numbers in its logs.

## Rollback
- To go back to rehearsal: set the prompt from `docs/teammate_prompt_rehearsal.md`.
- Before any of this, cairnblue's instructions were empty.

## Open questions sent to IOX
Pickup place and time, merchant display name, is `expiresAt` the claim cutoff, details/Base44 link,
a "clarify" outcome, ignore `delivery.checkout` for now, POST instead of `?intent=` in the URL,
and the hosted MCP tool name and input.
