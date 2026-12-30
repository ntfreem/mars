"""The Midnight Glacier Drop redemption (thaw) schedule as a third API: its tool, the headers its API
requires, the direct (no-model) tool endpoint, and how chat offers it alongside Gridscan."""
import asyncio
import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mars import access  # noqa: E402
from mars.api_client import ApiClient  # noqa: E402
from mars.config import AgentConfig  # noqa: E402
from tests.cardano_setup import MIDNIGHT_INSTRUCTIONS, default_midnight_registration  # noqa: E402
from mars.registry import APIRegistry  # noqa: E402
from mars.spec_loader import build_tool_definitions, load_openapi_spec_file, resolve_refs  # noqa: E402

from tests.test_caller_access import BB_KEY, ZD_KEY, H, KB_TOOLS, WS, callers_file, server, sha  # noqa: E402,F401

SPEC = os.path.join(os.path.dirname(__file__), "..", "specs", "midnight-thaw-openapi.json")
ADDR = "addr1q" + "x" * 50


def midnight_tools():
    reg = default_midnight_registration()
    return build_tool_definitions(resolve_refs(load_openapi_spec_file(SPEC)), approved_operations=reg.approved_operations,
                                  namespace="midnight", api_id="midnight")


def fake_midnight():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        if request.url.path.endswith("/none/schedule"):
            return httpx.Response(400, json={"type": "no_redeemable_thaws", "message": "No thaws"})
        return httpx.Response(200, json={"thaws": [{"amount": 2858868785, "thawing_period_start": "2026-12-10T00:00:00Z",
                                                    "status": "redeemable", "transaction_id": None}]})

    reg = default_midnight_registration()
    client = ApiClient(base_url="http://midnight.test", api_key="", auth_header_name="", api_id="midnight",
                               extra_headers=reg.extra_headers)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client, seen


def test_the_spec_gives_one_read_only_tool():
    tools = midnight_tools()
    assert [t["name"] for t in tools] == ["midnight_getThawSchedule"]
    t = tools[0]
    assert t["_method"] == "GET" and t["_path"] == "/thaws/{address}/schedule"
    assert t["input_schema"]["required"] == ["address"]


def test_calls_send_the_sites_headers_and_no_key():
    client, seen = fake_midnight()
    tool = midnight_tools()[0]
    r = asyncio.run(client.call_tool(tool, {"address": ADDR}))
    assert r["success"] and r["data"]["thaws"][0]["amount"] == 2858868785
    req = seen[-1]
    assert req.url.path == f"/thaws/{ADDR}/schedule"
    assert req.headers["origin"] == "https://redeem.midnight.gd" and req.headers["referer"] == "https://redeem.midnight.gd/"
    assert "x-api-key" not in req.headers and "x-project-id" not in req.headers


def test_no_thaws_comes_back_as_the_apis_own_answer():
    client, _ = fake_midnight()
    r = asyncio.run(client.call_tool(midnight_tools()[0], {"address": "none"}))
    assert not r["success"] and r["status_code"] == 400 and r["data"]["type"] == "no_redeemable_thaws"
    assert client.circuit_breaker.get_status()["consecutive_failures"] == 0   # a 400 is an answer, not an outage


def test_the_registry_loads_midnight_unless_switched_off(monkeypatch):
    from mars.config_file import legacy_config

    def loads():
        return [r.api_id for r in legacy_config(AgentConfig(anthropic_api_key="x")).api_registrations
                if r.enabled and not r.unavailable_reason]
    monkeypatch.delenv("MIDNIGHT_API_ENABLED", raising=False)
    assert "midnight" in loads()
    monkeypatch.setenv("MIDNIGHT_API_ENABLED", "false")
    assert "midnight" not in loads()


def test_callers_may_be_limited_to_or_from_midnight(tmp_path):
    access.configure(["gridscan", "bridgebot_kb", "midnight"], ["bridgebot_kb"])
    p = tmp_path / "c.json"
    p.write_text(json.dumps([{"caller_id": "app", "key_sha256": sha("k"), "data_classes": ["org_faq"],
                              "workspaces": [WS], "apis": ["gridscan", "bridgebot_kb"]}]))
    try:
        assert "midnight" not in access.load_callers(str(p))["app"].apis
    finally:
        access._callers = {}
    p.write_text(json.dumps([{"caller_id": "app", "key_sha256": sha("k"), "data_classes": ["org_faq"],
                              "workspaces": [WS]}]))
    try:
        assert "midnight" in access.load_callers(str(p))["app"].apis       # no "apis": every configured API
    finally:
        access._callers = {}
        access.configure([], [])


# --- direct tool calls --------------------------------------------------------------------------

def _with_tools(srv, monkeypatch):
    client, seen = fake_midnight()
    tools = {t["name"]: t for t in midnight_tools()}
    monkeypatch.setattr(srv._agent, "_initialized", True)
    monkeypatch.setattr(srv, "_tool", lambda name: (client, tools[name]) if name in tools
                        else (object(), KB_TOOLS[name]) if name in KB_TOOLS else (None, None))
    return seen


def test_every_caller_can_look_up_a_schedule_directly(server, monkeypatch):
    srv, c = server
    seen = _with_tools(srv, monkeypatch)
    for key in (BB_KEY, ZD_KEY):
        r = c.post("/api/tools/midnight_getThawSchedule/call", json={"arguments": {"address": ADDR}}, headers=H(key))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["success"] and body["api_id"] == "midnight" and body["data"]["thaws"][0]["status"] == "redeemable"
    none = c.post("/api/tools/midnight_getThawSchedule/call", json={"arguments": {"address": "none"}}, headers=H(BB_KEY)).json()
    assert none["status_code"] == 400 and none["data"]["type"] == "no_redeemable_thaws"
    assert len(seen) == 3
    log = c.get("/api/logs", headers=H(BB_KEY))
    assert log.status_code in (200, 404)


def test_direct_calls_are_refused_outside_their_limits(server, monkeypatch):
    srv, c = server
    seen = _with_tools(srv, monkeypatch)
    url = "/api/tools/{}/call"
    assert c.post(url.format("midnight_getThawSchedule"), json={"arguments": {"address": ADDR}},
                  headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.post(url.format("bridgebot_kb_searchHybrid"), json={"arguments": {"query": "x"}}, headers=H(ZD_KEY)).status_code == 403
    assert c.post(url.format("no_such_tool"), json={}, headers=H(BB_KEY)).status_code == 404
    assert c.post(url.format("midnight_getThawSchedule"), json={"arguments": {"address": ADDR, "x": 1}},
                  headers=H(BB_KEY)).status_code == 422
    assert not seen


def test_a_caller_without_midnight_cannot_call_it(server, monkeypatch):
    srv, c = server
    seen = _with_tools(srv, monkeypatch)
    bb = access._callers["bridgebot"]
    monkeypatch.setitem(access._callers, "bridgebot", access.Caller(bb.caller_id, bb.key_sha256, bb.data_classes,
                                                                     bb.workspaces, frozenset({"gridscan", "bridgebot_kb"})))
    r = c.post("/api/tools/midnight_getThawSchedule/call", json={"arguments": {"address": ADDR}}, headers=H(BB_KEY))
    assert r.status_code == 403 and not seen


# --- chat ---------------------------------------------------------------------------------------

def _agent(loaded=("gridscan", "bridgebot_kb", "midnight")):
    from mars.agent import MarsAgent
    from tests.cardano_setup import cardano_config
    a = MarsAgent(config=cardano_config(anthropic_api_key="t"))
    for api_id in loaded:
        a.add_api(api_id, [{"name": f"{api_id}_x"}], object())
    return a


def test_gridscan_brings_the_redemption_schedule_along():
    a = _agent()
    assert a._with_companion_apis({"gridscan"}, None) == {"gridscan", "midnight"}
    assert a._with_companion_apis({"bridgebot_kb"}, None) == {"bridgebot_kb"}
    acc = access.Access("bridgebot", WS, frozenset({"org_faq"}), "public", frozenset({"gridscan", "bridgebot_kb"}))
    assert a._with_companion_apis({"gridscan"}, acc) == {"gridscan"}          # the caller may not use it
    assert _agent(("gridscan",))._with_companion_apis({"gridscan"}, None) == {"gridscan"}   # not loaded


def test_the_model_is_told_how_to_read_the_schedule():
    assert "1,000,000" in MIDNIGHT_INSTRUCTIONS and "no_redeemable_thaws" in MIDNIGHT_INSTRUCTIONS
