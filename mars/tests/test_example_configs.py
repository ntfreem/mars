"""Spec 001, step 5: the bundled example configs load and route as documented (no network, no model)."""
import asyncio
import re

import pytest

from mars import AgentConfig, MarsAgent
from mars.config_file import load_config

WEATHER = "config/weather.yaml"


@pytest.fixture
def weather():
    a = MarsAgent(config=load_config(WEATHER, base=AgentConfig(anthropic_api_key="t")))
    asyncio.run(a.initialize())          # the OpenAPI descriptions are local files
    yield a
    asyncio.run(a.close())


def test_the_weather_config_needs_no_keys_and_loads_every_api(weather):
    assert weather.config.agent_name == "Weather assistant" and weather.plugins == []
    assert weather.tool_names == ["places_searchPlaces", "forecast_getForecast", "history_getHistoricalWeather",
                                  "air_getAirQuality"]
    assert weather.registry.unavailable == {}
    assert "places_searchPlaces" in weather.config.system_prompt


def test_places_comes_along_and_is_never_routed_to_alone(weather):
    assert weather._candidates() == ["forecast", "history", "air"]
    assert weather._with_companion_apis({"history"}, None) == {"history", "places"}


@pytest.mark.parametrize("question,expected", [
    ("Will it rain in Cork tomorrow?", {"forecast"}),
    ("When is sunset in Reykjavik?", {"forecast"}),
    ("How hot was Madrid in summer 2003?", {"history"}),
    ("Was last winter wet in Bergen?", {"history"}),
    ("Pollen count in Vienna?", {"air"}),
    ("What's the weather and the air quality in Lyon?", {"forecast", "air"}),   # routing.together
])
def test_weather_questions_route_without_a_model_call(weather, monkeypatch, question, expected):
    async def model(*a, **k):
        raise AssertionError("no model call expected")
    monkeypatch.setattr(weather, "_choose_with_model", model)
    assert asyncio.run(weather._route_request(question, "s")) == expected


@pytest.mark.parametrize("question", ["What's the weather in Oslo?", "Is this week warmer than in 2010?"])
def test_unclear_weather_questions_go_to_the_model(weather, monkeypatch, question):
    asked = []

    async def model(msg, sid, candidates):
        asked.append(candidates)
        return {"forecast"}
    monkeypatch.setattr(weather, "_choose_with_model", model)
    assert asyncio.run(weather._route_request(question, "s")) == {"forecast"} and asked


def test_weather_tools_take_coordinates_and_the_documented_options(weather):
    schema = weather._tool_map["history_getHistoricalWeather"]["input_schema"]
    assert set(schema["required"]) == {"latitude", "longitude", "start_date", "end_date"}
    assert {"daily", "hourly", "timezone", "temperature_unit"} <= set(schema["properties"])


def test_both_example_configs_have_valid_patterns():
    for path, env in ((WEATHER, {}), ("config/cardano.yaml", {"GRIDSCAN_API_KEY": "k", "BRIDGEBOT_KB_URL": "http://kb"})):
        cfg = load_config(path, env=env)
        for reg in cfg.api_registrations:
            for p in reg.match + reg.weak_match:
                re.compile(p)
