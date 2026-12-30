"""Spec 001, step 4: routing across any number of APIs, with use_more_apis.

Made-up APIs only: tickets (with a shortlist and a companion, customers), docs and billing. The model is
always a stub: nothing here calls Anthropic.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

import mars.agent as agent_mod
from mars import AgentConfig, MarsAgent, access
from mars.agent import LOAD_MORE_TOOLS, USE_MORE_APIS
from mars.config_file import legacy_config, load_config

CONFIG = """
agent:
  routing:
    together:
      - apis: [tickets, docs]
        match: ['explain\\s+ticket']
apis:
  - id: tickets
    name: Helpdesk
    description: Support tickets and their history.
    base_url: http://t
    openapi: https://t/openapi.json
    match: ['\\bT-\\d+\\b', 'open tickets']
    priority_operations: [getTicket]
    companions: [customers]
  - {id: customers, name: Customers, base_url: http://c, openapi: https://c/openapi.json}
  - id: docs
    name: Handbook
    description: How the product works.
    base_url: http://d
    openapi: https://d/openapi.json
    match: ['how\\s+do\\s+i\\b']
    weak_match: ['what\\s+is\\s+the\\s+\\w+']
  - {id: billing, name: Billing, description: Invoices., base_url: http://b, openapi: https://b/openapi.json}
"""


def _tool(api_id, op):
    return {"name": f"{api_id}_{op}", "description": op, "_operation_id": op, "_api_id": api_id, "_path": "/x",
            "_method": "GET", "_params_map": {}, "input_schema": {"type": "object", "properties": {}}}


class Client:
    def __init__(self):
        self.calls = []
        self.call_log = []

    async def call_tool(self, tool_def, arguments):
        self.calls.append(tool_def["name"])
        return {"success": True, "status_code": 200, "data": {"ok": True}, "endpoint": tool_def["name"],
                "duration_ms": 1}

    async def close(self):
        pass


TOOLS = {"tickets": ["getTicket", "listTickets"], "customers": ["getCustomer"], "docs": ["search"],
         "billing": ["getInvoice"]}


def _agent(tmp_path, config=CONFIG, apis=TOOLS):
    p = tmp_path / "mars.yaml"
    p.write_text(config)
    a = MarsAgent(config=load_config(p, base=AgentConfig(anthropic_api_key="t")))
    clients = {}
    for api_id, ops in apis.items():
        clients[api_id] = Client()
        a.add_api(api_id, [_tool(api_id, op) for op in ops], clients[api_id])
    return a, clients


def _no_model(a, monkeypatch):
    async def model(*args, **kw):
        raise AssertionError("no model call expected")
    monkeypatch.setattr(a, "_choose_with_model", model)


def _route(a, msg, sid="s"):
    return asyncio.run(a._route_request(msg, sid))


# --- choosing ---------------------------------------------------------------------------------------------

def test_one_api_needs_no_routing_call(tmp_path, monkeypatch):
    a, _ = _agent(tmp_path, apis={"docs": ["search"]})
    _no_model(a, monkeypatch)
    assert _route(a, "anything at all") == {"docs"}


def test_companions_are_not_routed_to_they_come_along(tmp_path):
    a, _ = _agent(tmp_path)
    assert a._candidates() == ["tickets", "docs", "billing"]
    assert a._with_companion_apis({"tickets"}, None) == {"tickets", "customers"}


def test_fixed_mode_uses_the_listed_apis(tmp_path, monkeypatch):
    a, _ = _agent(tmp_path, CONFIG.replace("  routing:\n", "  routing:\n    mode: fixed\n    apis: [billing]\n"))
    _no_model(a, monkeypatch)
    assert a.config.routing_mode == "fixed" and _route(a, "how do I reset T-12?") == {"billing"}


@pytest.mark.parametrize("msg,expected", [
    ("show me T-123", {"tickets"}),
    ("list the open tickets", {"tickets"}),
    ("how do I export a report?", {"docs"}),
    ("explain ticket T-9 please", {"tickets", "docs"}),          # routing.together
])
def test_patterns_route_without_a_model_call(tmp_path, monkeypatch, msg, expected):
    a, _ = _agent(tmp_path)
    _no_model(a, monkeypatch)
    assert _route(a, msg) == expected


@pytest.mark.parametrize("msg", [
    "how do I close T-5?",                 # two APIs match: not clear-cut
    "show T-5; what is the SLA?",          # docs' weak match, outside the tickets match
    "what is the refund policy?",          # a weak match alone never decides
    "hello",                               # nothing matches
])
def test_unclear_questions_go_to_the_model(tmp_path, monkeypatch, msg):
    a, _ = _agent(tmp_path)
    asked = []

    async def model(m, sid, candidates):
        asked.append(candidates)
        return {"billing"}
    monkeypatch.setattr(a, "_choose_with_model", model)
    assert _route(a, msg) == {"billing"} and asked == [["tickets", "docs", "billing"]]


def test_a_follow_up_reuses_the_last_answers_apis(tmp_path, monkeypatch):
    a, _ = _agent(tmp_path)
    _no_model(a, monkeypatch)
    a._context.add_user_message("s", "first")
    a._context.get_memory("s").last_apis = ["billing", "docs"]
    assert _route(a, "and what about last month?") == {"billing", "docs"}


def _model_answers(monkeypatch, text=None, error=None):
    seen = {}

    async def acompletion(**params):
        seen.update(params)
        if error:
            raise error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    return seen


def test_the_model_sees_each_apis_id_name_and_description_and_unknown_ids_are_dropped(tmp_path, monkeypatch):
    a, _ = _agent(tmp_path)
    seen = _model_answers(monkeypatch, 'Sure: ["billing", "payroll", "customers"]')
    assert _route(a, "hello") == {"billing"}
    prompt = seen["messages"][0]["content"]
    assert "- billing: Billing — Invoices." in prompt and "- tickets: Helpdesk — Support tickets" in prompt
    assert "customers" not in prompt                         # a companion isn't offered on its own
    assert seen["messages"][1]["content"] == "hello"


@pytest.mark.parametrize("answer,error", [("[]", None), ("no idea", None), (None, RuntimeError("down"))])
def test_an_empty_or_failed_model_answer_means_every_api(tmp_path, monkeypatch, answer, error):
    a, _ = _agent(tmp_path)
    _model_answers(monkeypatch, answer, error)
    assert _route(a, "hello") == {"tickets", "docs", "billing"}


def test_old_routing_mode_values_become_fixed_lists():
    for old, apis in (("gridscan_only", ["gridscan"]), ("cardano_kb_only", ["bridgebot_kb"]),
                      ("both", ["gridscan", "bridgebot_kb"])):
        cfg = legacy_config(AgentConfig(routing_mode=old))
        assert (cfg.routing_mode, cfg.routing_apis) == ("fixed", apis)
    assert legacy_config(AgentConfig()).routing_mode == "auto"


def test_the_cardano_config_keeps_its_routing_patterns():
    from tests.cardano_setup import registration
    from mars.config_file import BUNDLED_CARDANO
    assert len(registration("gridscan").match) == 15 and len(registration("bridgebot_kb").match) == 6
    assert registration("bridgebot_kb").weak_match == ["what\\s+is\\s+the\\s+\\w+"]
    cfg = load_config(BUNDLED_CARDANO, env={"GRIDSCAN_API_KEY": "k", "BRIDGEBOT_KB_URL": "http://kb"})
    assert cfg.routing_together[0]["apis"] == ["gridscan", "bridgebot_kb"] and len(cfg.routing_together[0]["match"]) == 4


# --- answering: shortlists, load_more_tools, use_more_apis ---------------------------------------------------

def _reply(text=None, tool=None, args="{}", call_id="c"):
    calls = [SimpleNamespace(id=call_id, function=SimpleNamespace(name=tool, arguments=args))] if tool else None
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls, content=text or ""))],
                           usage=None)


def _chat(a, monkeypatch, msg, script):
    seen = []

    async def acompletion(**params):
        seen.append(params)
        return script[len(seen) - 1]
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    return asyncio.run(a.chat("s", msg)), [{t["function"]["name"]: t for t in p["tools"]} for p in seen], seen


def test_use_more_apis_adds_an_api_once(tmp_path, monkeypatch):
    a, clients = _agent(tmp_path)
    result, tools, seen = _chat(a, monkeypatch, "show me T-7", [
        _reply(tool=USE_MORE_APIS, args=json.dumps({"apis": ["billing"]}), call_id="c1"),
        _reply(tool="billing_getInvoice", call_id="c2"),
        _reply("done"),
    ])
    first = tools[0]
    assert {"tickets_getTicket", "tickets_listTickets", "customers_getCustomer"} <= set(first)
    assert "billing_getInvoice" not in first and LOAD_MORE_TOOLS not in first        # one API: no shortlist
    offered = first[USE_MORE_APIS]["function"]
    assert offered["parameters"]["properties"]["apis"]["items"]["enum"] == ["docs", "billing"]
    assert "- billing: Billing (Invoices.)" in offered["description"]
    assert "billing_getInvoice" in tools[1] and USE_MORE_APIS not in tools[1]          # added; once only
    assert "Billing" in seen[1]["messages"][0]["content"]                              # the prompt lists it now
    assert clients["billing"].calls == ["billing_getInvoice"]
    assert result["apis_used"] == ["billing"] and [c["tool"] for c in result["tool_calls"]] == ["billing_getInvoice"]
    assert a._context.get_memory("s").last_apis == ["billing"]


def test_use_more_apis_ignores_apis_it_did_not_offer(tmp_path, monkeypatch):
    a, _ = _agent(tmp_path)
    result, tools, seen = _chat(a, monkeypatch, "show me T-7", [
        _reply(tool=USE_MORE_APIS, args=json.dumps({"apis": ["tickets", "payroll"]})),
        _reply("done"),
    ])
    assert "No API added" in seen[1]["messages"][-1]["content"] and USE_MORE_APIS in tools[1]


def test_several_apis_start_with_shortlists_and_load_more_tools_opens_the_rest(tmp_path, monkeypatch):
    a, clients = _agent(tmp_path)
    result, tools, _ = _chat(a, monkeypatch, "explain ticket T-1", [
        _reply(tool=LOAD_MORE_TOOLS, args=json.dumps({"api": "tickets"})),
        _reply(tool="tickets_listTickets"),
        _reply("done"),
    ])
    first = tools[0]
    assert "tickets_getTicket" in first and "tickets_listTickets" not in first and "docs_search" in first
    assert first[LOAD_MORE_TOOLS]["function"]["parameters"]["properties"]["api"]["enum"] == ["tickets"]
    assert "tickets_listTickets" in tools[1] and clients["tickets"].calls == ["tickets_listTickets"]


def test_a_companion_call_counts_as_its_api_for_follow_ups(tmp_path, monkeypatch):
    a, _ = _agent(tmp_path)
    _chat(a, monkeypatch, "show me T-7", [_reply(tool="customers_getCustomer"), _reply("done")])
    assert a._context.get_memory("s").last_apis == ["tickets"]
    assert a.get_session_memory("s")["last_api_consulted"] == "tickets"


# --- access -----------------------------------------------------------------------------------------------

def test_a_caller_limited_to_one_api_cannot_reach_another(tmp_path, monkeypatch):
    a, clients = _agent(tmp_path)
    acc = access.Access("app", "", frozenset(), "public", frozenset({"tickets"}))
    token = access.current.set(acc)
    try:
        assert a._candidates(acc) == ["tickets"]
        assert _route(a, "how do I export a report?") == {"tickets"}            # docs matched, but not allowed
        result, tools, _ = _chat(a, monkeypatch, "how do I export a report?", [
            _reply(tool="docs_search"), _reply("done")])
    finally:
        access.current.reset(token)
    assert set(tools[0]) == {"tickets_getTicket", "tickets_listTickets"}          # no companion, no use_more_apis
    assert clients["docs"].calls == [] and result["tool_calls"][0]["success"] is False
    assert a._context.get_memory("s").last_apis == []


def test_a_tool_of_an_api_not_in_play_is_refused_until_use_more_apis(tmp_path, monkeypatch):
    a, clients = _agent(tmp_path)
    result, _, seen = _chat(a, monkeypatch, "show me T-7", [
        _reply(tool="billing_getInvoice", call_id="c1"),
        _reply(tool="tickets_listTickets", call_id="c2"),     # its API is in play: runs (not shortlisted anyway)
        _reply("done"),
    ])
    assert clients["billing"].calls == [] and clients["tickets"].calls == ["tickets_listTickets"]
    assert f"Call {USE_MORE_APIS} first" in seen[1]["messages"][-1]["content"]


def test_execute_tool_refuses_an_api_the_caller_may_not_use(tmp_path):
    a, clients = _agent(tmp_path)
    token = access.current.set(access.Access("app", "", frozenset(), "public", frozenset({"tickets"})))
    try:
        _, payload, call = asyncio.run(a._execute_tool("billing_getInvoice", {}))
    finally:
        access.current.reset(token)
    assert call["status_code"] == 403 and not call["success"] and clients["billing"].calls == []
