# MARS (Multi API Router Service), formerly the Gridscan agent.
#
# A standalone, pip-installable module that gives an AI model
# (Anthropic Claude) tool-calling access to Cardano blockchain data
# (Gridscan API) and Cardano technical knowledge (Cardano KB API).
#
# V2 adds intelligent dual-API retrieval, dynamic cross-API context
# engineering, and combined evidence-based responses.
#
# Quick start:
#   from mars import MarsAgent
#   agent = MarsAgent(anthropic_api_key="sk-...", gridscan_api_key="...")
#   reply = await agent.chat("session-1", "Show me the latest block")

from mars.agent import MarsAgent
from mars.config import AgentConfig, APIRegistration
from mars.context import ConversationContext
from mars.api_client import ApiClient
from mars.registry import APIRegistry
from mars.spec_loader import (
    load_openapi_spec,
    load_openapi_spec_file,
    build_tool_definitions,
    resolve_refs,
)

__all__ = [
    "MarsAgent",
    "AgentConfig",
    "APIRegistration",
    "ConversationContext",
    "ApiClient",
    "APIRegistry",
    "load_openapi_spec",
    "load_openapi_spec_file",
    "build_tool_definitions",
    "resolve_refs",
]

__version__ = "2.0.0"
