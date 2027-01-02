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

**Each workspace on its own** (amendment, 2 Jan 2027). No API, key or integration is shared between workspaces.
- **A request for a workspace** (`X-Workspace-Id`, from a caller that sends that workspace's sets) keeps to its set,
  in chats, direct calls (`/api/tools/{tool}/call`), `/api/identify` (hash lookups) and `/api/evidence` (and
  `/entries`):
  - its own APIs, with the keys it gave them;
  - a ready-made API only if it is in its set;
  - a ready-made API that takes a key (an auth header or key tiers: Gridscan, the Knowledge Base) only with the
    workspace's own key, never the server's key;
  - a free ready-made API (no key, such as Midnight) only if it is in its set.

  Anything else is never offered, routed to or called for that workspace: a direct call is `403` naming the reason,
  evidence is `503`, and a tool call in a chat gets an error result.
- **No set held:** when such a caller's set for the workspace isn't held (MARS restarted), a direct call, identify or
  evidence request is `409 {"detail": "workspace_apis_outdated"}`, as chats already are. The caller sends the set and
  retries, so nothing runs for a workspace with the server's APIs and keys meanwhile.
- **Each workspace's key is checked** when its set arrives: one call to the API's health `auth_check` with that key
  (Gridscan: the latest block). A key that is refused (`401`/`403`), or can't be checked (another error or no answer
  within 15 seconds), isn't used, so the API is unavailable to that workspace until a later set brings a key that
  passes. APIs with an access policy (the Knowledge Base, whose keys the caller issues) aren't checked, nor APIs
  without an `auth_check`.
- **PUT answer:** each ready-made API of the set is under `loaded`, or under `unavailable` with the reason: "needs this
  workspace's own key", "this workspace's key was refused (HTTP 401)" or "this workspace's key couldn't be checked
  (…)".
- **Deep status for a workspace** (`/api/status?deep=true` with `X-Workspace-Id`): each API's `auth` is checked for that
  workspace, with its own key, never the server's. `auth` is `{ok, status_code, duration_ms, detail}`, or `ok: null`
  with the reason nothing was checked: `{"in_set": false}` (not one of its APIs), `{"needed": false}` (no key needed),
  or no `auth_check` configured. A key it lacks, or one that was refused, is `ok: false` with the reason. With no set
  held, a managing caller gets `409`, as for direct calls. Without a workspace, the server's keys are checked as before.
- **Requests without a workspace** (MARS on its own, or callers that don't send sets) use the configured APIs with the
  server's keys, as before.
- **No server key:** a ready-made API missing only its key (`auth.key`, such as `GRIDSCAN_API_KEY`) still loads, for
  workspaces that send their own; requests without a workspace never get it. Any other missing setting still leaves
  an API unavailable, as do APIs with `key_by_tier` or an access policy. `/api/status` lists it under `apis` with
  `"needs_workspace_key": true`, and deep status doesn't run its `auth_check`.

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
- **Each workspace on its own** (amendment):
  - Gridscan is used only with the workspace's own key that passed the check, even when the server has a key. A
    refused key, or one that can't be checked, leaves it unavailable with the reason. Another workspace with a good key
    is unaffected, and a later set with a good key makes it available.
  - A free API (Midnight) is used only by workspaces that added it.
  - Evidence uses the workspace's own Knowledge Base key, and is `503` for a workspace without the Knowledge Base.
  - With no set held, a direct call, identify or evidence request is `409`.
  - Gridscan with `GRIDSCAN_API_KEY` unset loads with no key. Status shows `needs_workspace_key`, and requests without
    a workspace never get it. A missing base URL setting still leaves an API unavailable.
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
