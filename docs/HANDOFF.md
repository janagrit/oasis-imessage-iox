# IOX × Oasis iMessage: status and handoff (2026-12-11)

## Live now (verified on iPhone)
iPhone (phone registered in Oasis) → cairnblue's iMessage number → Oasis connection (custom MCP,
`https://cairn-offer-demo-ekmrgacjeq-ue.a.run.app/mcp`, read-only bearer entered by the account owner)
→ IOX `search_offers` → reply in the same iMessage thread.

| Test | Result |
|---|---|
| `Home Tour` | ✅ "(IOX demo) Home Tour (synthetic demo)" (ID `ofr_HOMETOURDEMO1` confirmed from the Mac) |
| `ceramic mug` | ✅ "(IOX demo) I couldn't find a live offer for that right now." |
| No claim/ticket/checkout/Wallet started | ✅ |

cairnblue's prompt: `docs/teammate_system_prompt.md` (two test phrases only, "(IOX demo)" label, title only).

## Who can text cairnblue
- **Direct message:** only phones registered in Oasis. To add someone: Settings → Members → invite. They then add
  their phone in Settings → Profile → Phone. Remove them after the demo.
- **Group chats:** not delivered to cairnblue (tested; cairnblue confirmed it saw no group). Asked Oasis support.
- **Demo fallback:** hand judges the registered phone.

## Before the demo
- The connection is "Auto: Off". If Oasis asks for approval on IOX calls, enable auto-approve for this read-only tool.
- Keep the "(IOX demo)" label until IOX declares the demo live.
- Only the two synthetic phrases are allowed until IOX approves sending real shopper text.

## Rollback
- Rehearsal mode: set the prompt from `docs/teammate_prompt_rehearsal.md`.
- Disconnect IOX: Settings → Connections → the IOX server → Remove server (and remove it from cairnblue's Tools).

## Next (waiting on IOX)
Claim and Wallet (our claim logic is built behind `SHOP_PHASE=full`); pickup, merchant name, details link, and approval
for real shopper text. Fallback, not needed now: our own handler (`shop_server serve`) plus `probe`, which passes against hosted IOX.
