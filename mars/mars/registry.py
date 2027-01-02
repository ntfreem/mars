"""
The API registry: every configured API, each with its OpenAPI description, tools, client and settings.
"""
import asyncio
import logging
import os
from dataclasses import replace
from typing import Optional

from mars.config import APIRegistration, AgentConfig
from mars.spec_loader import (
    load_openapi_spec,
    load_openapi_spec_file,
    build_tool_definitions,
    resolve_refs,
)
from mars.api_client import ApiClient

logger = logging.getLogger("mars.registry")


class APIEntry:
    """Runtime state for one registered API."""

    __slots__ = ("registration", "spec", "tools", "tool_map", "client", "healthy")

    def __init__(self, reg: APIRegistration):
        self.registration = reg
        self.spec: Optional[dict] = None
        self.tools: list[dict] = []
        self.tool_map: dict[str, dict] = {}  # tool_name -> tool_def
        self.client: Optional[ApiClient] = None
        self.healthy: Optional[bool] = None  # None = unknown


class APIRegistry:
    """
    Manages multiple API registrations with independent specs, tools, and clients.

    Usage:
        registry = APIRegistry(config)
        await registry.initialize()

        # Get all tools for a specific API
        kb_tools = registry.get_tools("helpdesk")

        # Get the right client for a tool call
        client, tool_def = registry.resolve_tool("helpdesk_listTickets")

        # Health check
        status = await registry.health_check("helpdesk")
    """

    def __init__(self, config: AgentConfig):
        self._config = config
        self._apis: dict[str, APIEntry] = {}
        self._global_tool_map: dict[str, tuple[str, dict]] = {}  # tool_name -> (api_id, tool_def)
        self._unavailable: dict[str, dict] = {}  # api_id -> {"name", "reason"}: disabled or not configured
        self._init_lock = asyncio.Lock()
        self._initialized = False

    @property
    def api_ids(self) -> list[str]:
        return list(self._apis.keys())

    @property
    def all_tools(self) -> list[dict]:
        """Combined tool list across all enabled APIs."""
        result = []
        for entry in self._apis.values():
            if entry.registration.enabled:
                result.extend(entry.tools)
        return result

    @property
    def unavailable(self) -> dict[str, dict]:
        """APIs that were not loaded on purpose: switched off, or missing a setting. ({api_id: {name, reason}})"""
        return dict(self._unavailable)

    def loaded_api_ids(self) -> list[str]:
        """APIs that loaded at least one tool."""
        return [a for a, e in self._apis.items() if e.registration.enabled and e.tools]

    def takes_key(self, api_id: str) -> bool:
        """True for an API called with a key (an auth header or key tiers): a workspace uses it only with its
        own key (spec 002 amendment: no key is shared between workspaces)."""
        reg = self.registration(api_id)
        return bool(reg and (reg.auth_header_name or reg.key_by_tier))

    def needs_workspace_key(self, api_id: str) -> bool:
        """True for a ready-made API loaded without a server key: only a workspace's own key may call it."""
        reg = self.registration(api_id)
        return bool(reg and reg.workspace_key_only)

    def registration(self, api_id: str) -> Optional[APIRegistration]:
        """The configured registration of an API, loaded or not."""
        entry = self._apis.get(api_id)
        if entry:
            return entry.registration
        return next((r for r in self._config.api_registrations if r.api_id == api_id), None)

    def apis_with_access(self, policy: str) -> list[str]:
        """Configured APIs with this access policy (e.g. "workspace_knowledge")."""
        regs = {r.api_id: r for r in self._config.api_registrations}
        regs.update({a: e.registration for a, e in self._apis.items()})
        return [a for a, r in regs.items() if r.access == policy]

    def add_api(self, api_id: str, tools: list[dict], client, name: str = "", **fields) -> None:
        """Register an API from ready-made tool definitions and a client (anything with ``call_tool``),
        without loading an OpenAPI description: for embedding MARS with your own client, and for tests.
        Its settings are the configured registration with this id, if any, plus ``fields``
        (APIRegistration field names, e.g. transforms=[...])."""
        configured = next((r for r in self._config.api_registrations if r.api_id == api_id), None)
        reg = replace(configured) if configured else APIRegistration(api_id=api_id, name=name or api_id)
        if name:
            reg.name = name
        for k, v in fields.items():
            if not hasattr(reg, k):
                raise TypeError(f"add_api: unknown field {k!r}")
            setattr(reg, k, v)
        entry = APIEntry(reg)
        entry.tools = [{"description": "", "input_schema": {"type": "object", "properties": {}}, **t,
                        "_api_id": t.get("_api_id") or api_id} for t in tools]
        entry.tool_map = {t["name"]: t for t in entry.tools}
        entry.client = client
        entry.healthy = True
        self._apis[api_id] = entry
        self._unavailable.pop(api_id, None)
        self._build_tool_map()
        self._initialized = True

    def get_api(self, api_id: str) -> Optional[APIEntry]:
        return self._apis.get(api_id)

    def get_tools(self, api_id: str) -> list[dict]:
        """Get tools for a specific API."""
        entry = self._apis.get(api_id)
        if entry and entry.registration.enabled:
            return entry.tools
        return []

    def get_client(self, api_id: str) -> Optional[ApiClient]:
        """Get the client for a specific API."""
        entry = self._apis.get(api_id)
        return entry.client if entry else None

    def resolve_tool(self, tool_name: str) -> Optional[tuple[ApiClient, dict]]:
        """Look up a tool name → (client, tool_def)."""
        entry = self._global_tool_map.get(tool_name)
        if entry is None:
            return None
        api_id, tool_def = entry
        client = self.get_client(api_id)
        if client is None:
            return None
        return (client, tool_def)

    def tool_api_id(self, tool_name: str) -> Optional[str]:
        """Return the api_id a tool belongs to."""
        entry = self._global_tool_map.get(tool_name)
        return entry[0] if entry else None

    async def initialize(self) -> dict:
        """
        Load specs and build tools for all registered APIs.
        Returns a summary dict: {api_id: {"tools": N, "status": "ok"|"error", ...}}
        """
        async with self._init_lock:
            if self._initialized:
                return self._summary()

            registrations = self._config.api_registrations

            for reg in registrations:
                if not reg.enabled:
                    logger.info(f"API '{reg.api_id}' disabled — skipping")
                    self._unavailable[reg.api_id] = {"name": reg.name or reg.api_id, "reason": "disabled"}
                    continue
                if reg.unavailable_reason:
                    logger.warning(f"API '{reg.api_id}' skipped: {reg.unavailable_reason}")
                    self._unavailable[reg.api_id] = {"name": reg.name or reg.api_id, "reason": reg.unavailable_reason}
                    continue
                entry = APIEntry(reg)
                try:
                    await self._init_api(entry)
                    self._apis[reg.api_id] = entry
                    logger.info(f"API '{reg.api_id}' initialized: {len(entry.tools)} tools")
                except Exception as e:
                    logger.error(f"Failed to initialize API '{reg.api_id}': {e}")
                    entry.healthy = False
                    self._apis[reg.api_id] = entry

            self._build_tool_map()
            self._initialized = True
            return self._summary()

    def _build_tool_map(self) -> None:
        """Map every tool name to its API, keeping the first on a name collision."""
        self._global_tool_map.clear()
        for api_id, entry in self._apis.items():
            for tool in entry.tools:
                name = tool["name"]
                if name in self._global_tool_map:
                    existing_api = self._global_tool_map[name][0]
                    logger.warning(
                        f"Tool name collision: '{name}' exists in both "
                        f"'{existing_api}' and '{api_id}' — keeping '{existing_api}'"
                    )
                else:
                    self._global_tool_map[name] = (api_id, tool)

    async def _init_api(self, entry: APIEntry):
        """Load spec, build tools, create client for one API."""
        reg = entry.registration

        # Load OpenAPI spec (prefer remote for live connectivity, fall back to local)
        spec = None
        if reg.openapi_url:
            try:
                spec = await asyncio.to_thread(load_openapi_spec, reg.openapi_url)
                logger.info(f"[{reg.api_id}] Loaded remote OpenAPI spec from {reg.openapi_url}")
            except Exception as e:
                logger.warning(f"[{reg.api_id}] Remote spec failed ({e}), trying local file...")

        if spec is None and reg.openapi_file:
            # Resolve relative to working dir or the package dir
            path = reg.openapi_file
            if not os.path.isabs(path):
                # Try relative to the mars package directory
                pkg_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                candidates = [
                    path,
                    os.path.join(pkg_dir, path),
                    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", path),
                ]
                for candidate in candidates:
                    if os.path.exists(candidate):
                        path = candidate
                        break
            spec = await asyncio.to_thread(load_openapi_spec_file, path)
            logger.info(f"[{reg.api_id}] Loaded local OpenAPI spec from {path}")

        if spec is None:
            raise ValueError(f"No OpenAPI spec available for '{reg.api_id}'")

        entry.spec = spec

        # Resolve $ref pointers (needed for OAS 3.1 specs like Cardano KB)
        resolved = resolve_refs(spec)

        # Build tools with namespace prefix
        tools = build_tool_definitions(
            resolved,
            excluded_operations=reg.excluded_operations,
            approved_operations=reg.approved_operations,
            included_tags=reg.included_tags,
            namespace=reg.api_id,
            api_id=reg.api_id,
            resolve_references=False,  # already resolved above
        )

        entry.tools = tools
        entry.tool_map = {t["name"]: t for t in tools}

        # Create API client
        entry.client = ApiClient(
            base_url=reg.base_url,
            api_key=reg.api_key,
            timeout=reg.request_timeout,
            max_per_minute=reg.max_requests_per_minute,
            auth_header_name=reg.auth_header_name,
            auth_header_value_prefix=reg.auth_header_value_prefix,
            api_id=reg.api_id,
            extra_headers=reg.extra_headers,
            max_log_entries=self._config.max_call_log_entries,
            access_policy=reg.access,
            key_by_tier=reg.key_by_tier,
        )

        entry.healthy = True

    async def health_check(self, api_id: str) -> dict:
        """Check connectivity for a specific API. Returns {"status": ..., "detail": ...}."""
        entry = self._apis.get(api_id)
        if entry is None:
            return {"status": "not_registered", "detail": f"API '{api_id}' not in registry"}
        if not entry.registration.enabled:
            return {"status": "disabled", "detail": f"API '{api_id}' is disabled"}
        if entry.client is None:
            return {"status": "no_client", "detail": f"API '{api_id}' has no client"}
        if not entry.registration.base_url:
            return {"status": "not_configured", "detail": f"API '{api_id}' has no base_url configured"}

        try:
            # The configured health URL or path; without one, any answer below 500 from the base URL.
            reg = entry.registration
            url = reg.health_url or f"{reg.base_url}{reg.health_path}"
            resp = await entry.client._client.get(url, headers=reg.extra_headers or None, timeout=5)
            entry.healthy = resp.status_code < 500
            return {
                "status": "ok" if entry.healthy else "unhealthy",
                "status_code": resp.status_code,
            }
        except Exception as e:
            entry.healthy = False
            return {"status": "unreachable", "detail": str(e)}

    def _summary(self) -> dict:
        """Summarize initialization status."""
        result = {}
        for api_id, entry in self._apis.items():
            reg = entry.registration
            result[api_id] = {
                "name": reg.name,
                "enabled": reg.enabled,
                "tools_loaded": len(entry.tools),
                "has_client": entry.client is not None,
                "has_base_url": bool(reg.base_url),
                "healthy": entry.healthy,
                "spec_source": "remote" if entry.spec and reg.openapi_url else "local" if entry.spec else "none",
            }
        return result

    async def close(self):
        """Close all API clients."""
        for entry in self._apis.values():
            if entry.client:
                await entry.client.close()
