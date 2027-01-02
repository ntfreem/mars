"""Workspace API sets (spec 002): each workspace's own choice of APIs, sent by a caller and kept in memory.

A set has two parts:
  - ready-made APIs: ids of APIs in the config file the workspace uses, optionally with a key of its own
    for one (sent in that API's configured auth header, for this workspace only);
  - its own APIs: OpenAPI-described APIs the workspace added, each with a base URL and key.

A request for workspace W that names W's set version uses W's set only (agent.py, server.py). Nothing
here is written to disk: the caller is the store and re-sends a set when MARS answers 409.

A workspace's own APIs point MARS at hosts chosen by a workspace user, so every request to them (and to
fetch their OpenAPI description) goes through SafeHttp: https only, no redirects, no private addresses
(the connection goes to the address that was checked), GET only, size and time limits.
"""
from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import json
import logging
import os
import re
import socket
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx
import yaml

from mars.api_client import ApiClient
from mars.config import APIRegistration
from mars.spec_loader import build_tool_definitions, resolve_refs

logger = logging.getLogger("mars.workspace_apis")

MAX_APIS = 10                     # own APIs per workspace
MAX_OPERATIONS = 100              # operations per own API
MAX_BYTES = 2 * 1024 * 1024       # an OpenAPI description, or one response
TIMEOUT = 20                      # seconds per request
CALLS_PER_MINUTE = 30             # per own API
CHECK_TIMEOUT = 5                 # the reachability check when a set is loaded
MAX_VERSION = 128

API_ID = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
HEADER = re.compile(r"^[A-Za-z0-9-]{1,64}$")
TOOL_NAME_BAD = re.compile(r"[^a-zA-Z0-9_-]")

# The set in use for this request (set by the server when the request names the current version).
current: contextvars.ContextVar[Optional["WorkspaceSet"]] = contextvars.ContextVar("workspace_set", default=None)


class SetError(ValueError):
    """A set that can't be accepted. Nothing changes; the server answers 422 with these details."""

    def __init__(self, api: str, field_name: str, message: str):
        super().__init__(f"{api}: {field_name}: {message}" if api else f"{field_name}: {message}")
        self.api, self.field, self.message = api, field_name, message

    def detail(self) -> dict:
        return {"api": self.api or None, "field": self.field, "message": self.message}


class UnsafeURL(ValueError):
    """A URL a workspace API may not use."""


# --- Safe fetching ------------------------------------------------------------------------------

def allowed_private_hosts() -> frozenset:
    """Host names the operator lets workspace APIs reach on private addresses (MARS_ALLOWED_PRIVATE_HOSTS)."""
    raw = os.environ.get("MARS_ALLOWED_PRIVATE_HOSTS", "")
    return frozenset(h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip())


def blocked_address(ip: str) -> bool:
    """Loopback, private, link-local (169.254.169.254 included), multicast, unspecified, reserved, or
    anything else that isn't a public address."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return (not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_multicast or addr.is_unspecified or addr.is_reserved)


async def resolve(host: str, port: int) -> list[str]:
    """Every address a host name resolves to (replaced in tests)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in infos))


def check_url_shape(url: str) -> httpx.URL:
    """An https URL with a host and no user info, or UnsafeURL. No DNS lookup."""
    try:
        u = httpx.URL(url)
    except Exception:
        raise UnsafeURL("not a valid URL")
    if u.scheme != "https":
        raise UnsafeURL("only https:// URLs are allowed")
    if not u.host:
        raise UnsafeURL("the URL has no host")
    if u.userinfo:
        raise UnsafeURL("user names and passwords in URLs are not allowed")
    return u


async def checked_address(u: httpx.URL) -> str:
    """The address to connect to for this URL: every address the host resolves to must be public, unless
    the host is on the operator's allowlist."""
    host = u.host.lower().rstrip(".")
    try:
        addresses = await resolve(host, u.port or 443)
    except Exception:
        raise UnsafeURL(f"{host} could not be resolved")
    if not addresses:
        raise UnsafeURL(f"{host} could not be resolved")
    if host not in allowed_private_hosts():
        bad = [a for a in addresses if blocked_address(a)]
        if bad:
            raise UnsafeURL(f"{host} resolves to a private or reserved address, which workspace APIs may not use")
    return addresses[0]


@dataclass
class Fetched:
    status_code: int
    headers: httpx.Headers
    body: bytes
    truncated: bool
    url: httpx.URL


_DROP_HEADERS = ("content-encoding", "content-length", "transfer-encoding")


class SafeHttp:
    """GET requests to workspace-supplied URLs. One connection pool per host name, so a connection made
    for one host (and its certificate check) is never reused for another."""

    def __init__(self, timeout: float = TIMEOUT, max_bytes: int = MAX_BYTES, transport=None):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._transport = transport          # tests
        self._clients: dict[str, httpx.AsyncClient] = {}

    def _client(self, host: str) -> httpx.AsyncClient:
        if host not in self._clients:
            self._clients[host] = httpx.AsyncClient(timeout=self.timeout, follow_redirects=False,
                                                    transport=self._transport)
        return self._clients[host]

    async def get(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None,
                  timeout: Optional[float] = None) -> Fetched:
        target = check_url_shape(url)
        if params:
            target = target.copy_merge_params(params)
        ip = await checked_address(target)
        host = target.host
        host_header = host if not target.port else f"{host}:{target.port}"
        client = self._client(host.lower())
        request = client.build_request(
            "GET", target.copy_with(host=ip), headers={**(headers or {}), "Host": host_header},
            extensions={"sni_hostname": host}, timeout=timeout or self.timeout)
        resp = await client.send(request, stream=True)
        body, truncated = bytearray(), False
        try:
            async for chunk in resp.aiter_bytes():
                room = self.max_bytes - len(body)
                if len(chunk) > room:
                    body.extend(chunk[:room])
                    truncated = True
                    break
                body.extend(chunk)
        finally:
            await resp.aclose()
        kept = httpx.Headers([(k, v) for k, v in resp.headers.multi_items() if k.lower() not in _DROP_HEADERS])
        return Fetched(resp.status_code, kept, bytes(body), truncated, target)

    async def close(self):
        for c in self._clients.values():
            await c.aclose()
        self._clients.clear()


class WorkspaceApiClient(ApiClient):
    """An ApiClient for a workspace's own API: GET only, through SafeHttp."""

    def __init__(self, *args, http: Optional[SafeHttp] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.http = http or SafeHttp()

    async def _send(self, method: str, url: str, params: dict, headers: dict, body: dict) -> httpx.Response:
        if method != "GET":
            raise UnsafeURL("only GET operations are allowed for workspace APIs")
        f = await self.http.get(url, params=params, headers=headers)
        content = f.body
        if f.truncated:
            content = content + b"\n... (response cut at 2 MB)"
        if 300 <= f.status_code < 400:
            content = json.dumps({"error": f"the API answered with a redirect ({f.status_code}), "
                                           "which workspace APIs don't follow"}).encode()
        return httpx.Response(f.status_code, headers=f.headers, content=content,
                              request=httpx.Request("GET", f.url))

    async def close(self):
        await super().close()
        await self.http.close()


# --- OpenAPI descriptions -----------------------------------------------------------------------

def parse_document(text: str) -> dict:
    """An OpenAPI description from JSON or YAML text."""
    if len(text.encode()) > MAX_BYTES:
        raise ValueError("the OpenAPI description is larger than 2 MB")
    try:
        doc = json.loads(text)
    except ValueError:
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError:
            raise ValueError("the OpenAPI description is neither JSON nor YAML")
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        raise ValueError("this is not an OpenAPI description (no paths)")
    return doc


async def load_document(openapi: dict, http: SafeHttp) -> dict:
    """The description from {"url": ...} (fetched safely) or {"document": "<JSON or YAML>"}."""
    if openapi.get("document"):
        return parse_document(str(openapi["document"]))
    url = str(openapi.get("url") or "")
    try:
        f = await http.get(url, headers={"Accept": "application/json, application/yaml, */*"})
    except UnsafeURL:
        raise
    except httpx.TimeoutException:
        raise ValueError("fetching the OpenAPI description timed out")
    except Exception as e:
        raise ValueError(f"fetching the OpenAPI description failed: {type(e).__name__}")
    if 300 <= f.status_code < 400:
        raise ValueError(f"the OpenAPI description URL redirects ({f.status_code}); give its final URL")
    if f.status_code != 200:
        raise ValueError(f"fetching the OpenAPI description returned {f.status_code}")
    if f.truncated:
        raise ValueError("the OpenAPI description is larger than 2 MB")
    return parse_document(f.body.decode("utf-8", errors="replace"))


def operation_key(op_id: str, method: str, path: str) -> str:
    """How an operation is named when choosing it: its operationId, else "METHOD /path"."""
    return op_id or f"{method.upper()} {path}"


def list_operations(doc: dict) -> list[dict]:
    """Every operation in a description, with whether a workspace API may use it (GET only)."""
    out = []
    for path, item in (doc.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method not in ("get", "post", "put", "patch", "delete") or not isinstance(op, dict):
                continue
            usable = method == "get"
            out.append({"operation_id": operation_key(op.get("operationId", ""), method, path),
                        "method": method.upper(), "path": path,
                        "summary": str(op.get("summary") or op.get("description") or "")[:300],
                        "usable": usable, **({} if usable else {"reason": "not supported: changes data"})})
    return out


def build_tools(api_id: str, doc: dict, chosen: Optional[list]) -> list[dict]:
    """Tool definitions for the chosen GET operations (all GET operations when none are chosen)."""
    tools = build_tool_definitions(resolve_refs(doc), namespace=api_id, api_id=api_id)
    tools = [t for t in tools if t["_method"] == "GET"]
    if chosen:
        wanted = set(chosen)
        tools = [t for t in tools if operation_key(t["_operation_id"], t["_method"], t["_path"]) in wanted]
    seen: set[str] = set()
    for t in tools:
        name = TOOL_NAME_BAD.sub("_", t["name"])[:64]
        base, n = name, 2
        while name in seen:
            suffix = f"_{n}"
            name, n = base[:64 - len(suffix)] + suffix, n + 1
        seen.add(name)
        t["name"] = name
    return tools


# --- Sets ---------------------------------------------------------------------------------------

@dataclass
class OwnAPI:
    """One of a workspace's own APIs, loaded (tools and client) or not (reason)."""
    registration: APIRegistration
    tools: list = field(default_factory=list)
    tool_map: dict = field(default_factory=dict)
    client: Optional[WorkspaceApiClient] = None
    reason: str = ""                  # why it didn't load
    reachable: Optional[bool] = None
    auth_ok: Optional[bool] = None

    @property
    def loaded(self) -> bool:
        return bool(self.tools) and self.client is not None

    def describe(self) -> dict:
        out = {"name": self.registration.name, "tools": len(self.tools), "healthy": self.loaded,
               "reason": self.reason or None, "reachable": self.reachable}
        if self.auth_ok is not None:
            out["auth_ok"] = self.auth_ok
        return out


@dataclass
class WorkspaceSet:
    workspace: str
    version: str
    ready_made: list                                    # config API ids this workspace uses
    own: dict = field(default_factory=dict)             # api_id -> OwnAPI
    key_clients: dict = field(default_factory=dict)     # ready-made api_id -> ApiClient with the workspace's key
    key_problems: dict = field(default_factory=dict)    # ready-made api_id -> why its workspace key can't be used

    def own_ids(self) -> list[str]:
        """Own APIs that loaded."""
        return [a for a, o in self.own.items() if o.loaded]

    def api_ids(self) -> list[str]:
        return list(self.ready_made) + self.own_ids()

    def registration(self, api_id: str) -> Optional[APIRegistration]:
        o = self.own.get(api_id)
        return o.registration if o else None

    def tools(self, api_id: str) -> list[dict]:
        o = self.own.get(api_id)
        return o.tools if o and o.loaded else []

    def tool(self, name: str) -> Optional[dict]:
        for o in self.own.values():
            if o.loaded and name in o.tool_map:
                return o.tool_map[name]
        return None

    def client_for(self, api_id: str):
        o = self.own.get(api_id)
        if o:
            return o.client
        return self.key_clients.get(api_id)

    async def close(self):
        for o in self.own.values():
            if o.client:
                await o.client.close()
        for c in self.key_clients.values():
            await c.close()


def _text(value: Any, api: str, name: str, required: bool = True, limit: int = 2000) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise SetError(api, name, "must be text")
    value = value.strip()
    if required and not value:
        raise SetError(api, name, "is required")
    if len(value) > limit:
        raise SetError(api, name, f"is longer than {limit} characters")
    return value


def validate_set(body: Any, registry) -> dict:
    """Check a whole set before anything is loaded. Returns it normalised, or raises SetError."""
    if not isinstance(body, dict):
        raise SetError("", "body", "expected an object")
    version = _text(body.get("version"), "", "version", limit=MAX_VERSION)
    configured = {r.api_id: r for r in registry._config.api_registrations}

    ready_made, keys = [], {}
    raw_ready = body.get("ready_made") or []
    if not isinstance(raw_ready, list):
        raise SetError("", "ready_made", "expected a list")
    for item in raw_ready:
        item = {"id": item} if isinstance(item, str) else item
        if not isinstance(item, dict):
            raise SetError("", "ready_made", "each entry is an id or {id, key}")
        api_id = str(item.get("id") or "")
        reg = configured.get(api_id)
        if reg is None:
            raise SetError(api_id, "ready_made", f"unknown API; this server offers {', '.join(sorted(configured))}")
        if api_id in ready_made:
            raise SetError(api_id, "ready_made", "listed twice")
        ready_made.append(api_id)
        key = item.get("key")
        if key:
            if not isinstance(key, str) or len(key) > 4096:
                raise SetError(api_id, "key", "must be text (at most 4096 characters)")
            if not reg.auth_header_name:
                raise SetError(api_id, "key", "this API doesn't take a workspace key")
            keys[api_id] = key

    raw_apis = body.get("apis") or []
    if not isinstance(raw_apis, list):
        raise SetError("", "apis", "expected a list")
    if len(raw_apis) > MAX_APIS:
        raise SetError("", "apis", f"at most {MAX_APIS} APIs per workspace")
    apis = []
    for raw in raw_apis:
        if not isinstance(raw, dict):
            raise SetError("", "apis", "each API is an object")
        api_id = str(raw.get("id") or "")
        if not API_ID.match(api_id):
            raise SetError(api_id, "id", "lowercase letters, digits and _, starting with a letter, at most 31")
        if api_id in configured or any(api_id.startswith(f"{c}_") for c in configured):
            raise SetError(api_id, "id", "this id belongs to one of the server's ready-made APIs")
        if any(a["id"] == api_id for a in apis):
            raise SetError(api_id, "id", "used twice")
        name = _text(raw.get("name"), api_id, "name", limit=100)
        description = _text(raw.get("description"), api_id, "description", limit=2000)
        base_url = _text(raw.get("base_url"), api_id, "base_url", limit=2000)
        try:
            check_url_shape(base_url)
        except UnsafeURL as e:
            raise SetError(api_id, "base_url", str(e))
        openapi = raw.get("openapi")
        if not isinstance(openapi, dict) or bool(openapi.get("url")) == bool(openapi.get("document")):
            raise SetError(api_id, "openapi", "give either {url} or {document}")
        if openapi.get("url"):
            try:
                check_url_shape(str(openapi["url"]))
            except UnsafeURL as e:
                raise SetError(api_id, "openapi.url", str(e))
        elif not isinstance(openapi["document"], str) or len(openapi["document"].encode()) > MAX_BYTES:
            raise SetError(api_id, "openapi.document", "must be JSON or YAML text of at most 2 MB")
        auth = raw.get("auth") or {}
        if not isinstance(auth, dict):
            raise SetError(api_id, "auth", "expected {header, prefix, key}")
        header = _text(auth.get("header"), api_id, "auth.header", required=False, limit=64)
        if header and not HEADER.match(header):
            raise SetError(api_id, "auth.header", "letters, digits and - only")
        if header.lower() in ("host", "content-length", "transfer-encoding", "connection"):
            raise SetError(api_id, "auth.header", "this header can't carry a key")
        prefix = auth.get("prefix") or ""
        key = auth.get("key") or ""
        if not isinstance(prefix, str) or len(prefix) > 32 or not isinstance(key, str) or len(key) > 4096:
            raise SetError(api_id, "auth", "prefix (at most 32) and key (at most 4096) must be text")
        if key and not header:
            raise SetError(api_id, "auth.header", "a key needs a header to send it in")
        operations = raw.get("operations")
        if operations is not None and (not isinstance(operations, list)
                                       or not all(isinstance(o, str) for o in operations)):
            raise SetError(api_id, "operations", "expected a list of operation ids")
        if operations and len(operations) > MAX_OPERATIONS:
            raise SetError(api_id, "operations", f"at most {MAX_OPERATIONS} operations per API")
        auth_check = raw.get("auth_check") or ""
        if not isinstance(auth_check, str):
            raise SetError(api_id, "auth_check", "expected an operation id")
        apis.append({"id": api_id, "name": name, "description": description, "base_url": base_url.rstrip("/"),
                     "openapi": openapi, "header": header, "prefix": prefix, "key": key,
                     "operations": operations or None, "auth_check": auth_check})
    return {"version": version, "ready_made": ready_made, "keys": keys, "apis": apis}


async def _load_own(spec: dict, max_log_entries: int, http_factory) -> OwnAPI:
    reg = APIRegistration(api_id=spec["id"], name=spec["name"], description=spec["description"],
                          base_url=spec["base_url"], auth_header_name=spec["header"],
                          auth_header_value_prefix=spec["prefix"], max_requests_per_minute=CALLS_PER_MINUTE,
                          request_timeout=TIMEOUT)
    own = OwnAPI(reg)
    http = http_factory()
    try:
        doc = await load_document(spec["openapi"], http)
        tools = build_tools(spec["id"], doc, spec["operations"])
    except (ValueError, UnsafeURL) as e:
        own.reason = str(e)
        await http.close()
        return own
    if not tools:
        own.reason = "none of the chosen operations is a GET operation in the description"
        await http.close()
        return own
    if len(tools) > MAX_OPERATIONS:
        own.reason = f"{len(tools)} GET operations; choose at most {MAX_OPERATIONS}"
        await http.close()
        return own
    own.tools, own.tool_map = tools, {t["name"]: t for t in tools}
    own.client = WorkspaceApiClient(base_url=spec["base_url"], api_key=spec["key"], timeout=TIMEOUT,
                                    max_per_minute=CALLS_PER_MINUTE, auth_header_name=spec["header"],
                                    auth_header_value_prefix=spec["prefix"], api_id=spec["id"],
                                    max_log_entries=max_log_entries, http=http)
    try:
        f = await http.get(spec["base_url"], timeout=CHECK_TIMEOUT)
        own.reachable = f.status_code < 500
    except Exception:
        own.reachable = False
    if spec["auth_check"]:
        tool = next((t for t in tools if operation_key(t["_operation_id"], "GET", t["_path"]) == spec["auth_check"]
                     or t["_operation_id"] == spec["auth_check"]), None)
        if tool is None:
            own.auth_ok = False
        else:
            r = await own.client.call_tool(tool, {})
            own.auth_ok = r.get("status_code") not in (401, 403) and bool(r.get("status_code"))
    return own


class WorkspaceStore:
    """Every workspace's set, in memory."""

    def __init__(self, http_factory=SafeHttp):
        self._sets: dict[str, WorkspaceSet] = {}
        self._http_factory = http_factory
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, workspace: str) -> Optional[WorkspaceSet]:
        return self._sets.get(workspace)

    async def put(self, workspace: str, body: Any, registry, max_log_entries: int = 10_000) -> WorkspaceSet:
        """Replace a workspace's set. A bad set raises SetError and changes nothing; an API that fails to
        load is kept with its reason."""
        clean = validate_set(body, registry)
        lock = self._locks.setdefault(workspace, asyncio.Lock())
        async with lock:
            new = WorkspaceSet(workspace, clean["version"], clean["ready_made"])
            loaded = await asyncio.gather(*(_load_own(a, max_log_entries, self._http_factory) for a in clean["apis"]))
            new.own = {o.registration.api_id: o for o in loaded}
            for api_id, key in clean["keys"].items():
                entry = registry.get_api(api_id)
                if entry is None or entry.client is None:
                    continue
                reg = entry.registration
                # An API with an access policy (the Knowledge Base) keeps it with the workspace's key: every
                # request is still pinned to the caller's workspace and knowledge classes. The workspace's key
                # is sent whatever the caller's tier.
                new.key_clients[api_id] = ApiClient(
                    base_url=reg.base_url, api_key=key, timeout=reg.request_timeout,
                    max_per_minute=reg.max_requests_per_minute, auth_header_name=reg.auth_header_name,
                    auth_header_value_prefix=reg.auth_header_value_prefix, api_id=api_id,
                    extra_headers=reg.extra_headers, max_log_entries=max_log_entries,
                    access_policy=reg.access or "",
                    key_by_tier={t: key for t in ("public", "full")} if reg.access else None)
            await _check_workspace_keys(new, registry)
            old = self._sets.get(workspace)
            self._sets[workspace] = new
        if old:
            _close_later(old)
        logger.info(f"Workspace {workspace}: set {new.version} — ready-made {new.ready_made}, "
                    f"own {sorted(new.own_ids())}")
        return new

    async def delete(self, workspace: str) -> bool:
        old = self._sets.pop(workspace, None)
        if old:
            _close_later(old)
        return old is not None

    async def close(self):
        for s in self._sets.values():
            await s.close()
        self._sets.clear()


def _close_later(old: WorkspaceSet, delay: float = 60.0):
    """Close a replaced set's clients once requests already using it have finished."""
    async def later():
        await asyncio.sleep(delay)
        await old.close()
    try:
        asyncio.get_running_loop().create_task(later())
    except RuntimeError:
        pass


KEY_CHECK_TIMEOUT = 15


def auth_check_tool(entry) -> Optional[dict]:
    """The tool an API's health ``auth_check`` names (by operation id or tool name), or None."""
    check = entry.registration.auth_check if entry else ""
    if not check:
        return None
    name = f"{entry.registration.api_id}_{check}"
    return next((t for t in entry.tools if t.get("_operation_id") == check or t.get("name") == name), None)


async def _check_workspace_keys(ws: WorkspaceSet, registry) -> None:
    """Check each workspace key for a ready-made API with an ``auth_check`` (one small call). A key that is
    refused, or can't be checked, isn't used: that API is unavailable to the workspace, with no fallback to
    the server's key, until a later set brings a key that passes (spec 002 amendment). APIs with an access
    policy (the Knowledge Base, whose keys the caller issues) aren't checked."""
    async def check(api_id, client):
        entry = registry.get_api(api_id)
        tool = auth_check_tool(entry)
        if tool is None or entry.registration.access:
            return api_id, None
        try:
            r = await asyncio.wait_for(client.call_tool(tool, {}), KEY_CHECK_TIMEOUT)
        except Exception as e:
            return api_id, f"this workspace's key couldn't be checked ({type(e).__name__})"
        if r.get("success"):
            return api_id, None
        code = r.get("status_code") or 0
        if code in (401, 403):
            return api_id, f"this workspace's key was refused (HTTP {code})"
        return api_id, f"this workspace's key couldn't be checked (HTTP {code})" if code else \
            "this workspace's key couldn't be checked (no answer)"
    for api_id, problem in await asyncio.gather(*(check(a, c) for a, c in ws.key_clients.items())):
        if problem:
            ws.key_problems[api_id] = problem
            client = ws.key_clients.pop(api_id)
            _close_later_client(client)
            logger.info(f"Workspace {ws.workspace}: {api_id} not used: {problem}")


def _close_later_client(client) -> None:
    try:
        asyncio.get_running_loop().create_task(client.close())
    except RuntimeError:
        pass


def summary(ws: WorkspaceSet, registry) -> dict:
    """{version, loaded: {id: tools}, unavailable: {id: reason}} for a set, ready-made APIs included."""
    loaded, unavailable = {}, {}
    gone = registry.unavailable
    for api_id in ws.ready_made:
        tools = registry.get_tools(api_id)
        reg = registry.registration(api_id)
        if tools and api_id in ws.key_problems:
            unavailable[api_id] = ws.key_problems[api_id]
        elif tools and reg is not None and reg.workspace_key_only and api_id not in ws.key_clients:
            unavailable[api_id] = (f"needs this workspace's own key ({reg.workspace_key_only} is not set on this "
                                   "server)")
        elif tools:
            loaded[api_id] = len(tools)
        else:
            unavailable[api_id] = (gone.get(api_id) or {}).get("reason") or "not loaded on this server"
    for api_id, o in ws.own.items():
        if o.loaded:
            loaded[api_id] = len(o.tools)
        else:
            unavailable[api_id] = o.reason or "not loaded"
    return {"version": ws.version, "loaded": loaded, "unavailable": unavailable}
