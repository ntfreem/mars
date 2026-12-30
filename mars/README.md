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
export BRIDGEBOT_KB_URL=http://your-kb-host:port
export BRIDGEBOT_KB_API_KEY=bbkb_your_key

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
  instructions: You answer questions about support tickets.   # or {file: helpdesk.md}; omitted: generic ones
  plugins: []                        # domain logic, e.g. [cardano] (see Plug-ins)
  routing:                           # optional (see Routing)
    mode: auto                       # or fixed, with apis: [helpdesk]
    together: [{apis: [helpdesk, handbook], match: ['explain\s+ticket']}]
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
    health: {path: /health, auth_check: whoami}         # or {url: ...}; auth_check: an operation to test the key
    instructions: Ticket ids look like T-123.           # prompt text while this API is in play (or {file: ...})
    priority_operations: [getTicket, listTickets]       # shortlist when several APIs are in play
    companions: [customers]                             # offered whenever this API is
    transforms: []                                      # result transforms: evidence, or a plug-in's
    match: ['\bT-\d+\b']                               # patterns that mean a question is for this API
    weak_match: []                                      # patterns that mean it may be (see Routing)
    # access: workspace_knowledge                       # per-caller workspace and knowledge limits (below)
```

Keys never go in the file: `${VAR}` is read from the environment and `${VAR:-default}` falls back to a
default. An API whose variable is missing is skipped and reported under `unavailable`. Relative file
paths are relative to the config file. A misspelt field is an error that names it.

- **`transforms`**: `evidence` (built in) keeps knowledge entries with their sources and returns them as the
  answer's evidence. Plug-ins add more: `cardano` adds `unix_times_utc` and `cardano_token_amounts`.
- **`access: workspace_knowledge`**: for an API like bridgebot-kb-api. With a callers file
  (`AGENT_CALLERS_FILE`) each caller's requests carry only its workspace and knowledge classes, use the key
  for its tier (`auth.key_by_tier: {public: ..., full: ...}`), and records outside them are dropped. Such an
  API's tools can't be called directly (`/api/tools/{name}/call`); `/api/evidence` serves its results.

### Routing

For each question MARS picks the APIs to offer the model, from those loaded and allowed for the caller. A
companion isn't picked on its own: it comes with its API. In order:

1. **`routing.mode: fixed`** uses `routing.apis`, always.
2. **Only one API:** that one, with no routing call.
3. **`routing.together`**: a question matching a rule's patterns goes to all of its APIs.
4. **`match`**: if exactly one API's patterns match, that API, with no model call. Not if another API's
   `weak_match` also matches outside that match: "what is the X" in `config/cardano.yaml` stops "what is the
   eUTXO model?" going to chain data alone, while "what is the latest block?" still does.
5. **Follow-up** ("and that one?", "what about…"): the APIs the last answer used.
6. **Model call:** one small call is given each API's `id`, `name` and `description` and answers a JSON list
   of ids. Unknown ids are dropped; an empty or failed answer means every API. Good descriptions matter.

Patterns are regular expressions, matched case-insensitively. With several APIs in play each starts with
its `priority_operations` and the model can call `load_more_tools` for the rest. If routing missed an API,
the model can call `use_more_apis` once per question: it lists the caller's other APIs with their
descriptions. A tool of an API that isn't in play is refused.

### Plug-ins

Domain logic MARS calls at fixed points, switched on in `agent.plugins`. Without one, nothing
domain-specific runs. There is one so far:

- **`cardano`** (`plugins: [{cardano: {chain_api: gridscan}}]`): checks the Cardano identifiers in each
  question (bech32 prefixes and checksums; a 64-hex hash is looked up on `chain_api` to tell a transaction
  from a block), remembers identifiers so "that address" or "the tx ending 92b" resolve, writes shortened
  ones in full in replies, treats `chain_api`'s 404 on a valid address as "never used", provides
  `/api/identify`, and adds the two transforms above.

Without `MARS_CONFIG`, MARS loads `config/cardano.yaml` with the old variable names (`CARDANO_KB_BASE_URL`,
`CARDANO_KB_API_KEY`, ...) and logs that this is deprecated.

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
