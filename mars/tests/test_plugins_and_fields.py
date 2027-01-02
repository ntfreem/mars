"""Spec 001, step 3: per-API fields and plug-ins, so no code checks an API's id.

Every API here has a made-up id: what used to be written into the code for gridscan, cardano_kb and midnight
must now work for any API that sets the field, and nothing Cardano-specific may run without the plug-in.
"""
import asyncio
import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from mars import AgentConfig, MarsAgent, access
from mars.config_file import load_config
from mars.plugins.cardano.identifiers import bech32_encode

ADDR = bech32_encode("addr", bytes([0x01]) + bytes(range(56)))          # a valid base address
STAKE = bech32_encode("stake", bytes([0xE1]) + bytes(range(28)))


def write(tmp_path, text, name="mars.yaml"):
    p = tmp_path / name
    p.write_text(text)
    return p


def spec_file(tmp_path, paths, name="spec.json"):
    p = tmp_path / name
    p.write_text(json.dumps({"openapi": "3.0.0", "paths": paths}))
    return p


class Client:
    """Answers every call with the payload given for its tool (or 404)."""

    def __init__(self, answers=None, status=200):
        self.answers, self.status, self.calls, self.call_log = answers or {}, status, [], []

    async def call_tool(self, tool_def, arguments):
        self.calls.append((tool_def["name"], dict(arguments)))
        ok = self.status < 400
        return {"success": ok, "status_code": self.status, "endpoint": tool_def["name"], "duration_ms": 1,
                "data": self.answers.get(tool_def["name"], {}) if ok else {"detail": "Not Found"}}

    async def close(self):
        pass


def _tool(api_id, op, path="/x", **extra):
    return {"name": f"{api_id}_{op}", "_operation_id": op, "_path": path, "_method": "GET", "_params_map": {}, **extra}


# --- without the cardano plug-in nothing Cardano-specific runs ------------------------------------------------

def _plain_agent(tmp_path, transforms=""):
    cfg = load_config(write(tmp_path, f"""
apis:
  - {{id: chain, base_url: http://chain, openapi: https://chain/openapi.json {transforms}}}
"""), base=AgentConfig(anthropic_api_key="t"))
    return MarsAgent(config=cfg)


def test_without_the_plugin_no_identifier_note_no_lookup_and_no_memory(tmp_path):
    a = _plain_agent(tmp_path)
    client = Client()
    a.add_api("chain", [_tool("chain", "tx", "/api/txs/{hash}")], client)
    assert a.plugins == []
    assert asyncio.run(a._plugin_notes("s", f"what is {ADDR} and {'ab' * 32}?")) == ""
    assert asyncio.run(a.identify(f"{ADDR} {'ab' * 32}")) == [] and client.calls == []      # no hash probe
    a._context.add_user_message("s", f"look at {STAKE}")
    assert a.get_session_memory("s").get("stake_addresses") is None                         # no Cardano memory
    assert a._context.get_memory("s").get_context_summary() == "No identifiers remembered yet."


def test_without_the_plugin_a_404_stays_an_error_and_results_are_not_transformed(tmp_path):
    a = _plain_agent(tmp_path)
    a.add_api("chain", [_tool("chain", "address")], Client(status=404))
    _, payload, call = asyncio.run(a._execute_tool("chain_address", {"address": ADDR}))
    assert payload.get("error") and not call["success"] and "no_history" not in call
    a = _plain_agent(tmp_path)
    a.add_api("chain", [_tool("chain", "block")], Client({"chain_block": {"time": 1700000000}}))
    text, _, _ = asyncio.run(a._execute_tool("chain_block", {}))
    assert "time_utc" not in text


def test_with_the_plugin_its_rules_follow_chain_api_not_the_name_gridscan(tmp_path):
    cfg = load_config(write(tmp_path, """
agent: {plugins: [{cardano: {chain_api: chain}}]}
apis:
  - {id: chain, base_url: http://chain, openapi: https://chain/openapi.json, transforms: [unix_times_utc]}
  - {id: other, base_url: http://other, openapi: https://other/openapi.json}
"""), base=AgentConfig(anthropic_api_key="t"))
    a = MarsAgent(config=cfg)
    a.add_api("chain", [_tool("chain", "address"), _tool("chain", "block")], Client(status=404))
    a.add_api("other", [_tool("other", "address")], Client(status=404))
    _, payload, call = asyncio.run(a._execute_tool("chain_address", {"address": ADDR}))
    assert payload["no_history"] and call["success"]                       # the chain API's 404 is an answer
    _, payload, call = asyncio.run(a._execute_tool("other_address", {"address": ADDR}))
    assert payload.get("error") and "no_history" not in call               # any other API's stays an error
    a.add_api("chain", [_tool("chain", "block")], Client({"chain_block": {"time": 1700000000}}))
    text, payload, _ = asyncio.run(a._execute_tool("chain_block", {}))
    assert "2023-11-14 22:13:20 UTC" in text and payload == {"time": 1700000000}


# --- per-API fields -----------------------------------------------------------------------------------------

def _fields_agent(tmp_path):
    (tmp_path / "customers.md").write_text("Customers have ids.")
    cfg = load_config(write(tmp_path, """
apis:
  - id: tickets
    base_url: http://t
    openapi: https://t/openapi.json
    companions: [customers]
    priority_operations: [getTicket]
    instructions: Ticket numbers look like T-123.
  - {id: customers, base_url: http://c, openapi: https://c/openapi.json, instructions: {file: customers.md}}
  - {id: docs, base_url: http://d, openapi: https://d/openapi.json}
"""), base=AgentConfig(anthropic_api_key="t"))
    a = MarsAgent(config=cfg)
    a.add_api("tickets", [_tool("tickets", "getTicket"), _tool("tickets", "listTickets")], Client())
    a.add_api("customers", [_tool("customers", "getCustomer")], Client())
    a.add_api("docs", [_tool("docs", "search")], Client())
    return a


def test_companions_come_along_unless_the_caller_may_not_use_them(tmp_path):
    a = _fields_agent(tmp_path)
    assert a._with_companion_apis({"tickets"}, None) == {"tickets", "customers"}
    assert a._with_companion_apis({"docs"}, None) == {"docs"}
    acc = access.Access("app", "", frozenset({"org_faq"}), "public", frozenset({"tickets", "docs"}))
    assert a._with_companion_apis({"tickets"}, acc) == {"tickets"}
    assert a._companion_of("customers") == "tickets" and a._companion_of("docs") == "docs"


def test_priority_operations_shortlist_each_api(tmp_path):
    a = _fields_agent(tmp_path)
    tools, _ = a._get_tools_for_apis({"tickets", "docs"}, priority_only=True)
    assert sorted(t["name"] for t in tools) == ["docs_search", "tickets_getTicket"]      # docs has no shortlist
    tools, _ = a._get_tools_for_apis({"tickets"}, priority_only=False)
    assert len(tools) == 2


def test_each_apis_instructions_are_in_the_prompt_only_when_it_is_in_play(tmp_path):
    a = _fields_agent(tmp_path)
    prompt = a._build_system_prompt("s", {"tickets", "customers"})
    assert "Ticket numbers look like T-123." in prompt and "Customers have ids." in prompt
    assert "You answer questions by calling the API tools" in prompt                     # the default instructions
    prompt = a._build_system_prompt("s", {"docs"})
    assert "T-123" not in prompt and "Customers have ids" not in prompt


# --- the workspace_knowledge policy applies to whichever API sets it ----------------------------------------

def test_the_knowledge_policy_applies_to_any_api_that_sets_it(tmp_path):
    spec_file(tmp_path, {"/v1/search/hybrid": {"post": {"operationId": "searchHybrid", "requestBody": {
        "content": {"application/json": {"schema": {"type": "object", "properties": {"query": {"type": "string"}}}}}}}}})
    cfg = load_config(write(tmp_path, """
apis:
  - id: handbook
    base_url: http://handbook
    openapi: spec.json
    access: workspace_knowledge
    auth: {header: X-API-Key, key: service-key, key_by_tier: {public: pub-key, full: full-key}}
"""), base=AgentConfig(anthropic_api_key="t"))
    a = MarsAgent(config=cfg)
    asyncio.run(a.initialize())
    seen = []

    def handler(request):
        seen.append((request.headers.get("x-api-key"), dict(request.url.params), json.loads(request.content)))
        return httpx.Response(200, json={"data": [
            {"entry_id": "e1", "instance_id": "ws", "data_class": "org_faq", "content": "ok"},
            {"entry_id": "e2", "instance_id": "ws", "data_class": "internal_tech_note", "content": "hidden"}]})
    client = a.registry.get_client("handbook")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tool = a._tool_map["handbook_searchHybrid"]

    async def call(acc):
        token = access.current.set(acc)
        try:
            return await client.call_tool(tool, {"query": "x"})
        finally:
            access.current.reset(token)
    public = access.Access("app", "ws", frozenset({"org_faq", "public_web"}), "public", frozenset({"handbook"}),
                           frozenset({"org_faq", "public_web"}))
    r = asyncio.run(call(public))
    assert seen[-1][0] == "pub-key" and seen[-1][1]["instance_id"] == "ws"            # tier key, forced workspace
    assert [e["entry_id"] for e in r["data"]["data"]] == ["e1"]                         # hidden class dropped
    no_ws = access.Access("app", "", frozenset({"org_faq"}), "public", frozenset({"handbook"}))
    r = asyncio.run(call(no_ws))
    assert not r["success"] and "no authorised workspace" in str(r["data"]) and len(seen) == 1
    r = asyncio.run(client.call_tool(tool, {"query": "x"}))                             # no caller: the API's own key
    assert seen[-1][0] == "service-key"
    asyncio.run(a.close())


# --- the server --------------------------------------------------------------------------------------------

KEY = "app-key"


@pytest.fixture
def server(tmp_path, monkeypatch):
    """MARS from a config file with made-up APIs: a plain one, and a knowledge API with the policy."""
    import importlib
    import mars.server as srv
    cfg = write(tmp_path, """
apis:
  - {id: tickets, base_url: http://t, openapi: https://t/openapi.json, health: {path: /up, auth_check: whoami}}
  - {id: handbook, base_url: http://h, openapi: https://h/openapi.json, access: workspace_knowledge,
     auth: {header: X-API-Key, key_by_tier: {public: pub-key}}}
""")
    callers = tmp_path / "callers.json"
    callers.write_text(json.dumps([{"caller_id": "app", "key_sha256": hashlib.sha256(KEY.encode()).hexdigest(),
                                    "data_classes": ["org_faq"], "workspaces": ["ws"]}]))
    monkeypatch.setenv("MARS_CONFIG", str(cfg))
    monkeypatch.setenv("AGENT_CALLERS_FILE", str(callers))
    srv = importlib.reload(srv)

    async def no_load(self):
        self._initialized = True
    monkeypatch.setattr(MarsAgent, "initialize", no_load)
    with TestClient(srv.app) as c:
        tickets = Client({"tickets_whoami": {"user": "svc"}})
        srv._agent.add_api("tickets", [_tool("tickets", "getTicket"), _tool("tickets", "whoami")], tickets)
        srv._agent.add_api("handbook", [_tool("handbook", "searchHybrid", _method="POST"),
                                        _tool("handbook", "getEntry")], Client())

        async def health(api_id):
            return {"status": "ok"}
        monkeypatch.setattr(srv._agent.registry, "health_check", health)
        yield srv, c, tickets
    access._callers = {}
    access.configure([], [])


H = {"X-API-Key": KEY, "X-Workspace-Id": "ws"}


def test_callers_default_to_every_configured_api(server):
    _, c, _ = server
    me = c.get("/api/caller", headers=H).json()
    assert me["apis"] == ["handbook", "tickets"] and me["knowledge_base_key_configured"] is True


def test_direct_calls_work_for_any_api_but_not_one_with_an_access_policy(server):
    _, c, tickets = server
    assert c.post("/api/tools/tickets_getTicket/call", json={"arguments": {}}, headers=H).status_code == 200
    assert tickets.calls == [("tickets_getTicket", {})]
    r = c.post("/api/tools/handbook_getEntry/call", json={"arguments": {}}, headers=H)
    assert r.status_code == 403


def test_deep_status_checks_credentials_with_the_configured_operation(server):
    _, c, tickets = server
    st = c.get("/api/status?deep=true", headers=H).json()
    assert st["apis"]["tickets"]["auth"]["ok"] is True and ("tickets_whoami", {}) in tickets.calls
    assert st["apis"]["handbook"]["auth"]["ok"] is None            # no auth_check configured: nothing checked


def test_identify_finds_nothing_without_a_plugin(server):
    _, c, _ = server
    assert c.post("/api/identify", json={"text": ADDR}, headers=H).json() == {"identifiers": []}
