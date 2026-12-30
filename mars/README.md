# MARS (Multi API Router Service)

Formerly the Gridscan agent. MARS is becoming a general agent that can be given any set of APIs (see
`specs/001-mars/spec.md`). Its APIs are listed in a config file, named by `MARS_CONFIG`; it ships with
`config/cardano.yaml`, the Cardano setup described below.

A Python package that answers questions about the **Cardano blockchain** with live data from the
[Gridscan API](https://ada.api.gridscan.io) and technical knowledge from the **Cardano Knowledge Base API**.

With both Cardano APIs loaded, the agent decides whether a question needs blockchain data (Gridscan),
technical documentation (Cardano KB), or both, then retrieves, combines, and explains using evidence
from both sources. With one API, or a config that isn't about Cardano, every loaded API is offered.

| API | Purpose | Endpoints |
|-----|---------|-----------|
| Gridscan | Live blockchain data: transactions, blocks, addresses, staking, governance, assets | 89 |
| Cardano KB | Technical documentation: CIPs, protocol specs, developer guides, Cardano knowledge | 32 |

Use it as a web server (chat UI + JSON API), as a terminal chat, or embedded in your own Python app.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export MARS_CONFIG=config/cardano.yaml   # which APIs to use (see "Config file" below)
export ANTHROPIC_API_KEY=sk-ant-...
export GRIDSCAN_API_KEY=your-gridscan-key

# Optional: the knowledge base (bridgebot-kb-api)
export CARDANO_KB_BASE_URL=http://your-kb-host:port
export CARDANO_KB_API_KEY=bbkb_your_key

uvicorn mars.server:app --port 8099     # chat UI at http://localhost:8099
python -m mars.cli                      # or chat in the terminal
pip install pytest pytest-asyncio && python -m pytest tests   # tests (no keys needed)
```

Without a knowledge base URL, the agent uses Gridscan and Midnight. `GET /api/status` lists the APIs
that loaded, and under `unavailable` the ones that didn't and why.

### Config file

```yaml
agent:
  name: Helpdesk assistant
  model: claude-sonnet-5-5           # the default
  max_tool_rounds: 10
  instructions: You answer questions about support tickets.   # omitted: the built-in Cardano instructions
apis:
  - id: helpdesk                     # tool names become helpdesk_<operationId>
    name: Helpdesk API
    description: Support tickets and customers.
    base_url: https://helpdesk.example.com
    openapi: https://helpdesk.example.com/openapi.json   # a URL, a file, or {url: ..., file: ...}
    auth: {header: Authorization, prefix: "Bearer ", key: "${HELPDESK_TOKEN}"}
    operations: {exclude: [deleteTicket]}               # also allow: [...] and tags: [...]
    rate_limit_per_minute: 50
    timeout: 30
    health: {path: /health}                             # or {url: ...}
```

Keys never go in the file: `${VAR}` is read from the environment and `${VAR:-default}` falls back to a
default. An API whose variable is missing is skipped and reported under `unavailable`. Relative file
paths are relative to the config file. A misspelt field is an error that names it; fields from later
steps of the spec (`companions`, `plugins`, `match`, ...) are refused until they exist.

Without `MARS_CONFIG`, MARS builds the Cardano setup from the environment variables as before and logs
that this is deprecated.

In your own code:

```python
from mars import MarsAgent

agent = MarsAgent()                  # reads ANTHROPIC_API_KEY and GRIDSCAN_API_KEY
await agent.initialize()
result = await agent.chat("session-1", "Show me the latest block")
print(result["reply"])
```

## Documentation

- [Build and run](https://github.com/ntfreem/mars/blob/main/docs/mars/BUILD_AND_RUN.md):
  install, configuration, securing the server (`AGENT_API_KEY`), tests, troubleshooting.
- [API integration](https://github.com/ntfreem/mars/blob/main/docs/mars/API_INTEGRATION.md):
  the HTTP API, embedding the agent, `AgentConfig` settings, using it with another OpenAPI service.

## Layout

```
mars/
├── agent.py         # orchestrator: model + tools + memory; chat()
├── spec_loader.py   # OpenAPI spec → tool definitions
├── api_client.py    # Gridscan HTTP client: auth, rate limit, call log, analytics
├── context.py       # per-session history and remembered identifiers
├── config.py        # AgentConfig and the system prompt
├── cli.py           # terminal chat (mars-cli)
└── server.py        # FastAPI server: chat UI, analytics page, JSON API
tests/               # pytest suite (fake model and API; no keys or network)
```

## License

MIT (see `LICENSE`).
