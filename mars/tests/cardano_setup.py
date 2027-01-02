"""The Cardano setup for tests, read from config/cardano.yaml (spec 001, step 3: it is no longer in code).

The registrations are as the config builds them with test values for its variables. The knowledge base
gets no base URL, as the old built-in registration had none: tests set the one they use.
"""
from dataclasses import replace
from pathlib import Path

from mars.config_file import load_config

CARDANO = Path(__file__).resolve().parents[1] / "config" / "cardano.yaml"
_ENV = {"GRIDSCAN_API_KEY": "test-gs-key", "BRIDGEBOT_KB_URL": "http://kb.invalid"}


def _load(env=None):
    return load_config(CARDANO, env={**_ENV, **(env or {})})


_CFG = _load()
_REGS = {r.api_id: r for r in _CFG.api_registrations}


def registration(api_id: str):
    reg = replace(_REGS[api_id], unavailable_reason="")
    for name in ("companions", "transforms", "excluded_operations", "extra_headers", "key_by_tier"):
        setattr(reg, name, type(getattr(reg, name))(getattr(reg, name)))
    if api_id == "bridgebot_kb":
        reg.base_url = ""
    return reg


def default_gridscan_registration():
    return registration("gridscan")


def default_bridgebot_kb_registration():
    return registration("bridgebot_kb")


def default_midnight_registration():
    return registration("midnight")


SYSTEM_PROMPT = _CFG.system_prompt
KB_INSTRUCTIONS = _REGS["bridgebot_kb"].instructions
MIDNIGHT_INSTRUCTIONS = _REGS["midnight"].instructions
GRIDSCAN_PRIORITY_OPERATIONS = frozenset(_REGS["gridscan"].priority_operations)
KB_PRIORITY_OPERATIONS = frozenset(_REGS["bridgebot_kb"].priority_operations)
# The knowledge base's operations that are neither offered to the model nor excluded: MARS doesn't use them.
KB_INTERNAL_OPERATIONS = frozenset({"health", "readiness", "version", "getStats", "getCoverage", "getQuality"})
KB_EXCLUDED_OPERATIONS = frozenset(_REGS["bridgebot_kb"].excluded_operations)
PLUGINS = list(_CFG.plugins)


def cardano_config(**fields):
    """An AgentConfig with the Cardano setup (plug-in, instructions and APIs) and test values."""
    cfg = _load()
    for k, v in fields.items():
        setattr(cfg, k, v)
    return cfg


def cardano_context(**kw):
    """A ConversationContext with the cardano plug-in's memory, as the Cardano config makes it."""
    from mars.context import ConversationContext
    from mars.plugins.cardano import CardanoPlugin
    return ConversationContext(plugins=[CardanoPlugin()], **kw)


def cardano_memory(ctx, session_id):
    """The cardano plug-in's memory for a session."""
    return ctx.get_memory(session_id).plugins["cardano"]
