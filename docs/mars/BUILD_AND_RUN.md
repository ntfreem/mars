# Build and run MARS

This guide gets MARS (Multi API Router Service) running locally: as a web server with a chat UI and JSON
API, or as a terminal chat. It also covers running the tests. MARS lives in the `mars/` folder of the
repository (the one with `requirements.txt`), and **every command runs from that folder**:

```bash
cd mars
```

## 1. Prerequisites

| You need | Notes |
|---|---|
| Python 3.10 or newer | Tested with 3.12 |
| An Anthropic API key | From <https://console.anthropic.com>. MARS calls Claude for every message. |
| The keys your config's APIs need | None for `config/weather.yaml`. A Gridscan key for `config/cardano.yaml`: see [Get a Gridscan key](#get-a-gridscan-key). |
| Outbound HTTPS | To `api.anthropic.com` and your APIs' hosts |

### Get a Gridscan key

Only for `config/cardano.yaml`.

Gridscan issues free keys by email. They expire after 30 days, and signup is rate-limited per IP:

```bash
curl -X POST https://ada.api.gridscan.io/api/signup \
  -H 'Content-Type: application/json' \
  -d '{"email": "you@example.com", "label": "gridscan-agent"}'
```

The key arrives by email. The agent sends it to Gridscan as the `x-project-id` header.

## 2. Install

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

This installs the dependencies only. Run the commands below from this folder, so Python finds
`mars/` directly. That's the way to work on the code.

**Or install it as a package**, to use the agent from another project or from any folder:

```bash
pip install .                           # or: pip install /path/to/mars
mars-cli --help               # the terminal chat, installed as a command
```

## 3. Configure

The APIs come from a config file named by `MARS_CONFIG` (the format is in the
[README](../../mars/README.md#config-file)). Two ship with MARS:

- `config/weather.yaml`: Open-Meteo's public APIs. Needs nothing but `ANTHROPIC_API_KEY`.
- `config/cardano.yaml`: Gridscan, the BridgeBot knowledge base and the Midnight schedule. Reads the
  Cardano variables below.

A config file reads its keys from whatever variables it names with `${VAR}`. MARS's own variables:

| Variable | Required | Default | Used by |
|---|---|---|---|
| `MARS_CONFIG` | no, but set it | — | web server and CLI: the config file. Without it the Cardano setup is built from the Cardano variables (deprecated). |
| `ANTHROPIC_API_KEY` | yes | — | everything |
| `AGENT_MODEL` | no | `claude-sonnet-5-5` | the model, when the config doesn't set `agent.model` (both bundled configs read `${AGENT_MODEL}`) |
| `AGENT_TEST_PORT` | no | `8099` | `python -m mars.server` only |
| `AGENT_HOST` | no | `127.0.0.1` | `python -m mars.server` only. `0.0.0.0` listens on every network interface. |
| `AGENT_API_KEY` | no, but set it before exposing the server | — | web server: see [Securing the server](#securing-the-server) |
| `AGENT_CALLERS_FILE` | no | — | web server: a key per application, with its APIs, workspaces and knowledge classes (replaces `AGENT_API_KEY`) |
| `AGENT_CORS_ORIGINS` | no | none | web server: see [Securing the server](#securing-the-server) |
| `AGENT_REVISION` | no | — | shown by `GET /api/status` (e.g. the deployed git revision) |
| `EMERGENT_LLM_KEY` | no | — | Only for the Emergent hosting platform; used only when `ANTHROPIC_API_KEY` is unset |

The Cardano config's variables:

| Variable | Required | Default | Used for |
|---|---|---|---|
| `GRIDSCAN_API_KEY` | no | — | Gridscan's server key, for requests without a workspace only: a workspace always uses its own key. Unset: Gridscan loads without a key (status shows `needs_workspace_key`) |
| `GRIDSCAN_BASE_URL` | no | `https://ada.api.gridscan.io` | Gridscan |
| `BRIDGEBOT_KB_URL`, `BRIDGEBOT_KB_API_KEY` | no | — | the knowledge base (`bridgebot_kb`); left out when the URL is unset. Without `MARS_CONFIG`: `CARDANO_KB_BASE_URL`, `CARDANO_KB_API_KEY` |
| `BRIDGEBOT_KB_API_KEY_PUBLIC`, `BRIDGEBOT_KB_API_KEY_FULL` | with a callers file | — | the knowledge base keys for public-tier and full-tier callers |
| `BRIDGEBOT_KB_ENABLED`, `MIDNIGHT_API_ENABLED` | no | `true` | set `false` to leave an API out |

```bash
export MARS_CONFIG=config/weather.yaml       # or config/cardano.yaml, plus GRIDSCAN_API_KEY
export ANTHROPIC_API_KEY=sk-ant-...
```

Per-API settings (rate limit, timeout, operations, prompt text) are in the config file. History length,
session limits and token limits are `AgentConfig` settings in code: see the
[integration guide](API_INTEGRATION.md#configuration-reference).

## 4. Run the web server

```bash
uvicorn mars.server:app --port 8099
```

| URL | What it is |
|---|---|
| <http://localhost:8099/> | Chat UI |
| <http://localhost:8099/analytics> | API call analytics dashboard |
| <http://localhost:8099/docs> | FastAPI's interactive API docs |
| `http://localhost:8099/api/...` | The JSON API (see the [integration guide](API_INTEGRATION.md)) |

Check that it works:

```bash
curl -s localhost:8099/api/health
# {"status":"ok","tools_loaded":0,"initialized":false}   <- tools load on the first chat

curl -s localhost:8099/api/status          # the APIs that loaded, and the ones that didn't and why

curl -s -X POST localhost:8099/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message": "Will it rain in Galway tomorrow?", "session_id": "demo"}'
```

### Securing the server

By default the server only listens on this machine (`127.0.0.1`), and that is safe as it is. Before
anything else can reach it (another machine, a container port, a tunnel), set an API key:

```bash
export AGENT_API_KEY="$(openssl rand -hex 32)"    # or any long random string; keep it secret
uvicorn mars.server:app --host 0.0.0.0 --port 8099
```

- Every `/api/*` request must then send the header `X-API-Key: <the key>`; without it the server
  answers `401`. `/api/health` stays open for uptime checks.
- The chat UI and analytics pages ask for the key the first time, then keep it in that browser
  (`localStorage`). To change it, clear the site data or run
  `localStorage.removeItem('gridscanAgentApiKey')` in the browser console.
- Without `AGENT_API_KEY`, the server logs a warning at startup and anyone who can reach it can chat
  (on your Anthropic bill) and read every session.
- **Browsers on other websites:** by default, only the pages this server serves can call its API
  from a browser. To let your own web app call it directly, list that app's origins:
  `export AGENT_CORS_ORIGINS="https://app.example.com,https://admin.example.com"`.
  Servers and scripts (curl, Python) aren't affected by CORS.
- The key travels in a header, so use HTTPS (a reverse proxy such as nginx or Caddy) on any
  network you don't control.

### In a container

```bash
cd mars
docker build -t mars .
docker run --rm -p 127.0.0.1:8099:8099 -e MARS_CONFIG=config/weather.yaml -e ANTHROPIC_API_KEY=... mars
```

The image runs as a non-root user and has a health check on `/api/health`. Pass settings with `-e`
or `--env-file`; the image contains no `.env`. BridgeBot's `docker-compose.yml` builds it as the
`mars` service, with `MARS_REQUIRE_CALLER_KEY=true` and its own callers file.

## 5. Or run the terminal chat

```bash
python -m mars.cli       # or mars-cli, if installed as a package; reads MARS_CONFIG
# options: --model, --session, --anthropic-key (and, without MARS_CONFIG, --gridscan-key, --base-url)
```

At the `You >` prompt, type a question, or one of these commands: `tools` (list endpoints),
`memory` (what the session remembers), `log` (the last 10 API calls), `clear` (reset the
session), `quit`. The `/raw <question>` and `/tools` chat commands work here too.

## 6. Run the tests

```bash
pip install pytest
python -m pytest tests
```

The tests use fake APIs and a fake model, so they need no keys or network. The live tests (`test_*live*`) are
skipped unless their keys are set.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `ModuleNotFoundError: No module named 'mars'` | Not running from `mars/`. `cd` there first, or install the package (step 2). |
| `ModuleNotFoundError` for another module | The virtualenv isn't active, or dependencies weren't installed. Activate it and repeat step 2. |
| Reply text starts with `LLM error: … Missing Anthropic API Key` | `ANTHROPIC_API_KEY` isn't set in the shell that started the server. The HTTP status is still `200`. |
| Replies say an API returned `401` | That API's key is missing, wrong or expired (Gridscan's free keys last 30 days). `GET /api/status?deep=true` checks keys for APIs with a `health.auth_check`. |
| An API is missing from `/api/status` | It's under `unavailable` with the reason: a variable not set, `enabled: false`, or its OpenAPI description didn't load. |
| Startup fails with a config error | The message names the file and field, e.g. `apis[weather].match[0]: not a valid regular expression`. |
| `address already in use` | Something else is on port 8099. Pick another with `--port`. |
| First message is slow | The first chat fetches the OpenAPI descriptions and builds the tools. Later messages skip this. |
| `I made several API calls but couldn't complete the analysis` | The model used all its tool rounds (`agent.max_tool_rounds`). Ask a narrower question, or raise it. |

## Known issues

Limits of the current design, so nobody is surprised.

1. **Sessions live in memory.** They're lost on restart, and separate worker processes don't share
   them. (They are bounded: idle sessions are forgotten after an hour, and at most 1,000 are kept.)
2. **One shared key:** `AGENT_API_KEY` is a single key for everyone, and every key holder can read
   every session. For per-user access, embed the agent in your own API (integration guide, option B).
