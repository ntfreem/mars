"""Regression tests for the fixes made to the V2 agent after review.

1. "What is the latest block?" and similar data questions went to both APIs (the KB pattern
   "what is the X" matched them), so the model got only the small priority tool subset.
2. In combined mode the prompt promised more tools on request but nothing provided them; the
   load_more_tools tool now does.
3. The circuit breaker counted 4xx (a mistyped hash) as the API failing, so a few bad lookups
   blocked every session; and half-open let every request through, not one probe.
4. An API that failed to load still turned on multi-API mode and was routed to with no tools. Since spec 001
   there is one path for any number of APIs: a failed API is reported and the others still work.
5. The KB was registered with no base URL when CARDANO_KB_BASE_URL was missing.
6. A turn that used both APIs never recorded both for follow-ups.
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import mars.agent as agent_mod
from mars.agent import MarsAgent, LOAD_MORE_TOOLS
from mars.api_client import CircuitBreaker, ApiClient
from mars.config import AgentConfig
from tests.cardano_setup import default_bridgebot_kb_registration, default_gridscan_registration
from mars.registry import APIEntry, APIRegistry

STAKE = "stake1" + "u" * 53


def _tool(api_id, op_id, path):
    return {
        "name": f"{api_id}_{op_id}", "description": op_id, "_operation_id": op_id, "_api_id": api_id,
        "_path": path, "_method": "GET", "_params_map": {}, "_tags": [api_id],
        "input_schema": {"type": "object", "properties": {}, "required": []},
    }


class FakeClient:
    def __init__(self, api_id, data):
        self.api_id, self.data, self.calls = api_id, data, []
        self.call_log = []

    async def call_tool(self, tool_def, arguments):
        self.calls.append(tool_def["name"])
        return {"success": True, "status_code": 200, "data": self.data, "endpoint": f"GET {tool_def['_path']}",
                "duration_ms": 1}

    async def close(self):
        pass


def _v2_agent(routing_mode="auto"):
    agent = MarsAgent(config=AgentConfig(anthropic_api_key="test", gridscan_api_key="test",
                                             routing_mode=routing_mode))
    tools = {
        "gridscan": [_tool("gridscan", "block_latest_api_blocks_latest_get", "/api/blocks/latest"),
                     _tool("gridscan", "pool_delegators_api_pools__pool_id__delegators_get", "/api/pools/x/delegators")],
        "bridgebot_kb": [_tool("bridgebot_kb", "searchHybrid", "/v1/search/hybrid")],
    }
    regs = {"gridscan": default_gridscan_registration(), "bridgebot_kb": default_bridgebot_kb_registration()}
    clients = {"gridscan": FakeClient("gridscan", {"height": 1}), "bridgebot_kb": FakeClient("bridgebot_kb", {"results": []})}
    for api_id, reg in regs.items():
        entry = APIEntry(reg)
        entry.tools = tools[api_id]
        entry.tool_map = {t["name"]: t for t in tools[api_id]}
        entry.client = clients[api_id]
        agent._registry._apis[api_id] = entry
        for t in tools[api_id]:
            agent._registry._global_tool_map[t["name"]] = (api_id, t)
    agent._tools = tools["gridscan"] + tools["bridgebot_kb"]
    agent._tool_map = {t["name"]: t for t in agent._tools}
    agent._initialized = True
    return agent, clients


def _reply(text=None, tool=None, args="{}", call_id="c1"):
    calls = [SimpleNamespace(id=call_id, function=SimpleNamespace(name=tool, arguments=args))] if tool else None
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls, content=text or ""))],
                           usage=None)


# ---- 1. Routing ----

@pytest.mark.parametrize("question", [
    "What is the latest block?",
    "What is the current epoch?",
    f"What is the balance of {STAKE}?",
])
async def test_data_questions_route_to_gridscan_without_a_model_call(question):
    agent, _ = _v2_agent()

    async def no_llm(*a, **k):
        raise AssertionError("classifier should not be needed")
    agent._choose_with_model = no_llm
    assert await agent._route_request(question, "s") == {"gridscan"}


async def test_concept_question_with_the_still_routes_to_kb():
    # Since D1 a weak "what is the X" match is decided by the classifier, not deterministically.
    agent, _ = _v2_agent()

    async def llm(*a, **k):
        return {"bridgebot_kb"}
    agent._choose_with_model = llm
    assert await agent._route_request("What is the eUTXO model?", "s") == {"bridgebot_kb"}


# ---- 2 and 6. load_more_tools; "both" remembered ----

def test_combined_mode_can_load_the_full_tool_set(monkeypatch):
    agent, clients = _v2_agent(routing_mode="both")
    seen_tools = []
    script = [
        _reply(tool=LOAD_MORE_TOOLS, args=json.dumps({"api": "gridscan"}), call_id="c1"),
        _reply(tool="gridscan_pool_delegators_api_pools__pool_id__delegators_get", call_id="c2"),
        _reply(tool="bridgebot_kb_searchHybrid", call_id="c3"),
        _reply("done"),
    ]

    async def acompletion(**params):
        seen_tools.append({t["function"]["name"] for t in params["tools"]})
        return script[len(seen_tools) - 1]
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)

    result = asyncio.run(agent.chat("s", "show pool delegators and explain delegation"))
    delegators = "gridscan_pool_delegators_api_pools__pool_id__delegators_get"
    assert LOAD_MORE_TOOLS in seen_tools[0] and delegators not in seen_tools[0]   # priority subset
    assert delegators in seen_tools[1]                                          # loaded on request
    assert clients["gridscan"].calls == [delegators]
    assert [c["tool"] for c in result["tool_calls"]] == [delegators, "bridgebot_kb_searchHybrid"]  # meta tool not reported
    assert result["apis_used"] == ["bridgebot_kb", "gridscan"]
    assert agent.get_session_memory("s")["last_api_consulted"] == "bridgebot_kb, gridscan"


# ---- 3. Circuit breaker ----

def _client_answering(status):
    client = ApiClient(base_url="http://api.test", api_key="k", circuit_breaker_threshold=3,
                               circuit_breaker_cooldown=60)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(status, json={})))
    return client


TOOL = _tool("gridscan", "tx_info", "/api/txs/abc")


@pytest.mark.parametrize("status", [400, 404, 422])
async def test_client_errors_do_not_open_the_breaker(status):
    client = _client_answering(status)
    for _ in range(10):
        await client.call_tool(TOOL, {})
    assert client.circuit_breaker.state == "closed"
    await client.close()


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_server_errors_open_the_breaker(status):
    client = _client_answering(status)
    for _ in range(3):
        await client.call_tool(TOOL, {})
    assert client.circuit_breaker.state == "open"
    await client.close()


async def test_half_open_lets_one_probe_through():
    cb = CircuitBreaker(threshold=1, cooldown_seconds=0.05)
    await cb.record_failure()
    await asyncio.sleep(0.06)
    allowed = await asyncio.gather(*(cb.allow_request() for _ in range(5)))
    assert allowed.count(True) == 1
    await cb.record_success()
    assert await cb.allow_request()


# ---- 4. An API that failed to load ----

async def test_a_failed_api_is_reported_and_the_others_still_work(tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"openapi": "3.0.0", "paths": {"/v1/ping": {"get": {"operationId": "ping"}}}}))
    regs = [default_gridscan_registration(), default_bridgebot_kb_registration()]
    regs[0].openapi_url, regs[0].openapi_file = "", str(tmp_path / "missing.json")   # can't load
    regs[1].openapi_file, regs[1].base_url, regs[1].approved_operations = str(good), "http://kb", None
    agent = MarsAgent(config=AgentConfig(anthropic_api_key="t", api_registrations=regs))
    await agent.initialize()
    assert agent.tool_names == ["bridgebot_kb_ping"]
    assert agent.registry.get_api("gridscan").healthy is False and not agent.registry.get_tools("gridscan")
    assert await agent._route_request("show me the latest block", "s") == {"bridgebot_kb"}
    await agent.close()


def test_a_single_api_reports_itself_as_the_api_used(monkeypatch):
    agent = MarsAgent(config=AgentConfig(anthropic_api_key="test"))
    gs = FakeClient("gridscan", {"height": 1})
    agent.add_api("gridscan", [_tool("gridscan", "block_latest_api_blocks_latest_get", "/api/blocks/latest")], gs)
    tool = agent.tool_names[0]
    script = [_reply(tool=tool), _reply("done")]

    async def acompletion(**params):
        return script.pop(0)
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    result = asyncio.run(agent.chat("s", "latest block"))
    assert result["apis_used"] == ["gridscan"]


# ---- Found in live verification ----

def test_routing_classifier_leaves_room_for_thinking(monkeypatch):
    """Claude 5.x always thinks first; with max_tokens=20 the answer never fit (content None)."""
    agent, _ = _v2_agent()
    seen = {}

    async def acompletion(**params):
        seen.update(params)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='["bridgebot_kb"]'))])
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    got = asyncio.run(agent._choose_with_model("Tell me about governance", "s", ["gridscan", "bridgebot_kb"]))
    assert got == {"bridgebot_kb"}
    assert seen["max_tokens"] >= 1024


def test_combined_mode_note_names_no_tool_that_does_not_exist():
    """The note's example "pool delegators" led the model to invent a tool Gridscan doesn't have."""
    agent, _ = _v2_agent()
    prompt = agent._build_system_prompt("s", {"gridscan", "bridgebot_kb"}, priority_mode=True)
    assert LOAD_MORE_TOOLS in prompt and "delegators" not in prompt


def test_kb_instructions_cover_an_unavailable_knowledge_base():
    from tests.cardano_setup import KB_INSTRUCTIONS as ins
    agent, _ = _v2_agent()
    prompt = agent._build_system_prompt("s", {"bridgebot_kb"})
    assert ins in prompt
    for phrase in ("could not be reached", "not supported by retrieved documentation",
                   "Never cite a document title", "avoid definitive claims", "which part is unavailable"):
        assert phrase in ins


def _no_classifier(agent, monkeypatch):
    async def classify(msg, session_id, candidates):
        raise AssertionError(f"classifier called for {msg!r}")
    monkeypatch.setattr(agent, "_choose_with_model", classify)


@pytest.mark.parametrize("msg,expected", [
    ("What is the latest block?", {"gridscan"}),
    ("What is the current Cardano epoch?", {"gridscan"}),
    ("What is CIP-30?", {"bridgebot_kb"}),
    ("How does staking work?", {"bridgebot_kb"}),
])
def test_deterministic_routes_after_precutover_fix(msg, expected, monkeypatch):
    agent, _ = _v2_agent()
    _no_classifier(agent, monkeypatch)
    assert asyncio.run(agent._route_request(msg, "s")) == expected


@pytest.mark.parametrize("msg", [
    "What is the current ADA price?",
    "What is the ADA price?",
    "What is the price of ADA in USD?",
    "What is the current treasury balance?",
    "How much ADA is in the Cardano treasury right now?",
    "What is the current circulating supply?",
    "What is the total stake right now?",
    "What is the current DRep voting threshold?",
    "What are the current protocol parameters?",
])
def test_live_network_figures_route_to_gridscan(msg, monkeypatch):
    """Endpoint verification D1: these went to the KB only, so the Gridscan tools were never offered."""
    agent, _ = _v2_agent()
    _no_classifier(agent, monkeypatch)
    assert asyncio.run(agent._route_request(msg, "s")) == {"gridscan"}


@pytest.mark.parametrize("msg", ["What is the eUTXO model?", "What is the Ouroboros protocol?"])
def test_weak_concept_match_alone_goes_to_the_classifier(msg, monkeypatch):
    agent, _ = _v2_agent()
    asked = []

    async def classify(m, session_id, candidates):
        asked.append(m)
        return {"bridgebot_kb"}
    monkeypatch.setattr(agent, "_choose_with_model", classify)
    assert asyncio.run(agent._route_request(msg, "s")) == {"bridgebot_kb"} and asked == [msg]


@pytest.mark.parametrize("msg", [
    "How does the treasury work and what is the current treasury balance?",
    "What is the ADA price and how does staking work?",
])
def test_concept_plus_live_figure_is_ambiguous(msg, monkeypatch):
    agent, _ = _v2_agent()
    asked = []

    async def classify(m, session_id, candidates):
        asked.append(m)
        return {"gridscan", "bridgebot_kb"}
    monkeypatch.setattr(agent, "_choose_with_model", classify)
    assert asyncio.run(agent._route_request(msg, "s")) == {"gridscan", "bridgebot_kb"} and asked


def test_concept_clause_next_to_a_data_request_is_not_routed_to_one_api(monkeypatch):
    """Live verification: 'What is the NIGHT token and what is the current Cardano epoch?' went KB-only."""
    agent, _ = _v2_agent()
    asked = []

    async def classify(msg, session_id, candidates):
        asked.append(msg)
        return {"gridscan", "bridgebot_kb"}
    monkeypatch.setattr(agent, "_choose_with_model", classify)
    got = asyncio.run(agent._route_request("What is the NIGHT token and what is the current Cardano epoch?", "s"))
    assert asked and got == {"gridscan", "bridgebot_kb"}


def test_kb_instructions_cover_time_sensitive_documentation():
    from tests.cardano_setup import KB_INSTRUCTIONS as ins
    assert "not as verified current facts" in ins and "deadlines" in ins


# ---- 5. KB without a base URL ----

def test_kb_without_base_url_is_not_registered(monkeypatch):
    monkeypatch.setenv("CARDANO_KB_API_ENABLED", "true")
    monkeypatch.setenv("CARDANO_KB_API_KEY", "ckb_x_y")
    monkeypatch.delenv("CARDANO_KB_BASE_URL", raising=False)
    from mars.config_file import legacy_config
    regs = legacy_config(AgentConfig()).api_registrations
    kb = next(r for r in regs if r.api_id == "bridgebot_kb")
    assert kb.unavailable_reason == "not configured: BRIDGEBOT_KB_URL not set"     # skipped, and says why
