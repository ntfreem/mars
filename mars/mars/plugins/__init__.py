"""Plug-ins: domain logic MARS calls at fixed points (spec 001, section 5).

A plug-in is switched on in the config file's ``agent.plugins`` (``[cardano]``, or ``[{cardano: {option:
value}}]``). Without plug-ins MARS runs nothing domain-specific: it routes, calls APIs and keeps session
history. Each hook below does nothing by default; a plug-in overrides the ones it needs.
"""
from __future__ import annotations

import importlib
from typing import Any, Optional

# Plug-ins MARS knows: name -> "module:Class". Imported only when switched on.
PLUGINS = {"cardano": "mars.plugins.cardano:CardanoPlugin"}

# Transforms MARS provides for any API (handled in the agent, not by a plug-in).
BUILTIN_TRANSFORMS = frozenset({"evidence"})


class Plugin:
    name = ""
    options: frozenset = frozenset()        # option names the plug-in accepts
    transforms: dict = {}                   # transform name -> function(data) -> data (a copy; never in place)

    def __init__(self, options: Optional[dict] = None):
        self.options_set = dict(options or {})
        self.agent = None

    def attach(self, agent) -> None:
        """Called once, when the agent is created."""
        self.agent = agent

    # --- per-session state -----------------------------------------------------------------------
    def new_state(self) -> Any:
        """Per-session state, kept in the session's memory under the plug-in's name (None = none). A
        summary() method on it adds lines to the prompt's "Current Session Context"."""
        return None

    def state_dict(self, state: Any) -> dict:
        """The state as returned by /api/sessions/{id}/memory."""
        return {}

    def observe(self, state: Any, text: str, role: str) -> None:
        """A message was added to the session: role is "user", "assistant" or "tool"."""

    # --- one question ----------------------------------------------------------------------------
    async def inspect_message(self, session_id: str, text: str) -> str:
        """Checked facts about the user's message, added to the prompt ("" = none)."""
        return ""

    async def identify(self, text: str, session_id: str | None = None, probe: bool = True) -> Optional[list]:
        """The identifiers in a text, for /api/identify (None = this plug-in has none)."""
        return None

    def remember(self, state: Any, api_id: str, tool_name: str, arguments: dict, payload: Any) -> None:
        """A tool call succeeded: store values it showed, to resolve later references."""

    def expand_references(self, state: Any, text: str) -> str:
        """The final reply, with shortened values written in full."""
        return text

    def on_not_found(self, api_id: str, tool_name: str, arguments: dict) -> Optional[dict]:
        """An API answered 404: a payload to use instead (an answer, not an error), or None."""
        return None


def plugin_class(name: str) -> type[Plugin]:
    module, _, cls = PLUGINS[name].partition(":")
    return getattr(importlib.import_module(module), cls)


def parse_plugins(value: Any) -> list[tuple[str, dict]]:
    """``[name, {name: options}, ...]`` -> [(name, options)]. Raises ValueError naming the problem."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("must be a list of plug-in names")
    out = []
    for item in value:
        if isinstance(item, str):
            name, options = item, {}
        elif isinstance(item, dict) and len(item) == 1:
            name, options = next(iter(item.items()))
            options = options or {}
            if not isinstance(options, dict):
                raise ValueError(f"{name}: options must be a mapping")
        else:
            raise ValueError("each item is a name, or {name: {options}}")
        if name not in PLUGINS:
            raise ValueError(f"unknown plug-in {name!r} (known: {', '.join(sorted(PLUGINS))})")
        unknown = set(options) - plugin_class(name).options
        if unknown:
            raise ValueError(f"{name}: unknown option(s) {', '.join(sorted(unknown))}")
        if any(n == name for n, _ in out):
            raise ValueError(f"{name}: listed twice")
        out.append((name, dict(options)))
    return out


def load_plugins(value: Any) -> list[Plugin]:
    return [plugin_class(name)(options) for name, options in parse_plugins(value)]


def transform_names(value: Any) -> set[str]:
    """Every transform name available with these plug-ins switched on."""
    names = set(BUILTIN_TRANSFORMS)
    for name, _ in parse_plugins(value):
        names |= set(plugin_class(name).transforms)
    return names
