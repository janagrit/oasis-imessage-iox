# Oasis iMessage Assistant & Custom MCP Toolkit

Personal iMessage integration powered by an **Oasis** AI teammate (`cairnblue`), with a local Python toolkit for inspecting/updating your Oasis workspace via REST API and exposing custom **MCP (Model Context Protocol)** tools over HTTPS.

*(Previously wired to IOX for event offer discovery; now disconnected from IOX for standalone use.)*

---

## How It Works Now

```text
iPhone (iMessage)  <──>  Oasis Cloud Teammate ("cairnblue")  ──(optional)──>  Custom MCP Server (/mcp/<token>)
```

1. **Direct iMessage Chat (Active Now — Cloud Only):**
   - Your registered iPhone texts `cairnblue`'s Oasis iMessage number.
   - Oasis routes the message to `cairnblue` (`claude-sonnet` / Cortex) using its general-purpose personal assistant system prompt.
   - Replies arrive directly in the same iMessage thread—no local server needs to be running for normal chat.
   - *Note:* Oasis REST room APIs (`GET/POST /rooms/{id}/messages`) only see Oasis web-chat rooms, not iMessage threads. Custom capabilities reach iMessage by attaching **MCP servers** (or Composio toolkits) to the Oasis teammate.

2. **Custom Tools via MCP (Optional Backend in This Repo):**
   - [`src/oasis_imessage/mcp_server.py`](src/oasis_imessage/mcp_server.py) implements a stateless **Streamable-HTTP MCP server** (`POST /mcp/<MCP_PATH_TOKEN>`).
   - Because Oasis custom connectors take a server URL with no auth headers, the secret `<MCP_PATH_TOKEN>` in the URL acts as a constant-time verified credential (returning `404` on mismatch and disabling Uvicorn access logs so tokens never leak).
   - Expose this server publicly (e.g., Cloud Run, Fly.io, Railway, ngrok) and add `https://<your-host>/mcp/<MCP_PATH_TOKEN>` in **Oasis → Settings → Connections** to give your iMessage assistant custom Python tools.

3. **Workspace & Agent Management via Oasis REST API:**
   - [`src/oasis_imessage/oasis_client.py`](src/oasis_imessage/oasis_client.py) wraps `https://api.joinoasis.com/api/v1` (`X-API-Key` auth, retries, secret/PII redaction).
   - Supports inspecting orgs, agents, and web rooms (`GET /me/organization`, `GET /organizations/{org_id}/agents`, `GET /agents/{agent_id}`) as well as updating agent configuration/prompts (`PUT /agents/{agent_id}`).

---

## Quick Setup

1. Create a workspace API key in Oasis (**Settings → API**).
2. Configure `.env` locally (gitignored, `chmod 600`):
   ```bash
   cp .env.example .env
   # Set OASIS_API_KEY=<your-key> in .env
   ```
3. Generate local webhook / MCP path secrets if running the custom server:
   ```bash
   .venv/bin/python -m oasis_imessage.shop_server init-secrets
   ```

---

## Useful Commands

### Inspect Workspace, Agents & Web Rooms
```bash
.venv/bin/python -m oasis_imessage.discover check
```

### Update Agent System Prompt via API
```python
from oasis_imessage.config import Settings
from oasis_imessage.oasis_client import OasisClient

settings = Settings.from_env()
with OasisClient(settings.oasis_api_key, base_url=settings.oasis_base_url) as client:
    client.request(
        "PUT",
        "/agents/bac3ab97-c220-4541-b82c-8c9efcb7535b",
        json_body={"system_prompt": "Your custom iMessage assistant instructions..."},
    )
```

### Run the Custom MCP / Webhook Server Locally
```bash
.venv/bin/python -m oasis_imessage.shop_server serve
# Serves POST /mcp/<MCP_PATH_TOKEN> on PORT (default 8080)
```

### Run Automated Tests
```bash
.venv/bin/pytest -v
```

---

## Repository Layout

| File | Purpose |
|---|---|
| `src/oasis_imessage/oasis_client.py` | Oasis REST API v1 client (`GET/PUT` agents, orgs, web rooms) |
| `src/oasis_imessage/mcp_server.py` | Stateless Streamable-HTTP MCP server (`POST /mcp/{token}`) for custom iMessage tools |
| `src/oasis_imessage/discover.py` | CLI to inspect Oasis workspace, teammates, rooms, and triggers |
| `src/oasis_imessage/redaction.py` | Secret & phone-number redaction filter for logs and payloads |
| `src/oasis_imessage/webhook_server.py` | FastAPI app wiring `/healthz`, webhook routes, and MCP routes |
| `src/oasis_imessage/echo_worker.py` | Oasis web-room polling/echo worker with persistent deduplication |
| `src/oasis_imessage/iox_*.py`, `shop_*.py` | Legacy IOX shopping/offer flow modules (kept as reference or ready to remove) |
