# MARS (Multi API Router Service)

MARS lets Claude answer questions with live data from any set of HTTP APIs that have an OpenAPI
description. You list the APIs in a config file; MARS turns their operations into tools, picks the APIs
each question needs, calls them, and answers with what they returned. It keeps per-session history, so
follow-up questions work.

It ships with two configs:

| Config | APIs | Keys needed |
|---|---|---|
| `config/cardano.yaml` | Gridscan (Cardano chain data), the BridgeBot knowledge base (bridgebot-kb-api), the Midnight Glacier Drop redemption schedule. Uses the `cardano` plug-in. | Anthropic, Gridscan; the knowledge base's URL and key if you use it |
| `config/weather.yaml` | Open-Meteo's forecast, historical weather, air quality and place search | Anthropic only |

Use it as a web server (chat UI and JSON API), as a terminal chat, or embedded in your own Python app.
MARS was the Gridscan agent; spec 001 (`specs/001-mars/spec.md`) made it general.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export ANTHROPIC_API_KEY=sk-ant-...
export MARS_CONFIG=config/weather.yaml      # no other keys needed

uvicorn mars.server:app --port 8099        # chat UI at http://localhost:8099
python -m mars.cli                         # or chat in the terminal
pip install pytest pytest-asyncio && python -m pytest tests   # tests (no keys or network)
```

For Cardano:

```bash
export MARS_CONFIG=config/cardano.yaml
export GRIDSCAN_API_KEY=your-gridscan-key
export BRIDGEBOT_KB_URL=http://your-kb-host:port   # optional: the knowledge base
export BRIDGEBOT_KB_API_KEY=bbkb_your_key
```

`GET /api/status` lists the APIs that loaded and, under `unavailable`, the ones that didn't and why.

## Config file

```yaml
agent:
  name: Helpdesk assistant
  model: claude-sonnet-5-5           # the default
  max_tool_rounds: 10                # model steps per question
  instructions: {file: helpdesk.md}  # or text; omitted: short generic instructions
  plugins: []                        # domain logic, e.g. [cardano] (see Plug-ins)
  routing:                           # optional (see Routing)
    mode: auto                       # or fixed, with apis: [helpdesk]
    together: [{apis: [helpdesk, handbook], match: ['explain\s+ticket']}]
apis:
  - id: helpdesk                     # tool names become helpdesk_<operationId>
    name: Helpdesk API
    description: Support tickets and their history.    # routing reads this: make it specific
    base_url: https://helpdesk.example.com
    openapi: https://helpdesk.example.com/openapi.json   # a URL, a file, or {url: ..., file: ...}
    auth: {header: Authorization, prefix: "Bearer ", key: "${HELPDESK_TOKEN}"}
    headers: {accept: application/json}                 # sent on every call
    operations: {exclude: [deleteTicket]}               # also allow: [...] and tags: [...]
    rate_limit_per_minute: 50
    timeout: 30
    health: {path: /health, auth_check: whoami}         # or {url: ...}; auth_check: an operation to test the key
    instructions: Ticket ids look like T-123.           # prompt text while this API is in play (or {file: ...})
    match: ['\bT-\d+\b']                               # patterns that mean a question is for this API
    weak_match: []                                      # patterns that mean it may be (see Routing)
    priority_operations: [getTicket, listTickets]       # shortlist when several APIs are in play
    companions: [customers]                             # comes along whenever this API is used
    transforms: []                                      # result transforms: evidence, or a plug-in's
    # access: workspace_knowledge                       # per-caller workspace and knowledge limits
    # enabled: ${HELPDESK_ENABLED:-true}
```

- **Secrets stay out of the file.** `${VAR}` is read from the environment and `${VAR:-default}` falls back
  to a default. An API whose variable is missing is skipped and reported under `unavailable`; MARS runs
  with the rest. So does an API whose OpenAPI description won't load.
- **Relative file paths** are relative to the config file.
- **Mistakes are errors that name the field**: a misspelt key, an unknown API in `companions`, a regular
  expression that doesn't compile.
- **Operations:** the model can call every operation you leave in, including ones that write. Use `allow`,
  `exclude` or `tags` to keep only what it should use.
- **`transforms`:** `evidence` (built in) keeps knowledge entries with their sources and returns them as the
  answer's `evidence`. Plug-ins add more: `cardano` adds `unix_times_utc` and `cardano_token_amounts`.
- **`access: workspace_knowledge`:** for a knowledge base like bridgebot-kb-api. With a callers file
  (`AGENT_CALLERS_FILE`), each caller's requests carry only its workspace and knowledge classes and use the
  key for its tier (`auth.key_by_tier: {public: ..., full: ...}`), and records outside them are dropped.
  Such an API's tools can't be called directly; `/api/evidence` serves its results.

`config/weather.yaml` is a short, complete example to copy from.

## Routing

For each question MARS picks the APIs to offer the model, from those loaded and allowed for the caller. A
companion isn't picked on its own: it comes with its API. In order:

1. **`routing.mode: fixed`** uses `routing.apis`, always.
2. **Only one API:** that one, with no routing call.
3. **`routing.together`:** a question matching a rule's patterns goes to all of its APIs.
4. **`match`:** if exactly one API's patterns match, that API, with no model call. Not if another API's
   `weak_match` also matches outside that match. In `config/cardano.yaml`, "what is the X" stops "what is
   the eUTXO model?" going to chain data alone, while "what is the latest block?" still does.
5. **Follow-up** ("and that one?", "what about…"): the APIs the last answer used.
6. **Model call:** one small call is given each API's `id`, `name` and `description` and answers a JSON list
   of ids. Unknown ids are dropped; an empty or failed answer means every API.

Patterns are regular expressions, matched case-insensitively. They're optional: without them every
question makes the routing call when there's more than one API. Patterns save that call on the questions
you can recognise.

While answering:

- With several APIs in play, each starts with its `priority_operations`, and the model can call
  `load_more_tools` for the rest.
- If routing missed an API, the model can call `use_more_apis` once per question. It lists the caller's
  other APIs with their descriptions.
- A tool of an API that isn't in play is refused.

## Plug-ins

Domain logic that MARS calls at fixed points, switched on in `agent.plugins`. Without one, nothing
domain-specific runs. There is one so far:

- **`cardano`** (`plugins: [{cardano: {chain_api: gridscan}}]`): checks the Cardano identifiers in each
  question (bech32 prefixes and checksums; a 64-hex hash is looked up on `chain_api` to tell a transaction
  from a block), remembers identifiers so "that address" or "the tx ending 92b" resolve, writes shortened
  ones in full in replies, treats `chain_api`'s 404 on a valid address as "never used", provides
  `/api/identify`, and adds the two transforms above.

A plug-in is a subclass of `mars.plugins.Plugin`, registered in `mars.plugins.PLUGINS`. Its hooks are
`inspect_message`, `identify`, `remember`, `expand_references`, `on_not_found`, and named `transforms`.

## In your own code

```python
from mars import MarsAgent
from mars.config_file import load_config

agent = MarsAgent(config=load_config("config/weather.yaml"))   # ANTHROPIC_API_KEY from the environment
await agent.initialize()
result = await agent.chat("session-1", "Will it rain in Galway tomorrow?")
print(result["reply"], result["apis_used"])
```

## Without a config file (deprecated)

Without `MARS_CONFIG`, MARS loads `config/cardano.yaml` with the old environment variables
(`GRIDSCAN_API_KEY`, `CARDANO_KB_BASE_URL`, `CARDANO_KB_API_KEY`, `AGENT_API_ROUTING_MODE`, ...) and logs
that this is deprecated. `MarsAgent(gridscan_api_key=...)` works the same way.

## Workspace API sets

A caller such as BridgeBot can give each of its workspaces its own set: some of the config's APIs
(optionally with the workspace's own key) plus APIs the workspace added, each from its OpenAPI
description. A request for a workspace that names its set's version uses that set only. Sets live in
memory; MARS answers `409` when it doesn't hold the version, and the caller sends it again. See
[Workspace API sets](https://github.com/ntfreem/mars/blob/main/docs/mars/API_INTEGRATION.md#workspace-api-sets).

## Documentation

- [Build and run](https://github.com/ntfreem/mars/blob/main/docs/mars/BUILD_AND_RUN.md):
  install, configuration, securing the server, tests, troubleshooting.
- [API integration](https://github.com/ntfreem/mars/blob/main/docs/mars/API_INTEGRATION.md):
  the HTTP API, embedding MARS, adding your own APIs.

## Layout

```
mars/
├── agent.py         # MarsAgent: routing, the model and tool loop, chat()
├── config_file.py   # reads a MARS config file (and the deprecated environment setup)
├── config.py        # AgentConfig and APIRegistration
├── registry.py      # loads each API: OpenAPI → tools, its client, health
├── spec_loader.py   # OpenAPI description → tool definitions
├── api_client.py    # HTTP client per API: auth, rate limit, circuit breaker, call log
├── access.py        # per-caller limits (callers file) and the workspace_knowledge policy
├── workspace_apis.py  # each workspace's own set of APIs, and the safety rules for them
├── context.py       # per-session history and memory
├── plugins/         # domain plug-ins: cardano/
├── cli.py           # terminal chat (mars-cli)
└── server.py        # FastAPI server: chat UI, analytics page, JSON API
config/              # cardano.yaml, weather.yaml and their instruction files
specs/               # OpenAPI files used by the configs
tests/               # pytest suite (fake model and APIs; no keys or network)
```

## License

MIT (see `LICENSE`).
