# Spec 002: workspace APIs, the caller's model key, and a container

MARS's side of BridgeBot spec 065 (`ican-group/discord-pro`, `specs/065-mars-workspace-apis/spec.md`), which puts MARS in
BridgeBot's deployment and lets each BridgeBot workspace add its own APIs.

## Problem
- **APIs are fixed per server:** MARS's APIs come from one config file, the same for every caller and workspace. Spec 001
  left adding APIs at runtime out of scope.
- **Its own Anthropic key:** without a key in the request, MARS uses its own `ANTHROPIC_API_KEY`. Inside BridgeBot, the
  caller should always pay, with its own key.
- **No container:** there's no `Dockerfile`, so BridgeBot's `docker-compose.yml` can't build MARS.

## Change

### 1. Workspace APIs
**Ready-made APIs and workspace sets.**
- **Ready-made APIs** are the config file's APIs, as now. MARS offers them; a workspace uses one only if it's in its set.
- **A workspace set** is sent by a caller for one workspace and kept in memory: the ready-made API ids the workspace uses
  (optionally with its own key for one), plus the workspace's own APIs.
- **What a request may use:** for a request with `X-Workspace-Id: W` and `workspace_apis_version`, the candidates are W's
  set only, within what the caller may use. That holds for routing, `use_more_apis` and tools. A ready-made API not in W's
  set is never offered or called.
- **Without a set:** requests that send no `workspace_apis_version` (other callers, MARS on its own) use the ready-made
  APIs the caller may use, as now.
- **Other workspaces:** their APIs and keys never appear.

**Endpoints.** They need a caller whose callers-file entry has `"manage_workspace_apis": true` and that lists the workspace
(or `"*"`).

| Endpoint | Behaviour |
|---|---|
| `PUT /api/workspaces/{workspace}/apis` | `{version, ready_made: [{id, key?}], apis: [...]}` replaces the workspace's whole set. `ready_made` ids must be loaded config APIs; a `key` replaces the server's key for that API, for this workspace only (in the API's configured auth header). An API with an access policy (the Knowledge Base, `workspace_knowledge`) keeps it with the workspace's key: every request is still pinned to the caller's workspace and knowledge classes, and the workspace's key is sent whatever the caller's tier. BridgeBot gives each workspace its own Knowledge Base key this way. Each own API: `id`, `name`, `description`, `base_url`, `openapi: {url}` or `{document}` (JSON or YAML text), `auth: {header, prefix, key}`, `operations: [operationId, ...]`. Each is loaded straight away; the answer is `{version, loaded: {id: tools}, unavailable: {id: reason}}`. A bad set (invalid id, an unknown ready-made id, an own API using a ready-made API's id, over the limits) is `422` naming the API and field, and nothing changes. |
| `GET /api/workspaces/{workspace}/apis` | `{version, ready_made: [id, ...], apis: {id: {name, tools, healthy, reason}}}`. Never a key. |
| `DELETE /api/workspaces/{workspace}/apis` | Forgets the set. |
| `POST /api/openapi/preview` | `{base_url, openapi}` returns the operations: id, method, path, summary, and whether it is usable (GET only). Uses the same fetch rules as section 2. Stores nothing. |

**A ready-made API without a server key** (amendment, 2 Jan 2027).
- **Loading:** when the only settings a ready-made API is missing are in its key (`auth.key`, for example Gridscan's
  `GRIDSCAN_API_KEY`), MARS loads it anyway: it fetches its description and builds its tools, but has no key to call it
  with. Any other missing setting still leaves it unavailable, as do APIs with `key_by_tier` or an access policy (the
  Knowledge Base).
- **Who may use it:** only a workspace whose set sends its own key for it. For that workspace it is offered, routed to
  and called with that key, in chats and in direct calls (`/api/tools/{tool}/call` with `X-Workspace-Id`).
- **Everyone else:** other workspaces, requests without a set, and direct calls without a workspace key never have it
  offered or called; a direct call is `403`, and a tool call in a chat gets an error result. It is never called without
  a key.
- **Direct calls and workspace keys:** a direct call for a workspace whose set holds its own key for a ready-made API now
  uses that key, for every such API, as chats already do.
- **Each workspace's key is checked** when its set arrives: one call to the API's health `auth_check` with that key
  (Gridscan: the latest block). A key that is refused (`401`/`403`), or can't be checked (another error or no answer
  within 15 seconds), isn't used: the API is unavailable to that workspace, in chats and direct calls, with no fallback
  to the server's key, until a later set brings a key that passes. The PUT answer gives the reason ("this workspace's
  key was refused (HTTP 401)"). Workspaces are independent: one workspace's key never affects another's. APIs with an
  access policy (the Knowledge Base, whose keys the caller issues) aren't checked, nor APIs without an `auth_check`.
- **Status:** `/api/status` lists it under `apis` with its tools and `"needs_workspace_key": true`, not under
  `unavailable`. Deep status doesn't run its `auth_check` (there's no server key to check).
- **PUT answer:** in a set with the workspace's key it is under `loaded`; without one, under `unavailable` with the reason
  "needs this workspace's own key (GRIDSCAN_API_KEY is not set on this server)".

**Versions.**
- `POST /api/chat` takes an optional `workspace_apis_version`.
- If the workspace's stored version is different, or there's none, MARS answers `409
  {"detail": "workspace_apis_outdated", "have": <version or null>}` without calling the model. The caller pushes and retries.
- Without the field, the ready-made APIs are used, as now.

**Behaviour of a workspace's own APIs.**
- **Routing:** no plug-ins, transforms, `match` patterns or companions. Routing uses their description (the model call).
- **Direct calls:** `/api/tools/{tool}/call` refuses their tools.
- **Health:** status and deep status list them under the workspace, only for that workspace's requests.
- **Limits:** at most 10 APIs per workspace and 100 operations per API.

### 2. Safety for a workspace's own APIs
These rules apply to a workspace's own APIs only. Ready-made APIs are the operator's and keep their config.
- **Fetching:** `https://` only, and redirects aren't followed. This covers both API calls and fetching the OpenAPI document.
- **Private addresses:** before connecting, the host is resolved. A loopback, private (RFC 1918, fc00::/7), link-local
  (including 169.254.169.254), multicast, unspecified or reserved address is refused. The connection goes to the address
  that was checked, so DNS rebinding doesn't get through. `MARS_ALLOWED_PRIVATE_HOSTS` (comma-separated host names) lifts
  this for internal APIs the operator approves.
- **GET only:** operations other than GET are refused at load time, even if they're listed.
- **Limits:**
  - responses up to 2 MB (larger is cut, with a note to the model);
  - a 20 s timeout;
  - 30 calls a minute per API;
  - OpenAPI documents up to 2 MB.
- **Keys:** sent only in the configured header. They are never logged, returned, or put in the call log or error texts.

### 3. The caller's model key only
- **`MARS_REQUIRE_CALLER_KEY=true`:** MARS never uses its own `ANTHROPIC_API_KEY` (or Emergent key). A chat, routing call or
  hash probe needs the request's `api_key`. Without one it answers `400 {"detail": "This server needs the caller's Anthropic
  key (api_key)"}`.
- **`key_source`:** always `request` with this setting.
- **Startup:** without this setting, a missing `ANTHROPIC_API_KEY` is logged as now. With it, there's nothing to log.

### 4. Container
- **`mars/Dockerfile`:** `python:3.12-slim`, installs `requirements.txt` and the package, copies `config/` and `specs/`, and
  runs `uvicorn mars.server:app --host 0.0.0.0 --port 8099` as a non-root user.
- **Health check:** `GET /api/health`.
- **`.dockerignore`:** leaves out `.env`, `.venv` and tests.

## Out of scope
- **Saving to disk:** workspace APIs are memory only. The caller is the store and re-sends them on `409`.
- **Other operations and auth:** non-GET operations, OAuth, and signed requests.
- **Patterns and plug-ins** for workspace APIs.

## Tests
- **Endpoints:**
  - PUT, GET and DELETE need `manage_workspace_apis` and the workspace.
  - A key is never in a response or the log.
  - A bad set changes nothing.
- **Isolation:** workspace A's APIs are never candidates, tools or `use_more_apis` choices for B, or for requests without a
  workspace. A ready-made API not in A's set is never offered or called for A, even by a direct tool request in the chat.
  A's own Gridscan key is used only for A.
- **Without a server key** (amendment): Gridscan with `GRIDSCAN_API_KEY` unset loads with no key; a workspace with its own
  key gets it in chats and direct calls, with that key; a workspace without one, a request without a set, and a direct
  call without a workspace key never get it, and nothing is sent without a key. Status shows `needs_workspace_key`, and
  the PUT answer says which workspaces lack the key. A missing base URL setting still leaves an API unavailable.
- **Key check** (amendment): a key that passes is used; a refused key, or one that can't be checked, leaves the API
  unavailable to that workspace with the reason, with no call using the server's key; another workspace with a good key
  is unaffected; a later set with a good key makes it available.
- **Versions:** a chat with an unknown version gets `409` and no model call. After PUT it works.
- **Safety:**
  - `http://` is refused.
  - Loopback, 10.x, 192.168.x, 169.254.169.254 and `::1` are refused, and so is a name that resolves to them (stub
    resolver).
  - A redirect isn't followed.
  - Non-GET operations aren't loaded.
  - A large response is cut.
  - The allowlist works.
- **Preview:** lists operations with `usable` and stores nothing.
- **Caller key:** with `MARS_REQUIRE_CALLER_KEY`, a chat without `api_key` is `400`, and with one it is used.
- **Container:** the image builds, and `/api/health` answers in it.

## Order of work
One PR: sections 1 to 4, with the suite passing. BridgeBot's steps follow (spec 065).
