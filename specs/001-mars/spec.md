# Spec 001: MARS (Multi API Router Service)

## Problem
The agent in `gridscan-agent-export/` answers questions by calling APIs that have an OpenAPI description. It is built
around three fixed APIs: Gridscan (Cardano chain data), the Cardano knowledge base (now bridgebot-kb-api) and the
Midnight redemption schedule. We want one agent that can be given any set of APIs.

The core is already general:
- `spec_loader.py` turns any OpenAPI description into tools.
- `APIRegistration` describes one API.
- `APIRegistry` holds several.
- `api_client.py` calls them, with auth, a rate limit, a circuit breaker and a call log.

Everything around that core assumes those three APIs:
- **Setup** comes only from fixed environment variables (`registry._build_legacy_registrations`). There is no way to add an
  API without code.
- **Multi-API mode ("V2")** only turns on when both `gridscan` and `cardano_kb` load (`CORE_APIS`). With one of them, the
  agent falls back to a separate single-API path ("V1"). That path offers only Gridscan's tools: Midnight loads but is
  never offered. `/api/status` then lists no APIs and 0 tools.
- **Routing** chooses between exactly those two APIs: Cardano regular expressions, then a model call that answers
  `GRIDSCAN_ONLY`, `KB_ONLY` or `BOTH`. `routing_mode` has the same three fixed values.
- **Special cases are written into the code by API id:**
  - Midnight rides along with Gridscan.
  - Hand-picked tool shortlists for the two main APIs.
  - Unix-time and token-amount conversions, and a 404-means-unused-address rule, for Gridscan only.
  - Evidence and memory handling for the knowledge base.
  - A hand-written health-check URL for each of the three.
  - The "expand to the other API" step, which recognises phrasing in the reply.
- **Prompts** are about Cardano and Gridscan (`config.py`).
- **Cardano identifier checking** (`identifiers.py`, parts of `context.py`) runs on every message.
- **Access control** (`access.py`) knows a fixed list of three APIs (`KNOWN_APIS`) and the knowledge base's rules.
- **Names**: `gridscan_agent`, `GridscanAgent`, `GridscanAPIClient`, "Gridscan API Agent".

## Goal
MARS accepts any number of APIs from a config file, works out which of them each question needs, and answers from their
responses. Today's Cardano behaviour stays available as one configuration plus an optional Cardano plug-in. It must not
be lost: with the Cardano config, answers are at least as good as now.

## Change

### 1. Name
- **Product:** MARS, Multi API Router Service.
- **Package:** `mars`. **Classes:** `MarsAgent` (was `GridscanAgent`) and `ApiClient` (was `GridscanAPIClient`).
- **CLI:** `mars-cli`. **Server:** `mars.server`, which reports the service as "MARS (Multi API Router Service)".
- **Repo:** the project folder `gridscan-agent-export/` becomes `mars/`. The GitHub repo becomes `ntfreem/mars` when step 1
  lands.
- **No old names kept:** no compatibility alias for `gridscan_agent`. The only consumer, BridgeBot, uses HTTP, not imports.

### 2. APIs come from a config file
`MARS_CONFIG` names a YAML file. Secrets are never written in it: `${VAR}` is replaced from the environment, and a missing
variable leaves that API unconfigured, with a clear message. Example (the shipped `config/cardano.yaml`):

```yaml
agent:
  name: Cardano assistant
  model: claude-sonnet-5-5         # the default when omitted
  instructions: |                  # replaces the fixed SYSTEM_PROMPT; a short generic default if omitted
    You answer questions about the Cardano blockchain from live API data...
  max_tool_rounds: 10
  plugins: [cardano]               # optional; see section 5

apis:
  - id: gridscan
    name: Gridscan API
    description: Cardano blockchain data: transactions, blocks, addresses, stake accounts, pools, governance...
    base_url: https://ada.api.gridscan.io
    openapi: https://ada.api.gridscan.io/api/openapi.json   # URL or local file
    auth: {header: x-project-id, key: "${GRIDSCAN_API_KEY}"}
    operations: {exclude: [public_signup_api_signup_post]}
    priority_operations: [...]     # shortlist offered when several APIs are in play
    companions: [midnight]         # offered whenever this API is
    transforms: [unix_times_utc, cardano_token_amounts]
    instructions: ...              # extra prompt text when this API is in play
    rate_limit_per_minute: 50
    health: {url: https://ada.api.gridscan.io/api/openapi.json}

  - id: midnight
    ...
    headers: {...}                 # fixed extra headers (today's MIDNIGHT_THAW_HEADERS)
    operations: {allow: [getThawSchedule]}

  - id: bridgebot_kb               # was cardano_kb; skipped while BRIDGEBOT_KB_URL or its key is unset
    base_url: "${BRIDGEBOT_KB_URL}"
    openapi: ./openapi/bridgebot-kb-api.json
    auth: {header: X-API-Key, key: "${BRIDGEBOT_KB_API_KEY}"}
    access: workspace_knowledge    # section 6
    transforms: [evidence]
    health: {path: /v1/health}
```

- **Validation:** the config is checked at startup: unique ids, known transforms, plug-ins and access policies, and
  companions that exist. Errors name the field.
- **Every per-API special case becomes a field:** prompt text, tool shortlist, companions, transforms, health check,
  headers, auth, rate limit, timeout, and the operation allow-list, block-list or tags. No code checks an API's id any
  more.
- **No config file:** MARS builds today's three-API setup from today's environment variables, logs that this fallback is
  deprecated, and points to `config/cardano.yaml`. The fallback is removed one release later.
- **Code use:** `AgentConfig(apis=[...])` still works for embedding.

### 3. One path for any number of APIs
- **No V1/V2 split:** the registry is always used. One API is simply the case where routing has nothing to choose.
- **`/api/status` and `/tools`** list every loaded API and its tools, which fixes today's `"apis": {}`.
- **A failed API** (its description won't load) is reported in status. MARS still runs with the rest.

### 4. Routing across any number of APIs
For each question:
1. **Forced:** if the request or config names the APIs to use (`routing: {mode: fixed, apis: [...]}`), use those.
2. **Only one available:** use it.
3. **Pattern match:** each API may list `match` patterns, such as `addr1…`, `stake1…` or a 64-hex hash for
   `gridscan`. If exactly the APIs with matches are clear-cut, use them without a model call. This replaces the
   hard-coded Cardano expressions, which move into `cardano.yaml`.
4. **Follow-up:** a short follow-up ("and that one?") reuses the APIs used last in the session.
5. **Model choice:** one small model call is given the question and each API's `id`, `name` and `description`, and
   returns a JSON list of API ids. Unknown ids are dropped. An empty or failed answer means every API.
6. **Companions** are then added, and the caller's allowed APIs are applied (section 6).

When several APIs are selected, Claude first gets each API's `priority_operations` shortlist, plus two tools:
- `load_more_tools(api_id)`: today's mechanism, opens that API's full tool set.
- `use_more_apis(api_ids)` (new): lists the APIs not selected, with their descriptions, so Claude can add one mid-answer.
  This replaces `_needs_other_api`, which guesses from the reply's wording. It is limited to once per question.

### 5. Plug-ins
A plug-in is domain logic that MARS calls at fixed points. It is switched on in `agent.plugins`. The interface:
- `inspect_message(text, session) -> note`: adds checked facts to the prompt.
- `remember(api_id, tool, args, payload, session)`: stores values seen, to resolve later references.
- `expand_references(text, session) -> text`: restores shortened values in the reply.
- `on_not_found(api_id, tool, args) -> payload | None`: turns a 404 into an answer.
- Named transforms that APIs can list.

**`cardano` plug-in:** `identifiers.py` plus the Cardano parts of `context.py` move here unchanged. That covers bech32
checks, the transaction/block hash probe through `gridscan`, identifier memory and shortened-hash expansion, the
"never-used address" rule, and the `unix_times_utc` and `cardano_token_amounts` transforms. Without the plug-in, nothing
Cardano-specific runs.

**Built in, for any API:**
- the `evidence` transform: records knowledge entries with their source;
- session history, as today.

### 6. Access control per caller
- **Callers file:** `AGENT_CALLERS_FILE` keeps its format.
  - `apis` lists configured API ids, checked against the config instead of `KNOWN_APIS`.
  - The `X-Workspace-Id` header still names the workspace.
- **Generic rules:** a caller can only use its listed APIs, for routing, tools and direct calls. That applies to every API.
- **`workspace_knowledge` policy:** today's knowledge base rules (`limit_kb_request`, response filtering, tier keys) become
  this named policy. Any API that sets `access: workspace_knowledge` gets them.
  - The tier keys become per-API settings: `auth.key_by_tier: {public: ..., full: ...}`.
  - The rules themselves don't change.

### 7. HTTP API stays compatible
- **Unchanged:** the paths, request bodies and response fields BridgeBot uses: `/api/chat`, `/api/status`, `/api/health`,
  `/api/caller`, `/api/identify`, `/api/evidence`, `/api/tools/{tool}/call`, the `X-API-Key` and `X-Workspace-Id`
  headers, and the per-request `api_key`.
- **`/api/identify`:** returns an empty list when no plug-in provides identifiers.
- **Tool names:** stay `<api_id>_<operation>`. Renaming `cardano_kb` to `bridgebot_kb` changes those tool names, which is
  noted for BridgeBot. BridgeBot isn't connected to this agent yet.

## Out of scope
- Persistent sessions: they stay in memory.
- Adding APIs at runtime through an endpoint.
- The BitBot Pro code in `backend/` and `frontend/`.
- Connecting MARS to BridgeBot. That comes after this work.

## Tests
- **Existing suite** (277 tests): ported to the new names and run with `config/cardano.yaml`. Every Gridscan, knowledge
  base and Midnight behaviour test keeps passing.
- **New tests**, using three fake APIs (small OpenAPI files and a fake HTTP server):
  - **Config:** loading, `${VAR}` substitution, a missing variable, validation errors that name the field, and the
    environment-variable fallback.
  - **Single API:** works with no routing call; status lists it.
  - **Routing:**
    - forced, pattern and follow-up routing;
    - model choice with a stub model, including unknown ids dropped and an empty answer meaning all;
    - companions;
    - `use_more_apis` and `load_more_tools`.
  - **Failures:** one API's description fails, and the others still work and appear in status.
  - **Plug-ins:** with `cardano` off, no identifier note, no transforms and no 404 rewrite.
  - **Access:** a caller limited to one API can't reach another through routing, `use_more_apis` or a direct call.
    `workspace_knowledge` rules apply to whichever API sets them.
  - **HTTP:** response fields unchanged for the endpoints listed in section 7.
- **Live check:** before and after, with real Gridscan and Anthropic keys, a fixed set of Cardano questions:
  - latest block, an address, a stake account, a pool, a transaction, a Midnight schedule, a broken address and a
    follow-up.
  - Compare the answers and the endpoints called.

## Order of work
Each step is its own PR, with the suite passing:
1. **Rename** (`mars`, `MarsAgent`, `ApiClient`, CLI, server name). No behaviour change.
2. **Config file and one path:** remove V1/V2, fix status, keep the environment-variable fallback. Behaviour with the
   Cardano config unchanged.
3. **Per-API fields and plug-ins:** the `cardano` plug-in and `workspace_knowledge` policy, so no code checks an API's id.
4. **Routing across any number of APIs**, with `use_more_apis`.
5. **Docs:** README, build guide, API integration guide, and a second example config with a non-Cardano API to show it's
   general.

## Decisions
1. **GitHub repo:** renamed to `ntfreem/mars` when step 1 lands. GitHub redirects the old URL.
2. **BitBot Pro code** (`backend/`, `frontend/`, its docs): left in this repo, untouched.
3. **Default model:** `claude-sonnet-5-5`. Each config can override it in `agent.model`.
