"""Spec 001, step 2: the config file, and one path for any number of APIs."""
import asyncio
import json
from dataclasses import fields
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mars import AgentConfig, MarsAgent
from mars.config_file import ConfigError, load_config
from mars.registry import APIRegistry

ROOT = Path(__file__).resolve().parents[1]
CARDANO = ROOT / "config" / "cardano.yaml"
ENV = ["GRIDSCAN_API_KEY", "GRIDSCAN_BASE_URL", "CARDANO_KB_API_KEY", "CARDANO_KB_BASE_URL", "CARDANO_KB_API_ENABLED",
       "CARDANO_KB_OPENAPI_FILE", "CARDANO_KB_OPENAPI_URL", "MIDNIGHT_API_ENABLED", "MIDNIGHT_BASE_URL", "AGENT_MODEL"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


def write(tmp_path, text, name="mars.yaml"):
    p = tmp_path / name
    p.write_text(text)
    return p


def spec_file(tmp_path, ops=("ping",), name="spec.json"):
    p = tmp_path / name
    p.write_text(json.dumps({"openapi": "3.0.0", "paths": {f"/{o}": {"get": {"operationId": o}} for o in ops}}))
    return p


# --- reading the file ------------------------------------------------------------------------------------

def test_a_minimal_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_KEY", "s3cret")
    spec_file(tmp_path)
    cfg = load_config(write(tmp_path, """
agent: {name: Demo, model: claude-haiku-5-5, max_tool_rounds: 4, instructions: Be brief.}
apis:
  - id: demo
    base_url: https://demo.example/
    openapi: spec.json
    auth: {header: Authorization, prefix: "Bearer ", key: "${DEMO_KEY}"}
    operations: {exclude: [deleteThing]}
    rate_limit_per_minute: 5
    timeout: 3
    health: {path: /health}
"""))
    assert (cfg.agent_name, cfg.model, cfg.max_tool_calls_per_turn, cfg.system_prompt) == ("Demo", "claude-haiku-5-5", 4, "Be brief.")
    (reg,) = cfg.api_registrations
    assert reg.api_id == "demo" and reg.name == "demo" and reg.base_url == "https://demo.example"
    assert reg.openapi_file == str(tmp_path / "spec.json")          # relative to the config file
    assert (reg.auth_header_name, reg.auth_header_value_prefix, reg.api_key) == ("Authorization", "Bearer ", "s3cret")
    assert reg.excluded_operations == ["deleteThing"] and reg.approved_operations is None
    assert (reg.max_requests_per_minute, reg.request_timeout, reg.health_path) == (5, 3, "/health")
    assert reg.enabled and not reg.unavailable_reason


def test_variables_defaults_and_a_missing_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("ON", "no")
    cfg = load_config(write(tmp_path, """
apis:
  - {id: a, base_url: "${A_URL:-http://a}", openapi: https://a/openapi.json}
  - {id: b, base_url: "${B_URL}", openapi: https://b/openapi.json, auth: {header: X-Key, key: "${B_KEY}"}}
  - {id: c, enabled: "${ON}", base_url: http://c, openapi: https://c/openapi.json}
"""))
    a, b, c = cfg.api_registrations
    assert a.base_url == "http://a" and a.openapi_url == "https://a/openapi.json" and not a.unavailable_reason
    assert b.unavailable_reason == "not configured: B_KEY, B_URL not set"
    assert c.enabled is False


def test_the_agent_section_keeps_what_it_does_not_set(tmp_path):
    base = AgentConfig(anthropic_api_key="k", model="claude-opus-5-5")
    cfg = load_config(write(tmp_path, "apis: [{id: a, base_url: http://a, openapi: https://a/o.json}]"), base=base)
    assert cfg.anthropic_api_key == "k" and cfg.model == "claude-opus-5-5" and "Cardano" in cfg.system_prompt


@pytest.mark.parametrize("text, message", [
    ("apis: []", "apis: required"),
    ("agent: {colour: red}\napis: [{id: a, base_url: x, openapi: y}]", "agent.colour: unknown field"),
    ("agent: {plugins: [x]}\napis: [{id: a, base_url: x, openapi: y}]", "agent.plugins: not available yet (spec 001, step 3)"),
    ("apis: [{id: a, base_url: x, openapi: y, colour: red}]", "apis[0].colour: unknown field"),
    ("apis: [{id: a, base_url: x, openapi: y, companions: [b]}]", "apis[0].companions: not available yet (spec 001, step 3)"),
    ("apis: [{id: a, base_url: x, openapi: y, match: [x]}]", "apis[0].match: not available yet (spec 001, step 4)"),
    ("apis: [{id: Bad-Id, base_url: x, openapi: y}]", "apis[0].id: required"),
    ("apis: [{id: a, openapi: y}]", "apis[a].base_url: required"),
    ("apis: [{id: a, base_url: x}]", "apis[a].openapi: required"),
    ("apis: [{id: a, base_url: x, openapi: {path: y}}]", "apis[a].openapi.path: unknown field"),
    ("apis: [{id: a, base_url: x, openapi: y, auth: {key: k}}]", "apis[a].auth.header: required"),
    ("apis: [{id: a, base_url: x, openapi: y, timeout: soon}]", "apis[a].timeout: must be a whole number"),
    ("apis: [{id: a, base_url: x, openapi: y, enabled: maybe}]", "apis[a].enabled: must be true or false"),
    ("apis: [{id: a, base_url: x, openapi: y}, {id: a, base_url: x, openapi: y}]", "apis[a]: the id is used twice"),
    ("agent: {model: '${NO_SUCH_MODEL}'}\napis: [{id: a, base_url: x, openapi: y}]", "agent: NO_SUCH_MODEL not set"),
    ("apis: [oops", "not valid YAML"),
])
def test_mistakes_are_refused_by_name(tmp_path, text, message):
    with pytest.raises(ConfigError) as e:
        load_config(write(tmp_path, text))
    assert message in str(e.value)


# --- the shipped Cardano config builds what the environment variables build --------------------------------

COMPARED = [f.name for f in fields(__import__("mars.config", fromlist=["APIRegistration"]).APIRegistration)
            if f.name not in ("unavailable_reason", "health_url", "health_path", "openapi_file")]


def _same(a, b):
    for name in COMPARED:
        assert getattr(a, name) == getattr(b, name), (a.api_id, name)
    assert Path(a.openapi_file or ".").resolve() == Path(b.openapi_file or ".").resolve(), a.api_id


@pytest.mark.parametrize("env", [
    {"GRIDSCAN_API_KEY": "g"},
    {"GRIDSCAN_API_KEY": "g", "CARDANO_KB_BASE_URL": "http://kb:8090", "CARDANO_KB_API_KEY": "k"},
    {"GRIDSCAN_API_KEY": "g", "CARDANO_KB_BASE_URL": "http://kb", "CARDANO_KB_API_ENABLED": "true",
     "CARDANO_KB_OPENAPI_URL": "http://kb/openapi.json", "MIDNIGHT_BASE_URL": "http://mn", "GRIDSCAN_BASE_URL": "http://gs"},
    {"GRIDSCAN_API_KEY": "g", "MIDNIGHT_API_ENABLED": "false", "CARDANO_KB_API_ENABLED": "false"},
])
def test_cardano_yaml_matches_the_environment_setup(env, monkeypatch):
    monkeypatch.chdir(ROOT)                                       # the env setup reads ./specs from here
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    legacy = APIRegistry(AgentConfig(gridscan_api_key=env["GRIDSCAN_API_KEY"],
                                     gridscan_base_url=env.get("GRIDSCAN_BASE_URL", "https://ada.api.gridscan.io")))
    expected = {r.api_id: r for r in legacy._build_legacy_registrations()}
    got = {r.api_id: r for r in load_config(CARDANO).api_registrations if r.enabled and not r.unavailable_reason}
    assert sorted(got) == sorted(expected)
    for api_id in got:
        _same(got[api_id], expected[api_id])


def test_cardano_yaml_reports_why_an_api_is_missing(monkeypatch):
    cfg = load_config(CARDANO)
    why = {r.api_id: r.unavailable_reason for r in cfg.api_registrations}
    assert why == {"gridscan": "not configured: GRIDSCAN_API_KEY not set",
                   "cardano_kb": "not configured: CARDANO_KB_BASE_URL not set", "midnight": ""}


# --- one path ------------------------------------------------------------------------------------------------

class Client:
    def __init__(self):
        self.calls, self.call_log = [], []

    async def call_tool(self, tool_def, arguments):
        self.calls.append(tool_def["name"])
        return {"success": True, "status_code": 200, "data": {"ok": tool_def["name"]}, "endpoint": tool_def["name"],
                "duration_ms": 1}

    def get_analytics(self, total_endpoints=0):
        return {"total_calls": len(self.calls), "total_errors": 0, "avg_duration_ms": 1,
                "endpoints": {n: {"calls": self.calls.count(n), "errors": 0} for n in set(self.calls)}}

    async def close(self):
        pass


def _tool(api_id, op, path="/x"):
    return {"name": f"{api_id}_{op}", "_api_id": api_id, "_path": path, "_method": "GET", "_params_map": {}}


async def test_any_api_ids_load_and_are_routed_to(tmp_path):
    """A config with no Cardano API at all: its tools load, and chat is offered all of them."""
    spec_file(tmp_path, ("listTickets", "getTicket"))
    cfg = load_config(write(tmp_path, "apis: [{id: helpdesk, base_url: http://h, openapi: spec.json}]"),
                      base=AgentConfig(anthropic_api_key="t"))
    agent = MarsAgent(config=cfg)
    await agent.initialize()
    assert sorted(agent.tool_names) == ["helpdesk_getTicket", "helpdesk_listTickets"]
    assert await agent._route_request("show ticket 12", "s") == {"helpdesk"}
    await agent.close()


async def test_skipped_apis_are_reported_not_loaded(tmp_path):
    spec_file(tmp_path)
    cfg = load_config(write(tmp_path, """
apis:
  - {id: a, base_url: http://a, openapi: spec.json}
  - {id: b, base_url: "${B_URL}", openapi: spec.json}
  - {id: c, enabled: false, base_url: http://c, openapi: spec.json}
"""), base=AgentConfig(anthropic_api_key="t"))
    agent = MarsAgent(config=cfg)
    await agent.initialize()
    assert agent.tool_names == ["a_ping"]
    assert agent.registry.unavailable == {"b": {"name": "b", "reason": "not configured: B_URL not set"},
                                          "c": {"name": "c", "reason": "disabled"}}
    await agent.close()


def test_midnight_comes_with_gridscan_when_the_kb_is_off():
    agent = MarsAgent(config=AgentConfig(anthropic_api_key="t"))
    agent.add_api("gridscan", [_tool("gridscan", "block_latest")], Client())
    agent.add_api("midnight", [_tool("midnight", "getThawSchedule")], Client())
    selected = agent._with_companion_apis(asyncio.run(agent._route_request("latest block", "s")), None)
    assert selected == {"gridscan", "midnight"}


def test_analytics_keep_the_page_fields_and_add_each_api():
    agent = MarsAgent(config=AgentConfig(anthropic_api_key="t"))
    gs, mn = Client(), Client()
    agent.add_api("gridscan", [_tool("gridscan", "a"), _tool("gridscan", "b")], gs)
    agent.add_api("midnight", [_tool("midnight", "c")], mn)
    gs.calls += ["gridscan_a", "gridscan_a"]
    mn.calls += ["midnight_c"]
    a = agent.api_analytics
    assert a["total_calls"] == 3 and a["unique_endpoints_used"] == 2 and a["total_endpoints_available"] == 3
    assert a["coverage_pct"] == 66.7 and list(a["endpoints"]) == ["gridscan: gridscan_a", "midnight: midnight_c"]
    assert set(a["apis"]) == {"gridscan", "midnight"}


# --- the server --------------------------------------------------------------------------------------------

@pytest.fixture
def server(monkeypatch, tmp_path):
    """MARS with only Gridscan and Midnight (the KB switched off), loaded from fakes."""
    import importlib
    import mars.server as srv
    monkeypatch.delenv("AGENT_CALLERS_FILE", raising=False)
    monkeypatch.delenv("AGENT_API_KEY", raising=False)
    srv = importlib.reload(srv)

    async def no_load(self):
        self._initialized = True
    monkeypatch.setattr(MarsAgent, "initialize", no_load)
    with TestClient(srv.app) as c:
        gs = Client()
        utxos = {**_tool("gridscan", "tx_utxos_api_txs_hash_utxos", "/api/txs/{hash}/utxos"),
                 "_params_map": {"hash": {"in": "path", "original_name": "hash"}}}
        srv._agent.add_api("gridscan", [utxos], gs,
                           name="Gridscan API")
        srv._agent.add_api("midnight", [_tool("midnight", "getThawSchedule", "/thaws/{address}/schedule")], Client())
        srv._agent.registry._unavailable["cardano_kb"] = {"name": "Cardano Knowledge Base", "reason": "disabled"}
        yield srv, c, gs


def test_status_lists_every_api_without_the_kb(server):
    _, c, _ = server
    st = c.get("/api/status").json()
    assert set(st["apis"]) == {"gridscan", "midnight"} and st["tools_total"] == 2
    assert st["apis"]["gridscan"] == {"name": "Gridscan API", "tools": 1, "healthy": True}
    assert st["unavailable"] == {"cardano_kb": {"name": "Cardano Knowledge Base", "reason": "disabled"}}
    health = c.get("/api/health").json()
    assert set(health["apis"]) == {"gridscan", "midnight"} and "v2_mode" not in health


def test_a_direct_tool_call_works_without_the_kb(server):
    _, c, gs = server
    r = c.post("/api/tools/gridscan_tx_utxos_api_txs_hash_utxos/call", json={"arguments": {"hash": "ab" * 32}})
    assert r.status_code == 200, r.text
    assert gs.calls == ["gridscan_tx_utxos_api_txs_hash_utxos"]
