# MARS (Multi API Router Service), formerly the Gridscan agent.
#
# A pip-installable module that gives an AI model (Anthropic Claude) tool-calling access to any set
# of APIs with an OpenAPI description, listed in a config file (config/cardano.yaml is the Cardano
# setup). Domain logic, such as Cardano identifiers, comes from plug-ins (mars.plugins).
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
