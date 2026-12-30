"""
Configuration for MARS (Multi API Router Service).

An agent is an AgentConfig plus one APIRegistration per API, usually read from a config file
(config_file.py). Nothing here is specific to one API: the Cardano setup lives in config/cardano.yaml.
"""
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class APIRegistration:
    """Configuration for a single API integration."""

    api_id: str                          # unique identifier; tool names are <api_id>_<operation>
    name: str = ""                       # human-readable name
    description: str = ""                # concise description for model routing
    enabled: bool = True

    # --- Connection ---
    base_url: str = ""                   # runtime API base URL
    openapi_url: str = ""                # remote OpenAPI spec URL (empty = skip remote)
    openapi_file: str = ""               # local OpenAPI spec file path (empty = skip local)

    # --- Authentication ---
    api_key: str = ""                    # API key value
    auth_header_name: str = ""           # header name, e.g. "x-project-id" or "X-API-Key"
    auth_header_value_prefix: str = ""   # e.g. "Bearer " — prepended to api_key; empty = raw key
    extra_headers: dict = field(default_factory=dict)  # fixed headers sent on every call (some APIs require them)

    # --- Limits ---
    max_requests_per_minute: int = 50
    request_timeout: int = 30
    max_tool_calls_per_turn: int = 5

    # --- Tool filtering ---
    approved_operations: Optional[list] = None   # explicit allow-list of operation IDs (None = all minus excluded)
    excluded_operations: list = field(default_factory=list)
    included_tags: Optional[list] = None

    # --- Health check (empty: any answer below 500 from the base URL means it is up) ---
    health_url: str = ""                 # full URL to GET
    health_path: str = ""                # path under base_url to GET
    auth_check: str = ""                 # an operation (no arguments) that /api/status?deep=true calls to check the key

    # --- How MARS uses this API (spec 001, step 3) ---
    instructions: str = ""               # prompt text added whenever this API is in play
    priority_operations: Optional[list] = None   # shortlist offered when several APIs are in play (None = all)
    companions: list = field(default_factory=list)   # APIs offered whenever this one is
    transforms: list = field(default_factory=list)   # named transforms of its results (built in, or from plug-ins)
    access: str = ""                     # an access policy: "" (callers' API list only) or "workspace_knowledge"
    key_by_tier: dict = field(default_factory=dict)  # per-caller key by tier ({"public": ..., "full": ...})

    # --- Set by the config file loader ---
    unavailable_reason: str = ""         # why this API can't load (e.g. a missing variable); it is then skipped


@dataclass
class AgentConfig:
    """Configuration for a MARS agent."""

    # --- Identity (from the config file's agent.name; shown by /api/status) ---
    agent_name: str = ""

    # --- LLM ---
    anthropic_api_key: str = ""
    model: str = "claude-sonnet-5-5"  # claude-sonnet-4-5-20250929 was retired on 2026-11-30
    max_tokens: int = 4096
    temperature: float = 0.1  # Low for factual API data

    # --- Old environment setup (used only when api_registrations is empty; deprecated) ---
    gridscan_api_key: str = ""
    gridscan_base_url: str = "https://ada.api.gridscan.io"
    openapi_spec_url: str = "https://ada.api.gridscan.io/api/openapi.json"

    # --- Rate limiting (defaults; each APIRegistration can override) ---
    max_requests_per_minute: int = 50
    request_timeout: int = 30

    # --- Context / Memory ---
    max_context_messages: int = 20   # messages kept per session
    session_ttl_seconds: int = 3600  # forget a session idle this long (0 = never)
    max_sessions: int = 1000         # most sessions kept; the least recently active go first (0 = no limit)
    max_call_log_entries: int = 10_000  # recent API calls kept for the log; analytics count every call
    max_tool_calls_per_turn: int = 10  # model steps per question

    # --- Behaviour ---
    system_prompt: str = ""          # empty: DEFAULT_INSTRUCTIONS
    raw_json_passthrough: bool = True  # let the model show raw JSON

    # --- Old environment setup: Gridscan endpoint filtering ---
    excluded_endpoints: list = field(default_factory=lambda: [
        "public_signup_api_signup_post",  # write endpoint
    ])
    included_tags: Optional[list] = None  # None = all tags

    # --- APIs and plug-ins ---
    # The APIs (APIRegistration). Empty: the Cardano setup is built from the old environment
    # variables (deprecated; see config_file.legacy_config).
    api_registrations: list = field(default_factory=list)
    plugins: list = field(default_factory=list)  # [name] or [{name: options}], e.g. ["cardano"]
    routing_mode: str = "auto"  # "auto", "gridscan_only", "bridgebot_kb_only", "both" (until step 4)



# The agent's instructions when the config gives none.
DEFAULT_INSTRUCTIONS = """You answer questions by calling the API tools you are given.

RULES:
1. Always use the tools to fetch real data. Never make data up.
2. You can chain several tool calls in one turn: look something up, then use what it returned.
3. Never invent, guess or complete an identifier. Only use values the user gave, that are listed under
   Current Session Context, or that an API call returned.
4. When the user asks for raw data or JSON, include the complete response in a code block.
5. If an API call returns an error, say what happened plainly.
6. Keep answers concise. When unsure which tool fits, say what you can look up and ask.
"""


# Routing between the Cardano chain API and the knowledge base (replaced by general routing in step 4).
ROUTING_PREAMBLE = """You are a Cardano intelligence assistant with access to two complementary APIs:

1. **Gridscan API** — Live Cardano blockchain data: transactions, blocks, addresses, staking,
   governance, assets, and network statistics. Use for any question about actual on-chain state.

2. **Cardano Knowledge Base** — Technical documentation, CIPs, protocol specifications,
   developer guides, and ecosystem knowledge. Use for explanations, "how does X work", or CIP details.

You must determine which API(s) to consult for each request:
- Blockchain data questions → Gridscan only
- Technical/conceptual questions → Knowledge Base only
- Questions needing both data and explanation → Both APIs
- Follow-up questions → Use session context, fetch more if needed

When both APIs are used, combine their information into one coherent response.
"""
