# Integrate MARS with your systems and APIs

There are three ways to connect the agent to other systems:

| Option | Use it when |
|---|---|
| [A. Call the agent's HTTP API](#a-call-the-agents-http-api) | Your app is in any language and you want the agent as a separate service |
| [B. Embed it in your own Python API](#b-embed-it-in-your-own-python-api) | You already have a Python (FastAPI etc.) service and want to add auth, limits and your own routes |
| [C. Add your own APIs](#c-add-your-own-apis) | You want MARS to answer with data from APIs of your own |

To install and run, see [Build and run](BUILD_AND_RUN.md) first.

---

## A. Call the agent's HTTP API

Start the server (`uvicorn mars.server:app --port 8099`), then call it from your app.

### Authentication

If the server was started with `AGENT_API_KEY` set (see
[Securing the server](BUILD_AND_RUN.md#securing-the-server)), send it on every `/api/*` request
except `/api/health`:

```
X-API-Key: <the key>
```

A missing or wrong key gets `401 {"detail": "Missing or wrong X-API-Key header"}`. The examples
below read the key from the `AGENT_API_KEY` environment variable; if the server has no key, the
header is simply ignored.

### `POST /api/chat`

Request:

```json
{
  "message": "What pool is stake1u9... delegated to?",
  "session_id": "user-42"
}
```

| Field | Notes |
|---|---|
| `message` | Required, non-empty. May start with `/raw ` or be `/tools` (see [Chat commands](#chat-commands)). |
| `session_id` | Optional. Messages with the same ID share history and remembered identifiers. If you leave it empty, the server makes a new UUID and returns it; send that back to continue the conversation. Use a stable per-user or per-channel ID. |
| `apis` | Optional. A list of configured API ids: only these are used for this message. It narrows what the caller may use and never widens it. |
| `api_key` | Optional. An Anthropic key for this request only, instead of the server's `ANTHROPIC_API_KEY`. Never stored or logged. |

Response (`200`):

```json
{
  "reply": "That account is delegated to pool `pool1...` ...",
  "tool_calls": [
    {
      "tool": "account_summary_api_accounts_stake_address_",
      "endpoint": "GET /api/accounts/stake1...",
      "status_code": 200,
      "duration_ms": 184,
      "success": true,
      "arguments": {"stake_address": "stake1..."}
    }
  ],
  "session_id": "user-42",
  "tokens_used": {"input": 5120, "output": 230},
  "raw_json": null,
  "model": "claude-sonnet-5-5",
  "key_source": "operator",
  "apis_used": ["gridscan"],
  "evidence": []
}
```

| Field | Notes |
|---|---|
| `reply` | Markdown text to show the user. Identifiers are written in full, in backticks. |
| `tool_calls` | Every API call made for this message, in order. Each has `api_id`. |
| `tokens_used` | Claude input and output tokens for this message (all tool rounds). |
| `raw_json` | `null` normally. For `/raw` messages, a list of `{"tool", "endpoint", "api_id", "data"}` with each complete API response. |
| `apis_used` | The API ids called for this message. |
| `model`, `key_source` | The model used, and whose Anthropic key: `request` (the `api_key` field) or `operator`. |
| `evidence` | Knowledge entries the answer used, from APIs with the `evidence` transform: id, title, class, URL and text. Empty otherwise. |

Errors:

| Status | When |
|---|---|
| `400` | `message` is empty |
| `401` | The server has `AGENT_API_KEY` set and the `X-API-Key` header is missing or wrong |
| `500` | Unexpected failure inside the agent |
| `200` with `reply` starting `LLM error:` | The call to Claude failed (bad key, rate limit, outage). **Check for this prefix**: the status is still 200. |

### Chat commands

| Message | Result |
|---|---|
| `/raw <question>` | `reply` is the complete API JSON in code blocks, and `raw_json` holds the parsed data. No summary. |
| `/tools` | `reply` lists every endpoint, grouped by category. Doesn't call Claude. |

### Other endpoints

| Method and path | Returns |
|---|---|
| `GET /api/health` | `{"status": "ok", "tools_loaded": 4, "initialized": true, "apis": {...}, "unavailable": {...}}` (tools load on the first chat). No key needed. |
| `GET /api/status` | Version, uptime, `agent` (the config's name), each loaded API (`name`, `tools`, `healthy`, `circuit_breaker`), `tools_total`, and `unavailable` with each reason. With `?deep=true` it also checks that each API is reachable and, for APIs with a `health.auth_check`, that the server's key works. |
| `GET /api/tools` | `{"count": 4, "tools": ["places_searchPlaces", ...]}` |
| `POST /api/tools/{tool}/call` | Calls one tool with `{"arguments": {...}}`, without the model: a fixed lookup. Read-only (GET) tools of APIs without an `access` policy only. `404` unknown tool, `403` not allowed, `422` unknown argument. |
| `GET /api/caller` | With a callers file: which application the key belongs to, its APIs, workspaces and knowledge classes. Never a secret. |
| `POST /api/identify` | With the `cardano` plug-in: classifies the Cardano identifiers in `{"text": ...}`. Without a plug-in: `{"identifiers": []}`. |
| `POST /api/evidence`, `POST /api/evidence/entries` | Knowledge search and entry lookup on the `workspace_knowledge` API, limited to the caller's workspace and classes. |
| `GET /api/sessions` | `{"sessions": ["user-42", ...]}`: sessions active within the last hour |
| `GET /api/sessions/{id}/memory` | What the session remembers: identifiers (addresses, tx and block hashes, pool IDs, last entity, with the cardano plug-in) and `last_api_consulted`, the APIs the last answer used (one id, or several joined with ", "; it was "both" before) |
| `DELETE /api/sessions/{id}` | Clears a session's history and memory |
| `GET /api/log` | The last 100 API calls (with a callers file, only this caller's) |
| `GET /api/analytics` | Calls, errors and latency per endpoint, since the server started |
| `PUT /api/workspaces/{ws}/apis` | Replaces a workspace's set of APIs (see [Workspace API sets](#workspace-api-sets)). |
| `GET /api/workspaces/{ws}/apis` | The set MARS holds for a workspace: version, ready-made ids, each own API's tools and state. Never a key. |
| `DELETE /api/workspaces/{ws}/apis` | Forgets a workspace's set. |
| `POST /api/openapi/preview` | The operations in an OpenAPI description (`{base_url, openapi: {url} or {document}}`), each with `usable` (GET only). Stores nothing. |

Interactive docs for all of these are at `http://localhost:8099/docs`.

### Examples

curl:

```bash
curl -s -X POST localhost:8099/api/chat -H 'Content-Type: application/json' \
  -H "X-API-Key: $AGENT_API_KEY" \
  -d '{"message": "Show me the latest block", "session_id": "demo"}'
```

Python:

```python
import os
import httpx

HEADERS = {"X-API-Key": os.environ.get("AGENT_API_KEY", "")}

def ask(message: str, session_id: str) -> str:
    r = httpx.post("http://localhost:8099/api/chat", headers=HEADERS,
                   json={"message": message, "session_id": session_id}, timeout=120)
    r.raise_for_status()
    reply = r.json()["reply"]
    if reply.startswith("LLM error:"):
        raise RuntimeError(reply)
    return reply

print(ask("Show me the latest block", "demo"))
print(ask("What transactions are in it?", "demo"))   # same session: it knows which block
```

JavaScript (Node, or a server-side route; see the note below for browsers):

```js
const res = await fetch("http://localhost:8099/api/chat", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-API-Key": process.env.AGENT_API_KEY },
  body: JSON.stringify({ message: "Show me the latest block", session_id: "demo" }),
});
const { reply, tool_calls } = await res.json();
```

Use a generous client timeout (60–120 s). One message can trigger several API calls and up to
6 Claude calls.

A browser page on another site can only call the agent if that site's origin is listed in
`AGENT_CORS_ORIGINS`. Even then, the key would be visible to anyone using that page. For a public
web app, call the agent from your app's backend instead, and keep the key there.

### Workspace API sets

A caller that serves several workspaces (BridgeBot) can give each workspace its own set of APIs. Its
callers-file entry needs `"manage_workspace_apis": true`, and it may manage only its own workspaces.

```json
PUT /api/workspaces/ws-1/apis
{"version": "3f9a…",
 "ready_made": ["bridgebot_kb", {"id": "gridscan", "key": "<the workspace's own Gridscan key>"}],
 "apis": [{"id": "forecast", "name": "Forecast", "description": "Weather forecasts for any place",
           "base_url": "https://api.open-meteo.com",
           "openapi": {"url": "https://example.com/forecast-openapi.json"},
           "auth": {"header": "Authorization", "prefix": "Bearer ", "key": "…"},
           "operations": ["getForecast"], "auth_check": "getForecast"}]}
→ {"version": "3f9a…", "loaded": {"bridgebot_kb": 9, "gridscan": 120, "forecast": 1}, "unavailable": {}}
```

- **Ready-made APIs** are the config file's. `key` replaces the server's key for that API, for this
  workspace only (APIs with an `access` policy, or no auth header, take no key).
- **Own APIs:** at most 10 per workspace and 100 operations each. `openapi` is a URL or the document
  itself (JSON or YAML, up to 2 MB). Without `operations`, every GET operation. An API that can't
  load is listed under `unavailable` with the reason; a malformed set is `422 {api, field, message}`
  and changes nothing.
- **Chat:** send `workspace_apis_version` with `X-Workspace-Id`. MARS then uses that workspace's set
  only. If it doesn't hold that version (it restarted, or the set changed) it answers
  `409 {"detail": "workspace_apis_outdated", "have": …}` without calling the model: send the set
  and retry. MARS keeps sets in memory only.
- **Safety for own APIs:** https only; redirects aren't followed; a host resolving to a private,
  loopback, link-local (169.254.169.254), multicast or reserved address is refused, and the
  connection goes to the address that was checked. `MARS_ALLOWED_PRIVATE_HOSTS` lists internal host
  names the operator allows. GET only, responses cut at 2 MB, 20 s timeout, 30 calls a minute per API.
  Keys are sent only in their header and never logged or returned. Own APIs' tools can't be called
  through `/api/tools/{tool}/call`.

### The caller's Anthropic key only

With `MARS_REQUIRE_CALLER_KEY=true`, MARS never uses an Anthropic key of its own: every chat must send
`api_key`, or it gets `400 {"detail": "This server needs the caller's Anthropic key (api_key)"}`.
BridgeBot runs MARS this way, so each workspace's usage is paid with BridgeBot's key for it.

### Before exposing it

- Set `AGENT_API_KEY` and serve it over HTTPS (see [Securing the server](BUILD_AND_RUN.md#securing-the-server)).
- The key is shared: anyone holding it can list and read every session, and there's no per-user
  rate limit. If your users shouldn't share one key, use option B and expose only your own
  authenticated route, with the agent's server kept private.

---

## B. Embed it in your own Python API

Use one `MarsAgent` for the whole process: it holds the tools, the rate limiters and every
session. Call `chat()` per request.

```python
import os
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel
from mars import AgentConfig, MarsAgent
from mars.config_file import load_config

# The config file's APIs; the Anthropic key stays in the environment.
agent = MarsAgent(config=load_config(os.environ["MARS_CONFIG"],
                                     base=AgentConfig(anthropic_api_key=os.environ["ANTHROPIC_API_KEY"])))
app = FastAPI()

@app.on_event("startup")
async def startup():
    await agent.initialize()          # load the OpenAPI descriptions and build tools once, up front

@app.on_event("shutdown")
async def shutdown():
    await agent.close()

def current_user_id() -> str:         # replace with your real authentication
    ...

class Ask(BaseModel):
    message: str

@app.post("/assistant/ask")
async def ask(body: Ask, user_id: str = Depends(current_user_id)):
    result = await agent.chat(session_id=f"user:{user_id}", user_message=body.message)
    if result["reply"].startswith("LLM error:"):
        raise HTTPException(502, "The assistant is unavailable, try again shortly")
    return {"reply": result["reply"], "apis": result["apis_used"]}
```

The same pattern works in a Discord, Telegram or Slack bot: use the channel or user ID as
`session_id` and send back `result["reply"]`.

Other methods on `MarsAgent`:

| Method or property | Use |
|---|---|
| `await chat(session_id, message)` | Returns the dict described in option A |
| `get_session_memory(session_id)` | What the session remembers |
| `clear_session(session_id)` / `list_sessions()` | Session management |
| `api_call_log` / `api_analytics` | API call log and per-endpoint stats |
| `registry` | The loaded APIs: `api_ids`, `registration(id)`, `unavailable`, `health_check(id)` |
| `add_api(api_id, tools, client, **fields)` | Add an API from ready-made tool definitions and your own client (anything with `call_tool`) |
| `tool_names` / `tool_count` | The endpoints available as tools |

Things to know:

- **Concurrency:** `chat()` is fully async, so one process serves many chats at once. Avoid
  sending two messages for the *same* session at the same time: their history would interleave.
  If you run several worker processes, each has its own sessions, so route a session to one
  worker (sticky sessions) or keep one process.
- **Memory is in-process and bounded:** sessions are lost on restart. A session idle for an hour
  is forgotten, and at most 1,000 are kept (the least recently active go first). The API call log
  keeps the latest 10,000 calls; analytics still count every call. All three limits are
  `AgentConfig` settings (below).
- **Keys:** if `anthropic_api_key` is empty, MARS falls back to the `ANTHROPIC_API_KEY` environment
  variable. The APIs' keys come from the config file's `${VAR}`s.

### Configuration reference

The APIs, prompt text, routing and plug-ins come from the config file (see the
[README](../../mars/README.md#config-file)). `AgentConfig` holds the rest; pass it as `base` to
`load_config`, which fills in what the file sets:

```python
from mars import AgentConfig
from mars.config_file import load_config

config = load_config("config/weather.yaml", base=AgentConfig(
    anthropic_api_key="sk-ant-...",
    max_tokens=4096,
    temperature=0.1,
    max_context_messages=20,              # history kept per session
    session_ttl_seconds=3600,             # forget a session idle this long (0 = never)
    max_sessions=1000,                    # sessions kept; least recently active dropped first (0 = no limit)
    max_call_log_entries=10_000,          # recent API calls kept for the log
))
```

`agent.model`, `agent.max_tool_rounds` and `agent.instructions` in the file override `model`,
`max_tool_calls_per_turn` and `system_prompt`. Rate limits and timeouts are per API in the file.

---

## C. Add your own APIs

Any HTTP API with an OpenAPI 3 description can be added. Copy `config/weather.yaml`, which is short and
uses every common field, and change the APIs:

1. **`id`**: lowercase, short. Tool names become `<id>_<operationId>` (cut to 64 characters).
2. **`openapi`**: the API's description, as a URL or a file. If the API doesn't publish one, write a small
   one with just the operations you want, as `specs/open-meteo-*.json` do. Good parameter descriptions
   matter: they're all the model knows about each argument.
3. **`auth`**: the header the key goes in, with an optional `prefix` (`"Bearer "`), and the key as
   `${VAR}`. Fixed extra headers go in `headers`.
4. **`operations`**: keep only what the model should use. It can call every operation left in, including
   ones that write. Through `/api/tools/{tool}/call` only GET operations can be called.
5. **`description`**: what the API can answer, specifically. The routing model call reads it, and so does
   `use_more_apis`.
6. **`match`** (optional): patterns for the questions that clearly need this API, so they skip the routing
   call. Add `routing.together` for questions that need two APIs at once.
7. **`instructions`** (optional): what the model should know while this API is in play, such as call
   order, units, or what codes mean. `config/weather/instructions.md` is an example.
8. **`companions`** (optional): an API that only makes sense with another one, like place search for the
   weather APIs, comes along with it instead of being routed to.

Check it with `GET /api/status` (and `?deep=true`), then call a tool directly before chatting:

```bash
curl -s -X POST localhost:8099/api/tools/places_searchPlaces/call \
  -H 'Content-Type: application/json' -d '{"arguments": {"name": "Galway", "count": 1}}'
```

Things to plan for:

| Limit | Notes |
|---|---|
| Only top-level JSON request-body fields become tool parameters. | `spec_loader.py` |
| Auth is one header with a fixed key per API. OAuth flows need your own client (`add_api`). | `api_client.py` |
| Domain-specific behaviour (identifier checks, result rewriting, references in replies) needs a plug-in. | `mars/plugins/`; `cardano` is the example |
