"""Workspace API sets (spec 002): each workspace's own choice of ready-made APIs and its own APIs, the safety
rules for workspace-supplied APIs, versions and 409, the preview endpoint, and the caller's-key-only setting."""
import asyncio
import hashlib
import importlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mars import access, workspace_apis as wa
import mars.agent as agent_mod

CARDANO = Path(__file__).resolve().parents[1] / "config" / "cardano.yaml"
WS, WS2, OTHER = "ws-a", "ws-b", "ws-other"
BB_KEY, ZD_KEY = "bridgebot-key", "zendesk-key"
SECRET = "sk-weather-123456"
GS_WS_KEY = "gs-workspace-key-777"

PUBLIC = {"api.weather.test": "93.184.216.34", "docs.weather.test": "93.184.216.35"}


def sha(k):
    return hashlib.sha256(k.encode()).hexdigest()


CALLERS = [
    {"caller_id": "bridgebot", "key_sha256": sha(BB_KEY), "data_classes": ["public_web", "org_faq"],
     "workspaces": [WS, WS2], "manage_workspace_apis": True},
    {"caller_id": "zendesk-ticket-agent", "key_sha256": sha(ZD_KEY), "data_classes": ["org_faq"],
     "workspaces": [WS]},
]

DOC = {
    "openapi": "3.0.0", "info": {"title": "Weather", "description": "Forecasts"},
    "paths": {
        "/forecast": {"get": {"operationId": "getForecast", "summary": "Forecast for a place",
                              "parameters": [{"name": "city", "in": "query", "required": True,
                                              "schema": {"type": "string"}}]}},
        "/big": {"get": {"operationId": "getBig", "summary": "A large answer"}},
        "/alerts": {"post": {"operationId": "createAlert", "summary": "Create an alert"}},
        "/me": {"get": {"summary": "Who am I"}},
    },
}


class Upstream:
    """A fake internet: answers by host name and path, and records what it was sent."""

    def __init__(self):
        self.seen = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host")
        self.seen.append({"ip": request.url.host, "host": host, "path": request.url.path,
                          "headers": dict(request.headers), "sni": request.extensions.get("sni_hostname"),
                          "params": dict(request.url.params)})
        path = request.url.path
        if path == "/openapi.json":
            return httpx.Response(200, json=DOC)
        if path == "/moved.json":
            return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest"})
        if path == "/forecast":
            return httpx.Response(200, json={"city": request.url.params.get("city"), "rain": True})
        if path == "/big":
            return httpx.Response(200, content=b"x" * (wa.MAX_BYTES + 5000))
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def upstream(monkeypatch):
    up = Upstream()

    async def fake_resolve(host, port):
        table = {**PUBLIC, "internal.weather.test": "10.0.0.5", "meta.weather.test": "169.254.169.254",
                 "loop.weather.test": "127.0.0.1", "six.weather.test": "::1", "home.weather.test": "192.168.1.4",
                 "mixed.weather.test": ["93.184.216.36", "10.1.1.1"]}
        if host in table:
            v = table[host]
            return v if isinstance(v, list) else [v]
        if host.replace(".", "").isdigit() or ":" in host:
            return [host]
        raise OSError("no such host")
    monkeypatch.setattr(wa, "resolve", fake_resolve)
    transport = httpx.MockTransport(up.handler)
    safe_http = wa.SafeHttp
    up.factory = lambda: safe_http(transport=transport)
    return up


@pytest.fixture
def server(tmp_path, monkeypatch, upstream):
    p = tmp_path / "callers.json"
    p.write_text(json.dumps(CALLERS))
    monkeypatch.setenv("AGENT_CALLERS_FILE", str(p))
    monkeypatch.setenv("MARS_CONFIG", str(CARDANO))
    monkeypatch.setenv("GRIDSCAN_API_KEY", "server-gs-key")
    monkeypatch.setenv("BRIDGEBOT_KB_URL", "http://kb.invalid")
    monkeypatch.delenv("MARS_REQUIRE_CALLER_KEY", raising=False)
    monkeypatch.delenv("MARS_ALLOWED_PRIVATE_HOSTS", raising=False)
    import mars.server as srv
    srv = importlib.reload(srv)
    with TestClient(srv.app) as c:
        srv._workspaces = wa.WorkspaceStore(http_factory=upstream.factory)
        # Ready-made APIs with fake clients, so nothing is fetched from the network.
        srv._agent.add_api("gridscan", [_tool("gridscan", "getTip", "/tip")], FakeClient("gridscan"))
        srv._agent.add_api("midnight", [_tool("midnight", "getSchedule", "/schedule")], FakeClient("midnight"))
        yield srv, c
    access._callers = {}
    access.configure([], [])


def _tool(api, op, path):
    return {"name": f"{api}_{op}", "_path": path, "_method": "GET", "_params_map": {}, "_operation_id": op,
            "_api_id": api, "description": op}


class FakeClient:
    def __init__(self, api):
        self.api, self.calls = api, []

    async def call_tool(self, tool_def, arguments):
        self.calls.append(tool_def["name"])
        return {"success": True, "status_code": 200, "data": {"from": self.api}, "endpoint": tool_def["_path"],
                "duration_ms": 1}

    async def close(self):
        pass


def H(key=BB_KEY, ws=WS):
    h = {"X-API-Key": key}
    if ws:
        h["X-Workspace-Id"] = ws
    return h


def weather(**over):
    api = {"id": "weather", "name": "Weather", "description": "Forecasts and rain for any city.",
           "base_url": "https://api.weather.test", "openapi": {"url": "https://docs.weather.test/openapi.json"},
           "auth": {"header": "Authorization", "prefix": "Bearer ", "key": SECRET},
           "operations": ["getForecast", "getBig", "GET /me"]}
    api.update(over)
    return api


def put(c, ws=WS, version="v1", ready=None, apis=None, key=BB_KEY):
    body = {"version": version, "ready_made": ready if ready is not None else ["midnight"],
            "apis": apis if apis is not None else [weather()]}
    return c.put(f"/api/workspaces/{ws}/apis", json=body, headers=H(key, ws))


# --- the endpoints ----------------------------------------------------------------------------------

def test_put_loads_the_set_and_get_never_shows_a_key(server, upstream, caplog):
    srv, c = server
    caplog.set_level(logging.DEBUG)
    r = put(c, ready=["midnight", {"id": "gridscan", "key": GS_WS_KEY}])
    assert r.status_code == 200, r.text
    assert r.json() == {"version": "v1", "loaded": {"midnight": 1, "gridscan": 1, "weather": 3}, "unavailable": {}}
    got = c.get(f"/api/workspaces/{WS}/apis", headers=H()).json()
    assert got["ready_made"] == ["midnight", "gridscan"] and got["apis"]["weather"]["tools"] == 3
    assert got["apis"]["weather"]["reachable"] is True
    status = c.get("/api/status", headers=H()).json()
    assert status["workspace"]["version"] == "v1" and "weather" in status["workspace"]["apis"]
    for text in (r.text, json.dumps(got), json.dumps(status), caplog.text):
        assert SECRET not in text and GS_WS_KEY not in text
    # Another workspace sees no set of its own, and none of this one.
    assert "workspace" not in c.get("/api/status", headers=H(ws=WS2)).json()
    assert c.get(f"/api/workspaces/{WS2}/apis", headers=H(ws=WS2)).status_code == 404


def test_only_managing_callers_for_their_workspaces(server):
    _, c = server
    assert put(c, key=ZD_KEY).status_code == 403                           # may not manage
    assert put(c, ws=OTHER).status_code == 403                             # not its workspace
    assert c.get(f"/api/workspaces/{WS}/apis", headers=H(ZD_KEY)).status_code == 403
    assert c.delete(f"/api/workspaces/{WS}/apis", headers=H(ZD_KEY)).status_code == 403
    assert c.post("/api/openapi/preview", json={"base_url": "https://api.weather.test", "openapi": {"url": "x"}},
                  headers=H(ZD_KEY)).status_code == 403


def test_delete_forgets_the_set(server):
    _, c = server
    put(c)
    assert c.delete(f"/api/workspaces/{WS}/apis", headers=H()).json() == {"deleted": True}
    assert c.get(f"/api/workspaces/{WS}/apis", headers=H()).status_code == 404


@pytest.mark.parametrize("change,field", [
    ({"ready": ["nope"]}, "ready_made"),
    ({"ready": [{"id": "midnight", "key": "k"}]}, "key"),                     # no auth header to send it in
    ({"apis": [weather(id="Weather")]}, "id"),
    ({"apis": [weather(id="gridscan")]}, "id"),                               # a ready-made API's id
    ({"apis": [weather(id="gridscan_extra")]}, "id"),                         # its tool names would clash
    ({"apis": [weather(), weather()]}, "id"),
    ({"apis": [weather(base_url="http://api.weather.test")]}, "base_url"),
    ({"apis": [weather(base_url="https://user:pw@api.weather.test")]}, "base_url"),
    ({"apis": [weather(openapi={})]}, "openapi"),
    ({"apis": [weather(openapi={"url": "http://docs.weather.test/o.json"})]}, "openapi.url"),
    ({"apis": [weather(description="")]}, "description"),
    ({"apis": [weather(auth={"key": "k"})]}, "auth.header"),
    ({"apis": [weather(auth={"header": "Host", "key": "k"})]}, "auth.header"),
    ({"apis": [weather(operations=[f"op{i}" for i in range(101)])]}, "operations"),
    ({"apis": [weather(id=f"w{i}") for i in range(11)]}, "apis"),
])
def test_a_bad_set_is_refused_and_changes_nothing(server, change, field):
    _, c = server
    assert put(c).status_code == 200
    r = put(c, version="v2", ready=change.get("ready"), apis=change.get("apis"))
    assert r.status_code == 422 and r.json()["detail"]["field"] == field
    assert c.get(f"/api/workspaces/{WS}/apis", headers=H()).json()["version"] == "v1"


# --- safety -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["internal.weather.test", "meta.weather.test", "loop.weather.test",
                                  "six.weather.test", "home.weather.test", "mixed.weather.test",
                                  "169.254.169.254", "127.0.0.1", "[::1]", "10.0.0.1"])
def test_private_addresses_are_refused(server, upstream, host):
    _, c = server
    r = put(c, apis=[weather(openapi={"url": f"https://{host}/openapi.json"})])
    assert r.status_code == 200
    assert "private or reserved" in r.json()["unavailable"]["weather"]
    assert upstream.seen == []                                            # nothing was sent


def test_the_allowlist_lets_an_approved_internal_host_through(server, upstream, monkeypatch):
    _, c = server
    monkeypatch.setenv("MARS_ALLOWED_PRIVATE_HOSTS", "internal.weather.test")
    r = put(c, apis=[weather(base_url="https://internal.weather.test",
                             openapi={"url": "https://internal.weather.test/openapi.json"})])
    assert r.json()["loaded"]["weather"] == 3


def test_the_connection_goes_to_the_checked_address_with_the_real_host_name(server, upstream):
    _, c = server
    put(c)
    fetch = upstream.seen[0]
    assert fetch["ip"] == PUBLIC["docs.weather.test"] and fetch["host"] == "docs.weather.test"
    assert fetch["sni"] == "docs.weather.test"


def test_a_redirect_is_not_followed(server, upstream):
    _, c = server
    r = put(c, apis=[weather(openapi={"url": "https://docs.weather.test/moved.json"})])
    assert "redirects" in r.json()["unavailable"]["weather"]
    assert [s["path"] for s in upstream.seen] == ["/moved.json"]


def test_only_get_operations_are_loaded(server):
    srv, c = server
    r = put(c, apis=[weather(operations=["createAlert"])])
    assert "GET" in r.json()["unavailable"]["weather"]
    r = put(c, version="v2", apis=[weather(operations=None)])              # none chosen: every GET operation
    ws = srv._workspaces.get(WS)
    assert sorted(t["_operation_id"] or t["_path"] for t in ws.own["weather"].tools) == ["/me", "getBig", "getForecast"]


def test_a_non_get_call_is_refused_by_the_client(upstream):
    client = wa.WorkspaceApiClient(base_url="https://api.weather.test", api_id="weather", http=upstream.factory())
    r = asyncio.run(client.call_tool({**_tool("weather", "createAlert", "/alerts"), "_method": "POST"}, {}))
    assert not r["success"] and "only GET" in r["data"] and upstream.seen == []


def test_a_large_response_is_cut(server, upstream):
    srv, c = server
    put(c)
    own = srv._workspaces.get(WS).own["weather"]
    tool = own.tool_map["weather_getBig"]
    r = asyncio.run(own.client.call_tool(tool, {}))
    assert r["success"] and r["data"].endswith("(response cut at 2 MB)")
    assert len(r["data"]) < wa.MAX_BYTES + 100


def test_documents_too_large_or_not_openapi_are_refused():
    with pytest.raises(ValueError):
        wa.parse_document("x" * (wa.MAX_BYTES + 1))
    with pytest.raises(ValueError):
        wa.parse_document("just: text")
    assert wa.parse_document("paths: {}\nopenapi: 3.0.0")["paths"] == {}


# --- versions and isolation ---------------------------------------------------------------------------

def _model(monkeypatch, script):
    seen = []

    async def acompletion(**params):
        seen.append(params)
        return script[len(seen) - 1]
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    return seen


def _reply(text=None, tool=None, args="{}"):
    calls = [SimpleNamespace(id="c1", function=SimpleNamespace(name=tool, arguments=args))] if tool else None
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls, content=text or ""))],
                           usage=None)


def _offered(params):
    return {t["function"]["name"] for t in params["tools"]}


def test_an_unknown_version_gets_409_and_no_model_call(server, monkeypatch):
    _, c = server
    seen = _model(monkeypatch, [])
    r = c.post("/api/chat", json={"message": "rain?", "workspace_apis_version": "v1", "api_key": "k"}, headers=H())
    assert r.status_code == 409 and r.json() == {"detail": "workspace_apis_outdated", "have": None}
    put(c)
    r = c.post("/api/chat", json={"message": "rain?", "workspace_apis_version": "v0", "api_key": "k"}, headers=H())
    assert r.json() == {"detail": "workspace_apis_outdated", "have": "v1"} and seen == []


def test_a_workspace_uses_its_own_set_only(server, upstream, monkeypatch):
    srv, c = server
    put(c, ready=["midnight"], apis=[weather()])
    put(c, ws=WS2, ready=[{"id": "gridscan", "key": GS_WS_KEY}], apis=[])
    seen = _model(monkeypatch, [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='["weather"]'))]),   # routing
        _reply(tool="weather_getForecast", args=json.dumps({"city": "Galway"})),
        _reply("Rain in Galway."),
    ])
    r = c.post("/api/chat", json={"message": "will it rain in Galway?", "workspace_apis_version": "v1",
                                  "api_key": "caller-key"}, headers=H())
    assert r.status_code == 200, r.text
    assert r.json()["apis_used"] == ["weather"] and r.json()["reply"] == "Rain in Galway."
    offered = _offered(seen[1])
    assert "weather_getForecast" in offered and not any(t.startswith("gridscan_") for t in offered)
    call = [s for s in upstream.seen if s["path"] == "/forecast"][0]
    assert call["headers"]["authorization"] == f"Bearer {SECRET}" and call["params"] == {"city": "Galway"}

    # Workspace B: only gridscan. Weather is neither offered nor callable, even by name.
    seen = _model(monkeypatch, [_reply(tool="weather_getForecast", args="{}"), _reply("no")])
    r = c.post("/api/chat", json={"message": "will it rain?", "workspace_apis_version": "v1",
                                  "api_key": "caller-key", "session_id": "b"}, headers=H(ws=WS2))
    assert r.status_code == 200
    assert _offered(seen[0]) == {"gridscan_getTip"}
    assert r.json()["apis_used"] in ([], ["unknown"])
    assert len([s for s in upstream.seen if s["path"] == "/forecast"]) == 1


def test_a_ready_made_api_outside_the_set_is_never_called(server, monkeypatch):
    srv, c = server
    put(c, ready=["midnight"], apis=[])
    _model(monkeypatch, [_reply(tool="gridscan_getTip"), _reply("done")])
    r = c.post("/api/chat", json={"message": "tip?", "workspace_apis_version": "v1", "api_key": "k"}, headers=H())
    assert r.status_code == 200
    assert srv._agent.registry.get_client("gridscan").calls == []


def test_without_a_version_the_server_apis_are_used_as_before(server, monkeypatch):
    _, c = server
    put(c, ready=["midnight"], apis=[weather()])
    seen = _model(monkeypatch, [_reply('["gridscan"]'), _reply("ok"), _reply("ok")])
    assert c.post("/api/chat", json={"message": "tip?", "api_key": "k"}, headers=H()).status_code == 200
    offered = set().union(*(_offered(p) for p in seen if p.get("tools")))
    assert "gridscan_getTip" in offered and not any(t.startswith("weather_") for t in offered)


def test_a_workspace_key_for_a_ready_made_api_is_used_for_that_workspace_only(server, monkeypatch):
    srv, c = server
    put(c, ready=[{"id": "gridscan", "key": GS_WS_KEY}], apis=[])
    sent = []

    async def fake_send(self, method, url, params, headers, body):
        sent.append(headers)
        return httpx.Response(200, json={"tip": 1}, request=httpx.Request(method, url))
    monkeypatch.setattr(wa.ApiClient, "_send", fake_send)
    _model(monkeypatch, [_reply(tool="gridscan_getTip"), _reply("done")])
    c.post("/api/chat", json={"message": "tip?", "workspace_apis_version": "v1", "api_key": "k"}, headers=H())
    assert sent and sent[0]["x-project-id"] == GS_WS_KEY
    assert srv._agent.registry.get_client("gridscan").calls == []          # not the server's client


# --- a ready-made API without a server key (spec 002 amendment) -------------------------------------

@pytest.fixture
def keyless(server, monkeypatch):
    """Gridscan loaded without a server key: WS sends its own key, WS2 uses Gridscan without one."""
    srv, c = server
    srv._agent.add_api("gridscan", [_tool("gridscan", "getTip", "/tip")], FakeClient("gridscan"),
                       workspace_key_only="GRIDSCAN_API_KEY", auth_header_name="x-project-id", api_key="")
    sent = []

    async def fake_send(self, method, url, params, headers, body):
        sent.append(headers)
        return httpx.Response(200, json={"tip": 1}, request=httpx.Request(method, url))
    monkeypatch.setattr(wa.ApiClient, "_send", fake_send)
    a = put(c, ready=[{"id": "gridscan", "key": GS_WS_KEY}, "midnight"], apis=[])
    b = put(c, ws=WS2, ready=["gridscan", "midnight"], apis=[])
    return srv, c, sent, a.json(), b.json()


def test_keyless_api_is_used_with_the_workspaces_key_only(keyless, monkeypatch):
    srv, c, sent, a, b = keyless
    assert a["loaded"]["gridscan"] == 1 and "gridscan" not in a["unavailable"]
    assert b["unavailable"]["gridscan"] == "needs this workspace's own key" and "gridscan" not in b["loaded"]
    seen = _model(monkeypatch, [_reply(tool="gridscan_getTip"), _reply("done")])
    r = c.post("/api/chat", json={"message": "tip?", "workspace_apis_version": "v1", "api_key": "k"}, headers=H())
    assert r.status_code == 200 and "gridscan_getTip" in _offered(seen[0])
    assert [h["x-project-id"] for h in sent] == [GS_WS_KEY]
    assert srv._agent.registry.get_client("gridscan").calls == []          # the keyless client is never used


@pytest.mark.parametrize("ws, version", [(WS2, "v1"), (WS, None)])
def test_keyless_api_is_never_offered_or_called_without_a_workspace_key(keyless, monkeypatch, ws, version):
    srv, c, sent, _, _ = keyless
    seen = _model(monkeypatch, [_reply('["gridscan"]'), _reply(tool="gridscan_getTip"), _reply("none"),
                                _reply("none")])
    body = {"message": "what is the current epoch?", "api_key": "k", "session_id": f"s-{ws}-{version}"}
    if version:
        body["workspace_apis_version"] = version
    assert c.post("/api/chat", json=body, headers=H(ws=ws)).status_code == 200
    assert not any(t.startswith("gridscan_") for p in seen if p.get("tools") for t in _offered(p))
    assert sent == [] and srv._agent.registry.get_client("gridscan").calls == []


def test_keyless_api_direct_calls_need_the_workspaces_key(keyless):
    srv, c, sent, _, _ = keyless
    r = c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H())
    assert r.status_code == 200 and r.json()["success"] and [h["x-project-id"] for h in sent] == [GS_WS_KEY]
    for headers in (H(ws=WS2), H(ws=None)):
        r = c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=headers)
        assert r.status_code == 403 and "own key" in r.json()["detail"]
    assert len(sent) == 1 and srv._agent.registry.get_client("gridscan").calls == []


def test_keyless_api_status(keyless):
    srv, c, _, _, _ = keyless
    st = c.get("/api/status", headers=H()).json()
    assert st["apis"]["gridscan"]["needs_workspace_key"] is True and st["apis"]["gridscan"]["tools"] == 1
    assert "gridscan" not in st["unavailable"] and "needs_workspace_key" not in st["apis"]["midnight"]


def test_a_workspace_never_uses_the_servers_key(server, monkeypatch):
    """With a server key too: a workspace's direct call uses its own key, and a workspace without one gets
    nothing (no key is shared between workspaces)."""
    srv, c = server
    put(c, ready=[{"id": "gridscan", "key": GS_WS_KEY}], apis=[])
    sent = []

    async def fake_send(self, method, url, params, headers, body):
        sent.append(headers)
        return httpx.Response(200, json={"tip": 1}, request=httpx.Request(method, url))
    monkeypatch.setattr(wa.ApiClient, "_send", fake_send)
    assert c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H()).status_code == 200
    assert [h["x-project-id"] for h in sent] == [GS_WS_KEY] and srv._agent.registry.get_client("gridscan").calls == []
    put(c, ws=WS2, ready=["gridscan"], apis=[])
    r = c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H(ws=WS2))
    assert r.status_code == 403 and "needs this workspace's own key" in r.json()["detail"]
    assert srv._agent.registry.get_client("gridscan").calls == []          # never the server's key
    # Without a workspace (MARS on its own), the server's key is used as before.
    assert c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H(ws=None)).status_code == 200
    assert srv._agent.registry.get_client("gridscan").calls == ["gridscan_getTip"]


def test_a_free_api_is_used_only_by_workspaces_that_added_it(server, monkeypatch):
    srv, c = server
    put(c, ready=["midnight"], apis=[])
    put(c, ws=WS2, ready=[], apis=[])
    assert c.post("/api/tools/midnight_getSchedule/call", json={"arguments": {}}, headers=H()).status_code == 200
    r = c.post("/api/tools/midnight_getSchedule/call", json={"arguments": {}}, headers=H(ws=WS2))
    assert r.status_code == 403 and "not one of this workspace's APIs" in r.json()["detail"]
    _model(monkeypatch, [_reply(tool="midnight_getSchedule"), _reply("done")])
    c.post("/api/chat", json={"message": "schedule?", "workspace_apis_version": "v1", "api_key": "k"}, headers=H(ws=WS2))
    assert srv._agent.registry.get_client("midnight").calls == ["midnight_getSchedule"]   # only WS's call


def test_without_the_workspaces_set_a_managing_caller_gets_409(server):
    """After a restart MARS holds no sets: a workspace's direct call, identify or evidence is 409, so the caller
    sends the set and retries; nothing runs with the server's APIs and keys meanwhile."""
    srv, c = server
    for path, body in (("/api/tools/midnight_getSchedule/call", {"arguments": {}}), ("/api/identify", {"text": "ab" * 32}),
                       ("/api/evidence", {"query": "x"})):
        r = c.post(path, json=body, headers=H())
        assert r.status_code == 409 and r.json()["detail"] == "workspace_apis_outdated", path
    assert srv._agent.registry.get_client("midnight").calls == []


def test_evidence_uses_the_workspaces_own_knowledge_base_key(server, monkeypatch):
    srv, c = server
    kb = [_tool("bridgebot_kb", "searchHybrid", "/v1/search/hybrid"), _tool("bridgebot_kb", "listEntries", "/v1/entries")]
    srv._agent.add_api("bridgebot_kb", kb, FakeClient("bridgebot_kb"), enabled=True)
    put(c, ws=WS2, ready=["midnight"], apis=[])
    r = c.post("/api/evidence", json={"query": "x"}, headers=H(ws=WS2))
    assert r.status_code == 503 and "for this workspace" in r.json()["detail"]      # not in WS2's set
    put(c, ready=[{"id": "bridgebot_kb", "key": "ws-kb-key"}], apis=[])
    sent = []

    async def fake_send(self, method, url, params, headers, body):
        sent.append(headers)
        return httpx.Response(200, json={"data": []}, request=httpx.Request(method, url))
    monkeypatch.setattr(wa.ApiClient, "_send", fake_send)
    assert c.post("/api/evidence", json={"query": "x"}, headers=H()).status_code == 200
    assert sent and all(h["X-API-Key"] == "ws-kb-key" for h in sent)
    assert srv._agent.registry.get_client("bridgebot_kb").calls == []     # never the server's KB key


# --- each workspace's key is checked; unavailable until it passes (spec 002 amendment) ---------------

GOOD, BAD, DOWN = "gs-good-key", "gs-refused-key", "gs-unchecked-key"


@pytest.fixture
def checked(server, monkeypatch):
    """Gridscan with its auth_check operation; the fake upstream refuses BAD and fails for DOWN."""
    srv, c = server
    check_op = srv._agent.registry.registration("gridscan").auth_check
    tip, block = _tool("gridscan", "getTip", "/tip"), {**_tool("gridscan", check_op, "/blocks/latest"),
                                                       "name": "gridscan_block_latest"}
    srv._agent.add_api("gridscan", [tip, block], FakeClient("gridscan"))
    sent = []

    async def fake_send(self, method, url, params, headers, body):
        key = headers.get("x-project-id")
        sent.append((key, url))
        code = {BAD: 401, DOWN: 503}.get(key, 200)
        return httpx.Response(code, json={"tip": 1} if code == 200 else {"detail": "no"},
                              request=httpx.Request(method, url))
    monkeypatch.setattr(wa.ApiClient, "_send", fake_send)
    return srv, c, sent


def test_a_workspace_key_that_passes_the_check_is_used(checked, monkeypatch):
    srv, c, sent = checked
    r = put(c, ready=[{"id": "gridscan", "key": GOOD}], apis=[]).json()
    assert r["loaded"] == {"gridscan": 2} and r["unavailable"] == {}
    assert sent == [(GOOD, "https://ada.api.gridscan.io/blocks/latest")]      # one small check call


@pytest.mark.parametrize("key, reason", [(BAD, "this workspace's key was refused (HTTP 401)"),
                                         (DOWN, "this workspace's key couldn't be checked (HTTP 503)")])
def test_a_key_that_fails_the_check_leaves_the_api_unavailable_with_no_fallback(checked, monkeypatch, key, reason):
    srv, c, sent = checked
    r = put(c, ready=[{"id": "gridscan", "key": key}], apis=[]).json()
    assert r["unavailable"] == {"gridscan": reason} and r["loaded"] == {}
    seen = _model(monkeypatch, [_reply('["gridscan"]'), _reply(tool="gridscan_getTip"), _reply("none"), _reply("none")])
    c.post("/api/chat", json={"message": "what is the current epoch?", "workspace_apis_version": "v1", "api_key": "k"},
           headers=H())
    assert not any(t.startswith("gridscan_") for p in seen if p.get("tools") for t in _offered(p))
    d = c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H())
    assert d.status_code == 403 and reason in d.json()["detail"]
    assert len(sent) == 1                                                  # only the check
    assert srv._agent.registry.get_client("gridscan").calls == []          # never the server's key instead


def test_workspaces_are_independent_and_a_fixed_key_becomes_available(checked, monkeypatch):
    srv, c, sent = checked
    assert put(c, ready=[{"id": "gridscan", "key": BAD}], apis=[]).json()["unavailable"]
    assert put(c, ws=WS2, ready=[{"id": "gridscan", "key": GOOD}], apis=[]).json()["loaded"] == {"gridscan": 2}
    assert c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H(ws=WS2)).status_code == 200
    assert c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H()).status_code == 403
    assert sent[-1][0] == GOOD                                             # WS2's call, with WS2's key
    assert put(c, version="v2", ready=[{"id": "gridscan", "key": GOOD}], apis=[]).json()["loaded"] == {"gridscan": 2}
    assert c.post("/api/tools/gridscan_getTip/call", json={"arguments": {}}, headers=H()).status_code == 200


def test_deep_status_checks_each_api_of_the_set_with_the_workspaces_own_key(checked, monkeypatch):
    """Spec 002 amendment: for a workspace, deep status checks its set's APIs with its own keys, never the server's."""
    srv, c, sent = checked
    put(c, ready=[{"id": "gridscan", "key": GOOD}, "midnight"], apis=[])
    put(c, ws=WS2, ready=[{"id": "gridscan", "key": BAD}], apis=[])
    sent.clear()
    st = c.get("/api/status?deep=true", headers=H()).json()["apis"]
    assert st["gridscan"]["auth"]["ok"] is True and sent == [(GOOD, "https://ada.api.gridscan.io/blocks/latest")]
    assert st["midnight"]["auth"] == {"ok": None, "needed": False, "detail": "no key needed"}
    st2 = c.get("/api/status?deep=true", headers=H(ws=WS2)).json()["apis"]
    assert st2["gridscan"]["auth"]["ok"] is False and "refused (HTTP 401)" in st2["gridscan"]["auth"]["detail"]
    assert st2["midnight"]["auth"]["in_set"] is False
    assert len(sent) == 1 and srv._agent.registry.get_client("gridscan").calls == []   # no call with any other key


def test_deep_status_without_the_workspaces_set_is_409(server):
    _, c = server
    assert c.get("/api/status?deep=true", headers=H()).status_code == 409
    assert c.get("/api/status", headers=H()).status_code == 200          # the plain status needs no set


def test_a_workspace_knowledge_base_key_keeps_the_workspace_limits(server, monkeypatch):
    """BridgeBot gives each workspace its own Knowledge Base key. MARS sends it, and still pins every request
    to the caller's workspace, whatever the model asks for."""
    srv, c = server
    srv._agent.add_api("bridgebot_kb", [_tool("bridgebot_kb", "listEntries", "/v1/entries")], FakeClient("bridgebot_kb"),
                       enabled=True)
    assert put(c, ready=[{"id": "bridgebot_kb", "key": "ws-kb-key"}], apis=[]).status_code == 200
    sent = []

    async def fake_send(self, method, url, params, headers, body):
        sent.append({"params": dict(params or {}), "headers": headers})
        return httpx.Response(200, json={"items": []}, request=httpx.Request(method, url))
    monkeypatch.setattr(wa.ApiClient, "_send", fake_send)
    _model(monkeypatch, [_reply(tool="bridgebot_kb_listEntries", args=json.dumps({"instance_id": WS2})), _reply("done")])
    c.post("/api/chat", json={"message": "docs?", "workspace_apis_version": "v1", "api_key": "k"}, headers=H())
    assert sent, "the workspace's key client was not used"
    assert sent[0]["headers"]["X-API-Key"] == "ws-kb-key"
    assert sent[0]["params"]["instance_id"] == WS                      # not the other workspace the model asked for


def test_workspace_tools_cannot_be_called_directly(server):
    _, c = server
    put(c)
    assert c.post("/api/tools/weather_getForecast/call", json={"arguments": {}}, headers=H()).status_code == 404


# --- preview ------------------------------------------------------------------------------------------

def test_preview_lists_operations_and_stores_nothing(server, upstream, monkeypatch):
    srv, c = server
    monkeypatch.setattr(wa, "SafeHttp", upstream.factory)
    r = c.post("/api/openapi/preview", json={"base_url": "https://api.weather.test",
                                             "openapi": {"url": "https://docs.weather.test/openapi.json"}},
               headers=H(ws=""))
    assert r.status_code == 200, r.text
    ops = {o["operation_id"]: o for o in r.json()["operations"]}
    assert ops["getForecast"]["usable"] and ops["GET /me"]["usable"]
    assert not ops["createAlert"]["usable"] and ops["createAlert"]["reason"] == "not supported: changes data"
    assert r.json()["usable"] == 3 and r.json()["title"] == "Weather"
    assert srv._workspaces.get(WS) is None


def test_preview_refuses_bad_urls(server):
    _, c = server
    r = c.post("/api/openapi/preview", json={"base_url": "http://x.test", "openapi": {"document": "{}"}}, headers=H())
    assert r.status_code == 422 and r.json()["detail"]["field"] == "base_url"
    r = c.post("/api/openapi/preview", json={"base_url": "https://x.test", "openapi": {"document": "[]"}}, headers=H())
    assert r.status_code == 422 and r.json()["detail"]["field"] == "openapi"


# --- the caller's key only -------------------------------------------------------------------------------

def test_with_require_caller_key_a_chat_needs_the_callers_key(server, monkeypatch):
    srv, c = server
    srv._agent.config.require_caller_key = True
    srv._agent.config.anthropic_api_key = ""
    r = c.post("/api/chat", json={"message": "hi"}, headers=H())
    assert r.status_code == 400 and "caller's Anthropic key" in r.json()["detail"]
    seen = _model(monkeypatch, [_reply("hello")])
    r = c.post("/api/chat", json={"message": "hi", "api_key": "caller-key"}, headers=H())
    assert r.status_code == 200 and r.json()["key_source"] == "request"
    assert seen[-1]["api_key"] == "caller-key"


def test_require_caller_key_drops_the_servers_own_keys(monkeypatch):
    from mars.config import AgentConfig
    from mars.config_file import load_config
    cfg = load_config(CARDANO, env={"GRIDSCAN_API_KEY": "", "BRIDGEBOT_KB_URL": "http://kb"})
    cfg.anthropic_api_key, cfg.require_caller_key = "operator-key", True
    monkeypatch.setenv("EMERGENT_LLM_KEY", "emergent")
    a = agent_mod.MarsAgent(config=cfg)
    assert a.config.anthropic_api_key == "" and not a._use_emergent and a.needs_caller_key()


def test_callers_file_checks_manage_workspace_apis(tmp_path):
    access.configure(["gridscan"], [])
    p = tmp_path / "c.json"
    p.write_text(json.dumps([{**CALLERS[0], "manage_workspace_apis": "yes"}]))
    with pytest.raises(ValueError):
        access.load_callers(str(p))
    access._callers = {}
    access.configure([], [])
