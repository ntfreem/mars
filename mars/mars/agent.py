"""
Main agent orchestrator.

Ties together the AI model, tool definitions, API client,
and conversation context into a single chat() interface.

Any number of APIs come from the config; what is specific to a domain (Cardano identifiers, result
transforms) comes from plug-ins (mars.plugins).

Supports two LLM backends:
  1. Emergent universal key (EMERGENT_LLM_KEY) — via litellm proxy
  2. Raw Anthropic SDK (ANTHROPIC_API_KEY) — for standalone/exported usage
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

import contextvars

import litellm

from mars.config import AgentConfig, DEFAULT_INSTRUCTIONS
from mars import access, workspace_apis
from mars.config_file import legacy_config
from mars.plugins import load_plugins
from mars.registry import APIRegistry
from mars.context import ConversationContext, SessionMemory

logger = logging.getLogger("mars")


# --- Helpers ---

_FOLLOW_UP_PATTERNS = re.compile(
    r'(?i)^(?:and\b|also\b|what\s+about|how\s+about|tell\s+me\s+more|'
    r'can\s+you\s+(?:also|explain|show)|now\s+show|'
    r'what\s+(?:did|does|was|were|is)\s+(?:that|this|it)|'
    r'(?:this|that|the)\s+(?:same|previous|last|above))',
)


CALLER_KEY_REQUIRED = "This server needs the caller's Anthropic key (api_key)"


class CallerKeyRequired(Exception):
    """A chat without the caller's Anthropic key on a server that takes only callers' keys."""


# A tool the agent handles itself: in combined (priority-subset) mode it loads an API's full tool set.
LOAD_MORE_TOOLS = "load_more_tools"
# A tool the agent handles itself: adds APIs that routing didn't select (once per question).
USE_MORE_APIS = "use_more_apis"


def _load_more_tools_def(api_ids) -> dict:
    return {
        "type": "function",
        "function": {
            "name": LOAD_MORE_TOOLS,
            "description": ("Load every tool of one API when the operation you need is not in your current "
                            "tool list. Makes no API call; the tools are available on your next step."),
            "parameters": {
                "type": "object",
                "properties": {"api": {"type": "string", "enum": sorted(api_ids)}},
                "required": ["api"],
            },
        },
    }


def _use_more_apis_def(apis: list) -> dict:
    """apis: (id, name, description) of the APIs the caller may use that routing didn't select."""
    listing = "\n".join(f"- {i}: {n}" + (f" ({d})" if d else "") for i, n, d in apis)
    return {
        "type": "function",
        "function": {
            "name": USE_MORE_APIS,
            "description": ("Add APIs to this answer when the ones you have can't answer the question. Makes no "
                            "API call; their tools are available on your next step. Usable once per question. "
                            f"The APIs you can add:\n{listing}"),
            "parameters": {
                "type": "object",
                "properties": {"apis": {"type": "array", "items": {"type": "string", "enum": [a[0] for a in apis]}}},
                "required": ["apis"],
            },
        },
    }


def _overlaps(span, spans) -> bool:
    return any(span[0] < e and s < span[1] for s, e in spans)


def _is_follow_up(message: str) -> bool:
    """Detect whether a message is a conversational follow-up to previous context."""
    return bool(_FOLLOW_UP_PATTERNS.search(message.strip()))


def _get_emergent_proxy_url():
    """Get the Emergent integration proxy URL."""
    try:
        from emergentintegrations.llm.chat import get_integration_proxy_url
        return get_integration_proxy_url()
    except Exception:
        return os.environ.get("INTEGRATION_PROXY_URL", "")


# The Anthropic key sent with the current /api/chat request (BridgeBot's API Integrations key), if any.
# A ContextVar, so concurrent chats never mix keys. Used for that request only; never stored or logged.
request_api_key: contextvars.ContextVar[str] = contextvars.ContextVar("request_api_key", default="")

EVIDENCE_CONTENT_CHARS = 6000
_EVIDENCE_FIELDS = ("chunk_id", "entry_id", "instance_id", "title", "type", "kind", "data_class", "part",
                    "parts", "priority", "tags", "category")


def evidence_record(node: dict) -> dict:
    """One Knowledge Base record as returned to callers: identifiers, class, citation URL and text."""
    rec = {k: node.get(k) for k in _EVIDENCE_FIELDS if node.get(k) is not None}
    meta = node.get("metadata") if isinstance(node.get("metadata"), dict) else {}
    for k in ("tags", "priority", "category", "is_active"):     # entries carry these under metadata
        if k not in rec and meta.get(k) is not None:
            rec[k] = meta[k]
    prov = node.get("provenance") if isinstance(node.get("provenance"), dict) else {}
    cite = prov.get("citation") if isinstance(prov.get("citation"), dict) else {}
    url = prov.get("url") or prov.get("canonical_url") or cite.get("url") or node.get("url")
    if url:
        rec["url"] = url
    content = node.get("content")
    if isinstance(content, str):
        rec["content"] = content[:EVIDENCE_CONTENT_CHARS]
    scores = node.get("scores") if isinstance(node.get("scores"), dict) else {}
    if scores.get("hybrid") is not None:
        rec["score"] = scores["hybrid"]
    return rec


def collect_evidence(out: list, payload: Any) -> None:
    """Add the Knowledge Base records in an (already access-filtered) payload to `out`, once each."""
    seen = {(e.get("chunk_id"), e.get("entry_id")) for e in out}

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, dict):
            if node.get("entry_id") and node.get("data_class") and isinstance(node.get("content"), str):
                key = (node.get("chunk_id"), node.get("entry_id"))
                if key not in seen:
                    seen.add(key)
                    out.append(evidence_record(node))
                return
            for v in node.values():
                walk(v, depth + 1)
        elif isinstance(node, list):
            for v in node[:50]:
                walk(v, depth + 1)

    walk(payload)


class MarsAgent:
    """
    An agent that answers questions from any set of APIs: it chooses which of them each question needs,
    calls them and answers from their responses.

    Usage:
        agent = MarsAgent(config=load_config("config/cardano.yaml"))   # mars.config_file
        await agent.initialize()
        result = await agent.chat("session-1", "Show me the latest block")
        print(result["reply"])
    """

    def __init__(
        self,
        anthropic_api_key: str = "",
        gridscan_api_key: str = "",
        emergent_llm_key: str = "",
        config: AgentConfig | None = None,
    ):
        self.config = config or AgentConfig()
        if anthropic_api_key:
            self.config.anthropic_api_key = anthropic_api_key
        if gridscan_api_key:
            self.config.gridscan_api_key = gridscan_api_key

        # Resolve keys from env
        if not self.config.anthropic_api_key:
            self.config.anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not self.config.gridscan_api_key:
            self.config.gridscan_api_key = os.environ.get("GRIDSCAN_API_KEY", "")

        if not self.config.api_registrations:
            logger.warning("No APIs configured: using config/cardano.yaml with the old environment variables. "
                           "This fallback is deprecated; set MARS_CONFIG to a config file.")
            self.config = legacy_config(self.config)

        self._emergent_key = emergent_llm_key or os.environ.get("EMERGENT_LLM_KEY", "")
        if self.config.require_caller_key:
            # Only the caller's key (request api_key) is ever used; without one a chat is refused.
            self.config.anthropic_api_key = ""
            self._emergent_key = ""
        self._use_emergent = bool(self._emergent_key) and not self.config.anthropic_api_key

        # Every API, one or many, is loaded and called through the registry (spec 001: no V1/V2 split).
        self._registry = APIRegistry(self.config)
        self.plugins = load_plugins(self.config.plugins)
        for plugin in self.plugins:
            plugin.attach(self)
        self._transforms = {name: fn for p in self.plugins for name, fn in p.transforms.items()}
        self._context = ConversationContext(
            max_messages=self.config.max_context_messages,
            session_ttl_seconds=self.config.session_ttl_seconds,
            max_sessions=self.config.max_sessions,
            plugins=self.plugins,
        )
        self._tools: list[dict] = []
        self._tools_openai_format: list[dict] = []
        self._tools_anthropic_format: list[dict] = []
        self._tool_map: dict[str, dict] = {}
        self._initialized = False
        self._init_lock = asyncio.Lock()

    async def initialize(self):
        """Load the OpenAPI spec and build tool definitions. Safe to call more than once, and from
        concurrent chats: the first caller loads the tools while the others wait for it."""
        if self._initialized:
            return
        async with self._init_lock:
            if not self._initialized:
                await self._load_tools()

    async def _load_tools(self):
        summary = await self._registry.initialize()
        self._sync_tools()
        self._initialized = True
        backend = "emergent/litellm" if self._use_emergent else "anthropic SDK"
        loaded = ", ".join(f"{a} ({e['tools_loaded']})" for a, e in summary.items()) or "none"
        logger.info(f"Loaded {len(self._tools)} tools from {loaded} | LLM backend: {backend}")
        for api_id, info in self._registry.unavailable.items():
            logger.info(f"  {api_id} not loaded: {info['reason']}")

    def _sync_tools(self):
        """Take the tool list from the registry (after loading, or after add_api)."""
        self._tools = self._registry.all_tools
        self._tool_map = {t["name"]: t for t in self._tools}
        self._rebuild_tool_formats(self._tools)

    def add_api(self, api_id: str, tools: list[dict], client, name: str = "", **fields) -> None:
        """Add an API from ready-made tool definitions and a client (anything with ``call_tool``), without
        an OpenAPI description: for embedding MARS with your own client, and for tests. Settings come from
        the configured API with this id, if any, plus ``fields`` (APIRegistration fields)."""
        self._registry.add_api(api_id, tools, client, name, **fields)
        self._sync_tools()
        self._initialized = True

    def _rebuild_tool_formats(self, tools: list[dict]):
        """Build OpenAI and Anthropic format tool lists from internal tool defs."""
        self._tools_openai_format = []
        self._tools_anthropic_format = []
        for tool in tools:
            self._tools_openai_format.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["input_schema"],
                },
            })
            self._tools_anthropic_format.append({
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": tool["input_schema"],
            })

    def _build_system_prompt(self, session_id: str, selected_apis: set[str] | None = None,
                            priority_mode: bool = False) -> str:
        base = self.config.system_prompt or DEFAULT_INSTRUCTIONS
        # With several APIs in play, a list of them; and each API's instructions whenever it is in play.
        parts = []
        in_play = [a for a in self._known_api_ids() if selected_apis and a in selected_apis]
        if len(in_play) > 1:
            listing = []
            for a in in_play:
                reg = self._registration(a)
                listing.append(f"- **{reg.name if reg else a}** (`{a}_*` tools)" + (f": {reg.description}" if reg and reg.description else ""))
            parts.append("You have these APIs for this question:\n" + "\n".join(listing) +
                         "\n\nUse the ones the question needs. When you use several, combine what they return into one answer.")
        for api_id in self._known_api_ids():
            reg = self._registration(api_id)
            if selected_apis and api_id in selected_apis and reg and reg.instructions:
                parts.append(reg.instructions)
        if parts:
            base = "\n\n".join(p.strip() for p in parts) + "\n\n" + base
        # Tool hierarchy note: when using priority subset, tell the model more are available
        if priority_mode:
            base += (
                "\n\nNOTE: You are currently seeing a focused subset of the most commonly needed tools "
                f"of each API in play. If the operation you need is not in "
                f"the list, call {LOAD_MORE_TOOLS} with the API's id first; its full tool set is then "
                f"available. Never call a tool that is not in your list."
            )
        memory = self._context.get_memory(session_id)
        ctx_summary = memory.get_context_summary()
        return f"{base}\n\n## Current Session Context\n{ctx_summary}"

    # ---- The APIs of this request: the server's, or its workspace's set (spec 002) ----

    def _usable(self, api_id: str, ws=None) -> bool:
        """Whether this request may use an API (spec 002 amendment: nothing is shared between workspaces).
        For a workspace: its own APIs; a ready-made API only if it is in the set, and, if it takes a key, only
        with the workspace's own key that passed the check (never the server's key). Without a workspace:
        every loaded API that has a key to call it with."""
        if ws is None:
            return not self._registry.needs_workspace_key(api_id)
        if api_id in ws.own:
            return True
        if api_id not in ws.ready_made or api_id in ws.key_problems:
            return False
        return api_id in ws.key_clients if self._registry.takes_key(api_id) else True

    def client_for(self, api_id: str, ws=None):
        """The client this request may call an API with, or None: a workspace's own API's client, a
        workspace's key client, the server's client for a free ready-made API, or (no workspace) the server's."""
        if ws is not None and api_id in ws.own:
            return ws.client_for(api_id)
        if not self._usable(api_id, ws):
            return None
        if ws is not None and api_id in ws.key_clients:
            return ws.key_clients[api_id]
        return self._registry.get_client(api_id)

    def _known_api_ids(self) -> list[str]:
        """The configured APIs, or with a workspace set the set's ready-made APIs and its own."""
        ws = workspace_apis.current.get()
        if ws is None:
            return [a for a in self._registry.api_ids if self._usable(a)]
        return [a for a in self._registry.api_ids if a in ws.ready_made and self._usable(a, ws)] + ws.own_ids()

    def _registration(self, api_id: str):
        ws = workspace_apis.current.get()
        own = ws.registration(api_id) if ws else None
        return own or self._registry.registration(api_id)

    def _api_tools(self, api_id: str) -> list[dict]:
        ws = workspace_apis.current.get()
        if ws is not None:
            if api_id in ws.own:
                return ws.tools(api_id)
            if api_id not in ws.ready_made:
                return []
        if not self._usable(api_id, ws):
            return []
        return self._registry.get_tools(api_id)

    def _tool_def(self, tool_name: str):
        """A tool by name: the workspace's own tools first, then the server's (outside the set: none)."""
        ws = workspace_apis.current.get()
        if ws is not None:
            own = ws.tool(tool_name)
            if own:
                return own
            tdef = self._tool_map.get(tool_name)
            return tdef if tdef and tdef.get("_api_id") in ws.ready_made and self._usable(tdef["_api_id"], ws) else None
        tdef = self._tool_map.get(tool_name)
        return tdef if tdef and self._usable(tdef.get("_api_id") or "") else None

    # ---- Routing (spec 001, section 4) ----

    _ROUTE_PROMPT = """Choose which of these APIs are needed to answer the user's message.

{apis}

{session_context}

Reply with ONLY a JSON list of API ids, for example ["{example}"]. List several when the message needs them
together. Reply [] when it needs none of them (a greeting, or a question about you)."""

    def _candidates(self, acc=None) -> list[str]:
        """The APIs routing chooses from: loaded, allowed for the caller, and not a companion of another such
        API (a companion comes along with its API)."""
        ws = workspace_apis.current.get()
        loaded = [a for a in self._registry.loaded_api_ids() if self._usable(a, ws)]
        if ws is not None:
            loaded = [a for a in loaded if a in ws.ready_made] + ws.own_ids()
        allowed = [a for a in loaded if acc is None or a in acc.apis]
        companions = set()
        for a in allowed:
            reg = self._registration(a)
            companions.update(c for c in (reg.companions if reg else []) if c != a)
        return [a for a in allowed if a not in companions] or allowed

    def _match_apis(self, msg: str, candidates: list[str]) -> set[str]:
        """Pattern routing: the one API with a match, if no other API's patterns (match, or weak_match outside
        another API's match) say the question may be for it too. Otherwise empty: it's not clear-cut."""
        strong, weak = {}, {}
        for a in candidates:
            reg = self._registration(a)
            if not reg:
                continue
            strong[a] = [m.span() for p in reg.match for m in re.finditer(p, msg, re.IGNORECASE)]
            weak[a] = [m.span() for p in reg.weak_match for m in re.finditer(p, msg, re.IGNORECASE)]
        matched = {a for a, spans in strong.items() if spans}
        if len(matched) != 1:
            return set()
        maybe = {a for a, spans in weak.items()
                 if any(not _overlaps(sp, [x for b, xs in strong.items() if b != a for x in xs]) for sp in spans)}
        return set() if maybe - matched else matched

    async def _route_request(self, message: str, session_id: str) -> set[str]:
        """Which APIs this message needs, in order: forced (routing.mode fixed), the only one, a
        routing.together pattern, each API's match patterns, a follow-up reusing the last answer's APIs,
        then a small model call. Companions and the caller's limits are applied by the caller of this."""
        candidates = self._candidates(access.current.get())
        if not candidates:
            return set()
        if self.config.routing_mode == "fixed":
            return {a for a in self.config.routing_apis if a in candidates} or set(candidates)
        if len(candidates) == 1:
            return set(candidates)

        msg = message.strip()
        for rule in self.config.routing_together:
            if any(re.search(p, msg, re.IGNORECASE) for p in rule["match"]):
                together = {a for a in rule["apis"] if a in candidates}
                if together:
                    logger.info(f"Routing (together): {sorted(together)} — '{msg[:60]}'")
                    return together

        matched = self._match_apis(msg, candidates)
        if matched:
            logger.info(f"Routing (match): {sorted(matched)} — '{msg[:60]}'")
            return matched

        memory = self._context.get_memory(session_id) if self._context.has_session(session_id) else None
        if memory and _is_follow_up(msg):
            last = {a for a in memory.last_apis if a in candidates}
            if last:
                logger.info(f"Routing (follow-up): {sorted(last)} — '{msg[:60]}'")
                return last

        return await self._choose_with_model(msg, session_id, candidates)

    async def _choose_with_model(self, message: str, session_id: str, candidates: list[str]) -> set[str]:
        """One small model call with each API's id, name and description; it answers a JSON list of ids.
        Unknown ids are dropped; an empty or failed answer means every candidate."""
        lines = []
        for a in candidates:
            reg = self._registration(a)
            name, desc = (reg.name, reg.description) if reg else (a, "")
            lines.append(f"- {a}: {name}" + (f" — {desc}" if desc else ""))
        memory = self._context.get_memory(session_id) if self._context.has_session(session_id) else None
        last = [a for a in (memory.last_apis if memory else []) if a in candidates]
        prompt = self._ROUTE_PROMPT.format(
            apis="\n".join(lines), example=candidates[0],
            session_context=(f"The previous answer in this conversation used: {', '.join(last)}." if last
                             else "No previous answer in this conversation."))
        try:
            params = {
                "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": message}],
                # Claude 5.x models always think (adaptively) before answering, and the thinking counts toward
                # max_tokens: with a tiny limit the answer never fits. Only the tokens used are billed.
                "max_tokens": 1024,
                "temperature": 0,
                "drop_params": True,
            }
            request_key = request_api_key.get()
            if self._use_emergent and not request_key:
                params["model"] = self.config.model
                params["api_key"] = self._emergent_key
                params["api_base"] = _get_emergent_proxy_url() + "/llm"
                params["custom_llm_provider"] = "openai"
            else:
                params["model"] = f"anthropic/{self.config.model}"
                params["api_key"] = request_key or self.config.anthropic_api_key
            response = await litellm.acompletion(**params)
            text = response.choices[0].message.content or ""
            found = re.search(r"\[.*?\]", text, re.DOTALL)
            ids = json.loads(found.group(0)) if found else []
            chosen = {a for a in ids if isinstance(a, str) and a in candidates}
        except Exception as e:
            logger.warning(f"Routing model call failed ({e}); using every API")
            return set(candidates)
        logger.info(f"Routing (model): {sorted(chosen) or 'all'} — '{message[:60]}'")
        return chosen or set(candidates)

    def _shortlisted(self, api_ids) -> list[str]:
        """Of these APIs, those that have a priority_operations shortlist (their full tool set loads on request)."""
        return sorted(a for a in api_ids
                      if (r := self._registration(a)) and r.priority_operations)

    def _api_summary(self, api_id: str) -> tuple[str, str, str]:
        reg = self._registration(api_id)
        return (api_id, reg.name if reg else api_id, reg.description if reg else "")

    def _with_companion_apis(self, selected: set[str], acc) -> set[str]:
        """Each selected API brings its companions (config: companions) along, when they are loaded and the
        caller may use them."""
        selected = set(selected)
        for api_id in list(selected):
            reg = self._registration(api_id)
            for c in (reg.companions if reg else []):
                if self._api_tools(c) and (acc is None or c in acc.apis):
                    selected.add(c)
        return selected

    def _companion_of(self, api_id: str, in_play=None) -> str:
        """The API that brings this one along as a companion (preferring one in play), or the API itself."""
        owners = [o for o in self._known_api_ids()
                  if (reg := self._registration(o)) and api_id in reg.companions]
        return next((o for o in owners if in_play and o in in_play), owners[0] if owners else api_id)

    def _get_tools_for_apis(self, api_ids: set[str], priority_only: bool = False) -> tuple[list[dict], list[dict]]:
        """Get tool lists (internal + OpenAI format) for the selected APIs.

        When priority_only=True (used for combined "both" routing), returns only the
        high-priority subset of each API's tools to reduce context token usage.
        The full set remains accessible via dynamic expansion in the agent loop.
        """
        tools = []
        oai_tools = []
        for api_id in api_ids:
            api_tools = self._api_tools(api_id)
            reg = self._registration(api_id)
            if priority_only and reg and reg.priority_operations:
                priority_ops = set(reg.priority_operations)
                api_tools = [t for t in api_tools if t.get("_operation_id") in priority_ops]
            tools.extend(api_tools)
            for t in api_tools:
                oai_tools.append({
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["input_schema"],
                    },
                })
        return tools, oai_tools

    async def identify(self, text: str, session_id: str | None = None, probe: bool = True) -> list:
        """The identifiers in a text, from the plug-ins that recognise them ([] without one)."""
        found = []
        for plugin in self.plugins:
            got = await plugin.identify(text, session_id, probe)
            if got:
                found.extend(got)
        return found

    async def _plugin_notes(self, session_id: str, message: str) -> str:
        """What the plug-ins checked about the user's message, for the system prompt ("" if nothing)."""
        notes = []
        for plugin in self.plugins:
            try:
                notes.append(await plugin.inspect_message(session_id, message))
            except Exception as e:
                logger.warning(f"Plug-in {plugin.name}: message check failed: {type(e).__name__}: {e}")
        return "".join(n for n in notes if n)

    def _build_litellm_params(self, messages: list, system_prompt: str, tools: list[dict] | None = None) -> dict:
        """Build the litellm.acompletion() params for either Emergent or raw Anthropic."""
        full_messages = [{"role": "system", "content": system_prompt}] + messages

        # Use provided tools or fall back to all tools
        active_tools = tools if tools is not None else self._tools_openai_format

        params = {
            "messages": full_messages,
            "tools": active_tools,
            "tool_choice": "auto",
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            # Newer models (Claude 5.x) accept only the default temperature: litellm drops it for
            # them instead of failing every chat, and still sends it to models that take it.
            "drop_params": True,
        }

        request_key = request_api_key.get()
        if self._use_emergent and not request_key:
            proxy_url = _get_emergent_proxy_url()
            params["model"] = self.config.model
            params["api_key"] = self._emergent_key
            params["api_base"] = proxy_url + "/llm"
            params["custom_llm_provider"] = "openai"
        else:
            params["model"] = f"anthropic/{self.config.model}"
            params["api_key"] = request_key or self.config.anthropic_api_key

        return params

    async def _execute_tool(self, tool_name: str, arguments: dict | str) -> tuple[str, Any, dict]:
        """Execute a single tool call.

        V2: Routes to the correct API client based on tool registration.

        Returns ``(result_text, payload, call)``: ``result_text`` is what the model sees (capped
        at 50,000 characters to protect its context); ``payload`` is the complete API response,
        never truncated, for /raw output; ``call`` describes this call (endpoint, status_code,
        duration_ms, success, api_id)."""
        tool_def = self._tool_def(tool_name)
        if not tool_def:
            payload = {"error": True, "message": f"Unknown tool: {tool_name}. It does not exist: use only the tools "
                                                 f"you were given (or {LOAD_MORE_TOOLS}, if offered); never guess names."}
            call = {"endpoint": tool_name, "status_code": 0, "duration_ms": 0, "success": False, "api_id": "unknown"}
            return json.dumps(payload), payload, call

        # Arguments might be a JSON string
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}

        api_id = tool_def.get("_api_id") or ""
        acc = access.current.get()
        if acc is not None and api_id not in acc.apis:
            payload = {"error": True, "message": f"{tool_name} is not available to this caller."}
            call = {"endpoint": tool_name, "status_code": 403, "duration_ms": 0, "success": False, "api_id": api_id}
            return json.dumps(payload), payload, call
        ws = workspace_apis.current.get()
        if not (ws and api_id in ws.own) and not self._usable(api_id, ws):     # never another's key or no key
            why = (ws.key_problems.get(api_id) if ws else None) or (
                "it isn't one of this workspace's APIs, or has no key of this workspace's own" if ws
                else "this server has no key for it")
            payload = {"error": True, "message": f"The {api_id} API can't be used here ({why}), so {tool_name} "
                                                 "can't be called."}
            call = {"endpoint": tool_name, "status_code": 0, "duration_ms": 0, "success": False, "api_id": api_id}
            return json.dumps(payload), payload, call
        client = self.client_for(api_id, ws)
        if client is None:
            payload = {"error": True, "message": f"The {api_id} API is not loaded, so {tool_name} can't be called."}
            call = {"endpoint": tool_name, "status_code": 0, "duration_ms": 0, "success": False, "api_id": api_id}
            return json.dumps(payload), payload, call

        logger.info(f"Tool call: [{api_id}] {tool_name}({json.dumps(arguments)[:200]})")
        result = await client.call_tool(tool_def, arguments)
        call = {
            "endpoint": result.get("endpoint", tool_name),
            "status_code": result.get("status_code", 0),
            "duration_ms": result.get("duration_ms", 0),
            "success": bool(result.get("success")),
            "api_id": api_id,
        }

        if result["success"]:
            payload = result["data"]
        else:
            payload = {
                "error": True,
                "status_code": result["status_code"],
                "message": result["data"],
            }

        if call["status_code"] == 404:
            # A plug-in may know a 404 is an answer (a never-used address), not an error.
            for plugin in self.plugins:
                answer = plugin.on_not_found(api_id, tool_name, arguments if isinstance(arguments, dict) else {})
                if answer is not None:
                    payload = answer
                    call["success"] = True
                    call["no_history"] = True
                    break

        # The API's transforms (config: transforms) shape what the model sees; the payload stays as it is.
        shown = payload
        reg = self._registration(api_id)
        for name in (reg.transforms if reg else []):
            fn = self._transforms.get(name)
            if fn:
                shown = fn(shown)
        result_text = json.dumps(shown, indent=2, default=str)

        # Cap what the model sees; the complete payload is still returned for /raw output.
        if len(result_text) > 50000:
            result_text = result_text[:50000] + "\n... (truncated)"

        return result_text, payload, call

    def needs_caller_key(self) -> bool:
        """True when this request has no key to use: the server takes only callers' keys and none was sent."""
        return self.config.require_caller_key and not request_api_key.get()

    async def chat(self, session_id: str, user_message: str) -> dict[str, Any]:
        """
        Process a user message and return the agent's response.

        Routes the question to the API(s) it needs (see _route_request).

        Commands:
            /raw <query>  — returns complete unformatted JSON from API calls
            /tools        — lists all available tool names

        Returns:
            {
                "reply": str,
                "tool_calls": list,
                "session_id": str,
                "tokens_used": dict,
                "raw_json": list | None,
                "apis_used": list,       # V2: which APIs were consulted
            }
        """
        if self.needs_caller_key():
            raise CallerKeyRequired(CALLER_KEY_REQUIRED)
        if not self._initialized:
            await self.initialize()

        # --- Handle /tools command ---
        stripped = user_message.strip()
        if stripped.lower() == "/tools":
            lines = []
            for api_id in self._known_api_ids():
                api_tools = self._api_tools(api_id)
                reg = self._registration(api_id)
                name = reg.name if reg else api_id
                by_tag: dict[str, list] = {}
                for t in api_tools:
                    tag = t.get("_tags", ["Other"])[0] if t.get("_tags") else "Other"
                    by_tag.setdefault(tag, []).append(t["name"])
                lines.append(f"\n**{name}** ({len(api_tools)} endpoints)\n")
                for tag in sorted(by_tag):
                    lines.append(f"**{tag}** ({len(by_tag[tag])})")
                    for tname in by_tag[tag]:
                        lines.append(f"  `{tname}`")
            return {
                "reply": "\n".join(lines),
                "tool_calls": [],
                "session_id": session_id,
                "tokens_used": {"input": 0, "output": 0},
                "raw_json": None,
                "apis_used": [],
            }

        # --- Handle /raw command ---
        raw_mode = False
        actual_message = stripped
        if stripped.lower().startswith("/raw"):
            raw_mode = True
            actual_message = stripped[4:].strip()
            if not actual_message:
                return {
                    "reply": "Usage: `/raw <your question>`\nExample: `/raw show me the latest block`",
                    "tool_calls": [],
                    "session_id": session_id,
                    "tokens_used": {"input": 0, "output": 0},
                    "raw_json": None,
                    "apis_used": [],
                }

        self._context.add_user_message(session_id, actual_message)

        # Route to the API(s) this message needs
        routed = await self._route_request(actual_message, session_id)
        acc = access.current.get()
        if acc is not None:
            # The caller's limits (access.py) win over routing: never offer an API it may not use.
            routed = (set(routed) & acc.apis) or (set(self._candidates(acc)) & acc.apis)
        selected_apis = self._with_companion_apis(routed, acc)
        # Several APIs routed: each starts with its priority_operations shortlist (load_more_tools opens the rest)
        use_priority = len(routed) > 1
        active_tools, active_oai_tools = self._get_tools_for_apis(selected_apis, priority_only=use_priority)
        shortlisted = self._shortlisted(selected_apis) if use_priority else []
        if shortlisted:
            active_oai_tools.append(_load_more_tools_def(shortlisted))
        # APIs the caller may use that routing didn't select: Claude can add them once (use_more_apis)
        more_apis = [a for a in self._candidates(acc) if a not in selected_apis]
        if more_apis:
            active_oai_tools.append(_use_more_apis_def([self._api_summary(a) for a in more_apis]))
        # Build a focused tool_map for this request
        active_tool_map = {t["name"]: t for t in active_tools}

        apis_actually_used: set[str] = set()

        # Fixed lookups (/raw) name exactly the calls to make, so they get no identifier check.
        id_note = "" if raw_mode else await self._plugin_notes(session_id, actual_message)
        system_prompt = self._build_system_prompt(session_id, selected_apis, priority_mode=use_priority)
        system_prompt += id_note
        if raw_mode:
            system_prompt += "\n\nIMPORTANT: The user wants RAW JSON output. After calling the API, return the COMPLETE unformatted JSON response in a code block. Do NOT summarize, do NOT omit any fields, do NOT add commentary. Just the raw JSON."

        tool_calls_made = []
        evidence: list[dict] = []          # Knowledge Base records retrieved this turn, for attribution
        raw_json_responses = [] if raw_mode else None
        total_input_tokens = 0
        total_output_tokens = 0

        # Build messages in OpenAI format for litellm
        raw_messages = self._context.get_messages(session_id)
        oai_messages = []
        for msg in raw_messages:
            if msg["role"] == "user":
                if isinstance(msg["content"], str):
                    oai_messages.append({"role": "user", "content": msg["content"]})
                elif isinstance(msg["content"], list):
                    for item in msg["content"]:
                        if isinstance(item, dict) and item.get("type") == "tool_result":
                            oai_messages.append({
                                "role": "tool",
                                "tool_call_id": item["tool_use_id"],
                                "content": item["content"],
                            })
            elif msg["role"] == "assistant":
                if isinstance(msg["content"], str):
                    oai_messages.append({"role": "assistant", "content": msg["content"]})
                elif isinstance(msg["content"], list):
                    tool_calls_in_msg = []
                    text_parts = []
                    for block in msg["content"]:
                        if hasattr(block, "type") and block.type == "tool_use":
                            tool_calls_in_msg.append({
                                "id": block.id,
                                "type": "function",
                                "function": {
                                    "name": block.name,
                                    "arguments": json.dumps(block.input),
                                },
                            })
                        elif hasattr(block, "text"):
                            text_parts.append(block.text)
                    am = {"role": "assistant", "content": "\n".join(text_parts) if text_parts else None}
                    if tool_calls_in_msg:
                        am["tool_calls"] = tool_calls_in_msg
                    oai_messages.append(am)

        used_routed: set[str] = set()      # the routed APIs this answer used (a companion counts as its API)

        for iteration in range(self.config.max_tool_calls_per_turn + 1):
            params = self._build_litellm_params(oai_messages, system_prompt, active_oai_tools)

            try:
                response = await litellm.acompletion(**params)
            except Exception as e:
                logger.error(f"LLM call failed: {e}")
                return {
                    "reply": f"LLM error: {str(e)}",
                    "tool_calls": tool_calls_made,
                    "session_id": session_id,
                    "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
                    "model": self.config.model,
                    "key_source": "request" if request_api_key.get() else "operator",
                    "raw_json": raw_json_responses,
                    "apis_used": sorted(apis_actually_used),
                    "evidence": evidence,
                }

            # Token usage
            if hasattr(response, "usage") and response.usage:
                total_input_tokens += getattr(response.usage, "prompt_tokens", 0)
                total_output_tokens += getattr(response.usage, "completion_tokens", 0)

            choice = response.choices[0]
            message = choice.message

            if message.tool_calls:
                assistant_msg = {
                    "role": "assistant",
                    "content": message.content or "",
                    "tool_calls": [{
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    } for tc in message.tool_calls],
                }
                oai_messages.append(assistant_msg)

                for tc in message.tool_calls:
                    tool_name = tc.function.name
                    try:
                        args = json.loads(tc.function.arguments) if isinstance(tc.function.arguments, str) else tc.function.arguments
                    except json.JSONDecodeError:
                        args = {}

                    if tool_name == USE_MORE_APIS:
                        wanted = args.get("apis") if isinstance(args, dict) else None
                        wanted = [a for a in (wanted if isinstance(wanted, list) else []) if a in more_apis]
                        if wanted:
                            selected_apis = self._with_companion_apis(selected_apis | set(wanted), acc)
                            have = {t["function"]["name"] for t in active_oai_tools}
                            more, more_oai = self._get_tools_for_apis(selected_apis, priority_only=False)
                            new = {t["name"] for t in more} - have
                            active_oai_tools = [o for o in active_oai_tools if o["function"]["name"] != USE_MORE_APIS]
                            active_oai_tools += [o for o in more_oai if o["function"]["name"] in new]
                            active_tool_map.update({t["name"]: t for t in more})
                            more_apis = []
                            system_prompt = self._build_system_prompt(session_id, selected_apis,
                                                                      priority_mode=use_priority) + id_note
                            note = f"Added {', '.join(wanted)}: {len(new)} more tools are available now."
                            logger.info(f"{USE_MORE_APIS}: added {wanted} ({len(new)} tools)")
                        else:
                            note = ("No API added: " + (f"use one of {', '.join(more_apis)}." if more_apis
                                                         else "there are no more APIs for this question."))
                        oai_messages.append({"role": "tool", "tool_call_id": tc.id, "content": note})
                        continue

                    if tool_name == LOAD_MORE_TOOLS:
                        wanted = args.get("api") if isinstance(args, dict) else None
                        if wanted in selected_apis:
                            have = {t["function"]["name"] for t in active_oai_tools}
                            more, more_oai = self._get_tools_for_apis({wanted}, priority_only=False)
                            added = [o for o in more_oai if o["function"]["name"] not in have]
                            active_oai_tools = active_oai_tools + added
                            active_tool_map.update({t["name"]: t for t in more})
                            note = f"Loaded {len(added)} more {wanted} tools; they are available now."
                            logger.info(f"{LOAD_MORE_TOOLS}: loaded {len(added)} more {wanted} tools")
                        else:
                            note = f"Unknown api {wanted!r}; use one of: {', '.join(sorted(selected_apis))}."
                        oai_messages.append({"role": "tool", "tool_call_id": tc.id, "content": note})
                        continue

                    # A tool outside the shortlist runs if its API is in play; another API's never does (that is
                    # what use_more_apis is for, and it keeps the caller's limits).
                    tdef = self._tool_def(tool_name)
                    if tool_name not in active_tool_map and tdef and tdef.get("_api_id") not in selected_apis:
                        how = f" Call {USE_MORE_APIS} first." if tdef.get("_api_id") in more_apis else ""
                        payload = {"error": True, "message": f"{tool_name} is not available for this question.{how}"}
                        call = {"endpoint": tool_name, "status_code": 0, "duration_ms": 0, "success": False,
                                "api_id": tdef.get("_api_id") or ""}
                        tool_calls_made.append({"tool": tool_name, **call, "arguments": args})
                        oai_messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(payload)})
                        continue
                    if tool_name not in active_tool_map and tdef:
                        active_tool_map[tool_name] = tdef

                    result_text, payload, call = await self._execute_tool(tool_name, args)
                    api_id = call.get("api_id", "")
                    apis_actually_used.add(api_id)

                    if call["success"]:
                        self._context.remember_api_result(session_id, tool_name, args if isinstance(args, dict) else {},
                                                          payload, api_id=api_id)
                        # Remember which APIs answered, for follow-ups (a companion counts as its API)
                        memory = self._context.get_memory(session_id)
                        used_routed.add(self._companion_of(api_id, selected_apis))
                        memory.last_apis = sorted(used_routed)
                        # Knowledge entries (config: transforms: [evidence]) are remembered and attributed
                        reg = self._registration(api_id)
                        if reg and "evidence" in reg.transforms:
                            if isinstance(payload, dict):
                                self._remember_kb_references(memory, tool_name, payload)
                            collect_evidence(evidence, payload)
                    tool_calls_made.append({"tool": tool_name, **call, "arguments": args})

                    if raw_mode:
                        raw_json_responses.append({
                            "tool": tool_name,
                            "endpoint": call["endpoint"],
                            "api_id": api_id,
                            "data": payload,
                        })

                    oai_messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_text,
                    })

                continue

            else:
                # No tool calls — final response
                reply_text = message.content or "(no response)"

                # In raw mode, override the reply with the actual raw JSON
                if raw_mode and raw_json_responses:
                    json_blocks = []
                    for rj in raw_json_responses:
                        api_label = f" [{rj.get('api_id', '')}]" if len(self._registry.loaded_api_ids()) > 1 else ""
                        json_blocks.append(f"**{rj['endpoint']}{api_label}**\n```json\n{json.dumps(rj['data'], indent=2, default=str)}\n```")
                    reply_text = "\n\n".join(json_blocks)
                else:
                    reply_text = self._context.expand_references(session_id, reply_text)

                self._context.add_assistant_message(session_id, reply_text)
                return {
                    "reply": reply_text,
                    "tool_calls": tool_calls_made,
                    "session_id": session_id,
                    "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
                    "model": self.config.model,
                    "key_source": "request" if request_api_key.get() else "operator",
                    "raw_json": raw_json_responses,
                    "apis_used": sorted(apis_actually_used),
                    "evidence": evidence,
                }

        return {
            "reply": "I made several API calls but couldn't complete the analysis. Try a more specific question.",
            "tool_calls": tool_calls_made,
            "session_id": session_id,
            "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
            "model": self.config.model,
            "key_source": "request" if request_api_key.get() else "operator",
            "raw_json": raw_json_responses,
            "apis_used": sorted(apis_actually_used),
            "evidence": evidence,
        }

    @staticmethod
    def _remember_kb_references(memory: SessionMemory, tool_name: str, payload: Any):
        """Extract and remember KB-specific references from tool results."""
        def _extract(node: Any, depth: int = 0):
            if depth > 5:
                return
            if isinstance(node, dict):
                # Entry IDs
                for key in ("entry_id", "id"):
                    val = node.get(key)
                    if isinstance(val, str) and val.startswith("e_"):
                        memory.add_kb_entry_id(val)
                # Chunk IDs
                for key in ("chunk_id",):
                    val = node.get(key)
                    if isinstance(val, str) and val.startswith("c_"):
                        memory.add_kb_chunk_id(val)
                # Source URLs
                for key in ("source_url", "canonical_url", "url"):
                    val = node.get(key)
                    if isinstance(val, str) and val.startswith("http"):
                        memory.add_kb_source_url(val)
                # Titles / concepts
                title = node.get("title")
                if isinstance(title, str) and len(title) > 3:
                    memory.add_kb_concept(title)
                # Categories
                meta = node.get("metadata")
                if isinstance(meta, dict):
                    cats = meta.get("categories")
                    if isinstance(cats, list):
                        for c in cats:
                            if isinstance(c, str):
                                memory.add_kb_concept(c)
                # Recurse
                for v in node.values():
                    _extract(v, depth + 1)
            elif isinstance(node, list):
                for item in node[:20]:  # Cap list traversal
                    _extract(item, depth + 1)

        _extract(payload)

    # --- Utility methods ---

    @property
    def tool_count(self) -> int:
        return len(self._tools)

    @property
    def tool_names(self) -> list[str]:
        return [t["name"] for t in self._tools]

    @property
    def api_call_log(self) -> list[dict]:
        """Recent calls across every API, oldest first."""
        combined = []
        for api_id in self._registry.api_ids:
            client = self._registry.get_client(api_id)
            if client:
                combined.extend(client.call_log)
        combined.sort(key=lambda x: x.get("timestamp", 0))
        return combined

    @property
    def api_analytics(self) -> dict:
        """Analytics across every API: the totals and endpoint table the analytics page shows, plus each
        API's own figures under ``apis``."""
        out = {"total_calls": 0, "total_errors": 0, "total_duration_ms": 0, "endpoints": {}, "apis": {}}
        weighted_ms = 0
        apis = [a for a in self._registry.api_ids if self._registry.get_client(a)]
        for api_id in apis:
            a = self._registry.get_client(api_id).get_analytics(total_endpoints=len(self._registry.get_tools(api_id)))
            out["apis"][api_id] = a
            out["total_calls"] += a.get("total_calls", 0)
            out["total_errors"] += a.get("total_errors", 0)
            weighted_ms += a.get("avg_duration_ms", 0) * a.get("total_calls", 0)
            for ep, stats in (a.get("endpoints") or {}).items():
                out["endpoints"][f"{api_id}: {ep}" if len(apis) > 1 else ep] = {**stats, "api_id": api_id}
        total = out["total_calls"]
        out["total_duration_ms"] = weighted_ms
        out["error_rate"] = round(out["total_errors"] / total * 100, 1) if total else 0
        out["avg_duration_ms"] = round(weighted_ms / total) if total else 0
        out["unique_endpoints_used"] = len(out["endpoints"])
        out["total_endpoints_available"] = out["total_endpoints"] = len(self._tools)
        out["coverage_pct"] = round(len(out["endpoints"]) / len(self._tools) * 100, 1) if self._tools else 0
        out["endpoints"] = dict(sorted(out["endpoints"].items(), key=lambda kv: kv[1].get("calls", 0), reverse=True))
        return out

    @property
    def backend_type(self) -> str:
        return "emergent/litellm" if self._use_emergent else "anthropic"

    @property
    def registry(self) -> APIRegistry:
        return self._registry

    def get_session_memory(self, session_id: str) -> dict:
        mem = self._context.get_memory(session_id) if self._context.has_session(session_id) else None
        out = {}
        for plugin in self.plugins:
            out.update(plugin.state_dict(mem.plugins.get(plugin.name) if mem else None))
        mem = mem or SessionMemory()
        return out | {
            "last_api_consulted": mem.last_api_consulted,
            "kb_entry_ids": mem.kb_entry_ids,
            "kb_chunk_ids": mem.kb_chunk_ids,
            "kb_source_urls": mem.kb_source_urls,
            "kb_concepts": mem.kb_concepts,
        }

    def clear_session(self, session_id: str):
        self._context.clear_session(session_id)

    def list_sessions(self) -> list[str]:
        return self._context.list_sessions()

    async def close(self):
        await self._registry.close()
