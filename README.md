# Moisha + Oasis iMessage Integration

iMessage & MCP backend for **[Moisha](https://github.com/janagrit/Moisha)** — an AI-powered short-term rental revenue and Airbnb competitor-monitoring advisor for US properties.

---

## Architecture

```text
iPhone (iMessage) / Daily Schedule
        │
        ▼
Oasis Teammate ("Moisha")  ──(optional Gmail alerts)
        │
        ▼  HTTPS Streamable MCP (`POST /mcp/<MCP_PATH_TOKEN>`)
Moisha MCP Server (FastAPI)
        ├── US-only property & ZIP validation + Nominatim geocoding
        ├── Strict comparable matcher (exact-BR entire homes vs ±1 BR secondary; studios/rooms excluded)
        ├── Live public Airbnb room & neighborhood map price checker
        └── Persistent competitor & price-change history (`.state/moisha_state.json`)
```

---

## MCP Tools Exposed to Moisha

| Tool | Description |
|---|---|
| `moisha_get_overview` | Returns registered US listing, primary comp average/range, `$` & `%` diff, pricing action state (`aligned`, `opportunity`, `needs_attention`), and top comps |
| `moisha_register_property` | Registers a US listing via public Airbnb room URL (`https://www.airbnb.com/rooms/...`) or US address/ZIP + bedrooms + nightly price (rejects non-US locations) |
| `moisha_update_my_price` | Updates your own nightly rate and recalculates positioning vs. neighborhood comps |
| `moisha_add_competitor` | Adds a competitor manually or bulk-imports pasted Airbnb search results text, classifying into `primary`, `secondary`, or `excluded` |
| `moisha_check_prices` | Checks live Airbnb map prices (when coordinates/room IDs exist) or records observed competitor rates, logging `$prev -> $new` (`%`) change events |
| `moisha_get_price_changes` | Returns the recent competitor price-change activity feed |

---

## Quick Start

### 1. Configure `.env`
```bash
cp .env.example .env
# Add OASIS_API_KEY=<your-oasis-api-key> to .env
.venv/bin/python -m oasis_imessage.moisha_server init-secrets
```

### 2. Create / Sync the `Moisha` Agent on Oasis
Creates (or updates) the **Moisha** agent in your Oasis workspace using [`docs/moisha_agent_prompt.md`](docs/moisha_agent_prompt.md) and saves `OASIS_AGENT_ID` to `.env`:
```bash
.venv/bin/python -m oasis_imessage.moisha_server sync-agent
```
Then on `https://joinoasis.com/agents/`:
1. Open **Moisha** → **Messaging → iMessage** to attach your iMessage number.
2. Once you deploy or tunnel this server over HTTPS, add `https://<your-host>/mcp/<MCP_PATH_TOKEN>` in **Oasis → Settings → Connections** and attach the Moisha MCP toolset to **Moisha**.

### 3. Seed Demo Data (Optional) & Run the MCP Server
```bash
# Optional: load the Washington, DC 20002 3BR rowhouse sample dataset
.venv/bin/python -m oasis_imessage.moisha_server seed-demo

# Print current local market benchmark
.venv/bin/python -m oasis_imessage.moisha_server status

# Start FastAPI MCP server on PORT (default 8080)
.venv/bin/python -m oasis_imessage.moisha_server serve
```

### 4. Run Automated Tests
```bash
.venv/bin/pytest -v
```

---

## Repository Layout

| Path | Purpose |
|---|---|
| `src/oasis_imessage/moisha_service.py` | Moisha US validation, strict comparable matching, Airbnb extractor, and persistent store |
| `src/oasis_imessage/mcp_server.py` | Stateless Streamable-HTTP MCP server (`POST /mcp/{token}`) exposing Moisha's 6 tools |
| `src/oasis_imessage/moisha_server.py` | CLI (`serve`, `sync-agent`, `seed-demo`, `status`, `init-secrets`) |
| `src/oasis_imessage/oasis_client.py` | Oasis REST API v1 client |
| `src/oasis_imessage/redaction.py` | Secret & PII log/payload redaction |
| `docs/moisha_agent_prompt.md` | Canonical Oasis system prompt for the **Moisha** agent |
