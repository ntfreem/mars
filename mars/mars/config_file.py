"""Load MARS's APIs from a YAML config file (spec 001, step 2).

    agent:
      name: Cardano assistant
      model: claude-sonnet-5-5          # default when omitted
      max_tool_rounds: 10
    apis:
      - id: gridscan
        name: Gridscan API
        description: Cardano blockchain data ...
        base_url: https://ada.api.gridscan.io
        openapi: https://ada.api.gridscan.io/api/openapi.json   # a URL, a file, or {url: ..., file: ...}
        auth: {header: x-project-id, key: "${GRIDSCAN_API_KEY}"}

Secrets are never written in the file: ``${VAR}`` is replaced from the environment, ``${VAR:-default}`` falls
back to ``default``. An API whose required variable is missing (unset or empty) is skipped and reported as
unavailable; a missing variable in the ``agent`` section is an error. Relative file paths are relative to the
config file. Unknown keys are errors that name the field.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

from mars.config import AgentConfig, APIRegistration

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_API_ID = re.compile(r"^[a-z][a-z0-9_]{0,30}$")

AGENT_KEYS = {"name", "model", "max_tokens", "temperature", "max_tool_rounds", "instructions"}
API_KEYS = {"id", "name", "description", "enabled", "base_url", "openapi", "auth", "headers", "operations",
            "rate_limit_per_minute", "timeout", "health"}
# In the spec's config format but not built yet: refused, so nobody thinks they already work.
PLANNED = {"agent": {"plugins": 3, "routing": 4},
           "api": {"companions": 3, "transforms": 3, "priority_operations": 3, "instructions": 3, "access": 3,
                   "match": 4}}
_TRUE, _FALSE = {"true", "1", "yes", "on"}, {"false", "0", "no", "off"}


class ConfigError(ValueError):
    """The config file can't be used; the message names the file and field."""


def _sub(value: Any, missing: list) -> Any:
    """Replace ${VAR} / ${VAR:-default} in every string, recording variables that are missing."""
    if isinstance(value, str):
        def repl(m):
            got = os.environ.get(m.group(1), "")
            if got:
                return got
            if m.group(2) is not None:
                return m.group(2)
            missing.append(m.group(1))
            return ""
        return _VAR.sub(repl, value)
    if isinstance(value, list):
        return [_sub(v, missing) for v in value]
    if isinstance(value, dict):
        return {k: _sub(v, missing) for k, v in value.items()}
    return value


def _check_keys(where: str, data: dict, allowed: set, planned: dict) -> None:
    for key in data:
        if key in planned:
            raise ConfigError(f"{where}.{key}: not available yet (spec 001, step {planned[key]})")
        if key not in allowed:
            raise ConfigError(f"{where}.{key}: unknown field (allowed: {', '.join(sorted(allowed))})")


def _mapping(where: str, value: Any) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: must be a mapping")
    return value


def _str_list(where: str, value: Any) -> list:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{where}: must be a list of names")
    return list(value)


def _bool(where: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
        return value.strip().lower() in _TRUE
    raise ConfigError(f"{where}: must be true or false (got {value!r})")


def _int(where: str, value: Any, low: int = 1) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: must be a whole number (got {value!r})") from None
    if n < low:
        raise ConfigError(f"{where}: must be at least {low}")
    return n


def _path(base: Path, value: str) -> str:
    p = Path(value)
    return str(p if p.is_absolute() else (base / p).resolve())


def _api(where: str, raw: Any, base: Path) -> APIRegistration:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a mapping")
    _check_keys(where, raw, API_KEYS, PLANNED["api"])
    api_id = raw.get("id")
    if not isinstance(api_id, str) or not _API_ID.match(api_id):
        raise ConfigError(f"{where}.id: required; lowercase letters, digits and _, starting with a letter (got {api_id!r})")
    where = f"apis[{api_id}]"
    for required in ("base_url", "openapi"):
        if required not in raw:
            raise ConfigError(f"{where}.{required}: required")

    missing: list = []
    data = _sub({k: v for k, v in raw.items() if k != "id"}, missing)
    reg = APIRegistration(api_id=api_id, name=str(data.get("name") or api_id),
                          description=str(data.get("description") or ""))
    reg.enabled = _bool(f"{where}.enabled", data["enabled"]) if "enabled" in data else True

    reg.base_url = str(data.get("base_url") or "").rstrip("/")

    spec = data.get("openapi")
    if isinstance(spec, str):
        spec = {"url": spec} if spec.startswith(("http://", "https://")) else {"file": spec}
    spec = _mapping(f"{where}.openapi", spec)
    _check_keys(f"{where}.openapi", spec, {"url", "file"}, {})
    reg.openapi_url = str(spec.get("url") or "")
    reg.openapi_file = _path(base, spec["file"]) if spec.get("file") else ""

    auth = _mapping(f"{where}.auth", data.get("auth"))
    _check_keys(f"{where}.auth", auth, {"header", "key", "prefix"}, {})
    reg.auth_header_name = str(auth.get("header") or "")
    reg.api_key = str(auth.get("key") or "")
    reg.auth_header_value_prefix = str(auth.get("prefix") or "")
    if reg.api_key and not reg.auth_header_name:
        raise ConfigError(f"{where}.auth.header: required when auth.key is set")

    headers = _mapping(f"{where}.headers", data.get("headers"))
    reg.extra_headers = {str(k): str(v) for k, v in headers.items()}

    ops = _mapping(f"{where}.operations", data.get("operations"))
    _check_keys(f"{where}.operations", ops, {"allow", "exclude", "tags"}, {})
    reg.approved_operations = _str_list(f"{where}.operations.allow", ops["allow"]) if "allow" in ops else None
    reg.excluded_operations = _str_list(f"{where}.operations.exclude", ops.get("exclude"))
    reg.included_tags = _str_list(f"{where}.operations.tags", ops["tags"]) if "tags" in ops else None

    if "rate_limit_per_minute" in data:
        reg.max_requests_per_minute = _int(f"{where}.rate_limit_per_minute", data["rate_limit_per_minute"])
    if "timeout" in data:
        reg.request_timeout = _int(f"{where}.timeout", data["timeout"])

    health = _mapping(f"{where}.health", data.get("health"))
    _check_keys(f"{where}.health", health, {"url", "path"}, {})
    reg.health_url = str(health.get("url") or "")
    reg.health_path = str(health.get("path") or "")

    if missing:
        reg.unavailable_reason = "not configured: " + ", ".join(sorted(set(missing))) + " not set"
    elif not reg.base_url:
        raise ConfigError(f"{where}.base_url: required")
    elif not reg.openapi_url and not reg.openapi_file:
        raise ConfigError(f"{where}.openapi: needs a url or a file")
    return reg


def load_config(path: str | os.PathLike, base: AgentConfig | None = None) -> AgentConfig:
    """Read a MARS config file into an AgentConfig. ``base`` supplies values the file doesn't set (for
    example the Anthropic key, which stays in the environment)."""
    file = Path(path)
    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"{file}: can't read it ({e.strerror})") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"{file}: not valid YAML ({e})") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{file}: must be a mapping with 'apis' (and optionally 'agent')")
    _check_keys(str(file.name), raw, {"agent", "apis"}, {})

    cfg = base or AgentConfig()
    agent = _mapping("agent", raw.get("agent"))
    _check_keys("agent", agent, AGENT_KEYS, PLANNED["agent"])
    missing: list = []
    agent = _sub(agent, missing)
    if missing:
        raise ConfigError(f"agent: {', '.join(sorted(set(missing)))} not set")
    if agent.get("name"):
        cfg.agent_name = str(agent["name"])
    if agent.get("model"):
        cfg.model = str(agent["model"])
    if "max_tokens" in agent:
        cfg.max_tokens = _int("agent.max_tokens", agent["max_tokens"])
    if "temperature" in agent:
        try:
            cfg.temperature = float(agent["temperature"])
        except (TypeError, ValueError):
            raise ConfigError(f"agent.temperature: must be a number (got {agent['temperature']!r})") from None
    if "max_tool_rounds" in agent:
        cfg.max_tool_calls_per_turn = _int("agent.max_tool_rounds", agent["max_tool_rounds"])
    if agent.get("instructions"):
        cfg.system_prompt = str(agent["instructions"])

    apis = raw.get("apis")
    if not isinstance(apis, list) or not apis:
        raise ConfigError("apis: required, a list with at least one API")
    regs, seen = [], set()
    for i, item in enumerate(apis):
        reg = _api(f"apis[{i}]", item, file.parent.resolve())
        if reg.api_id in seen:
            raise ConfigError(f"apis[{reg.api_id}]: the id is used twice")
        seen.add(reg.api_id)
        regs.append(reg)
    cfg.api_registrations = regs
    return cfg
