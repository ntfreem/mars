"""Load MARS's APIs from a YAML config file (spec 001).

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
from mars.plugins import parse_plugins, transform_names

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_API_ID = re.compile(r"^[a-z][a-z0-9_]{0,30}$")

AGENT_KEYS = {"name", "model", "max_tokens", "temperature", "max_tool_rounds", "instructions", "plugins",
              "routing"}
API_KEYS = {"id", "name", "description", "enabled", "base_url", "openapi", "auth", "headers", "operations",
            "rate_limit_per_minute", "timeout", "health", "instructions", "priority_operations", "companions",
            "transforms", "access", "match", "weak_match"}
ROUTING_MODES = ("auto", "fixed")
ACCESS_POLICIES = {"workspace_knowledge"}
TIERS = ("public", "full")
BUNDLED_CARDANO = Path(__file__).resolve().parents[1] / "config" / "cardano.yaml"
_TRUE, _FALSE = {"true", "1", "yes", "on"}, {"false", "0", "no", "off"}


class ConfigError(ValueError):
    """The config file can't be used; the message names the file and field."""


def _sub(value: Any, missing: list, env=None) -> Any:
    """Replace ${VAR} / ${VAR:-default} in every string, recording variables that are missing."""
    env = os.environ if env is None else env
    if isinstance(value, str):
        def repl(m):
            got = env.get(m.group(1), "")
            if got:
                return got
            if m.group(2) is not None:
                return m.group(2)
            missing.append(m.group(1))
            return ""
        return _VAR.sub(repl, value)
    if isinstance(value, list):
        return [_sub(v, missing, env) for v in value]
    if isinstance(value, dict):
        return {k: _sub(v, missing, env) for k, v in value.items()}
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


def _text(where: str, value: Any, base: Path) -> str:
    """Prompt text: a string, or {file: path} (relative to the config file)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict) and set(value) == {"file"} and isinstance(value["file"], str):
        try:
            return Path(_path(base, value["file"])).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ConfigError(f"{where}.file: can't read {value['file']} ({e.strerror})") from None
    raise ConfigError(f"{where}: must be text, or {{file: path}}")


def _patterns(where: str, value: Any) -> list:
    """Regular expressions (matched case-insensitively), checked here so a bad one names its field."""
    pats = _str_list(where, value)
    for i, p in enumerate(pats):
        try:
            re.compile(p)
        except re.error as e:
            raise ConfigError(f"{where}[{i}]: not a valid regular expression ({e})") from None
    return pats


def _routing(where: str, raw: Any, known: set) -> tuple[str, list, list]:
    """agent.routing: {mode: auto|fixed, apis: [...], together: [{apis: [...], match: [...]}]}."""
    raw = _mapping(where, raw)
    _check_keys(where, raw, {"mode", "apis", "together"}, {})
    mode = str(raw.get("mode") or "auto")
    if mode not in ROUTING_MODES:
        raise ConfigError(f"{where}.mode: must be one of {', '.join(ROUTING_MODES)} (got {mode!r})")
    apis = _str_list(f"{where}.apis", raw.get("apis"))
    for a in apis:
        if a not in known:
            raise ConfigError(f"{where}.apis: {a!r} is not an API in this file")
    if mode == "fixed" and not apis:
        raise ConfigError(f"{where}.apis: required with mode fixed")
    together = []
    if raw.get("together") is not None and not isinstance(raw["together"], list):
        raise ConfigError(f"{where}.together: must be a list of {{apis: [...], match: [...]}}")
    for i, rule in enumerate(raw.get("together") or []):
        w = f"{where}.together[{i}]"
        rule = _mapping(w, rule)
        _check_keys(w, rule, {"apis", "match"}, {})
        rule_apis = _str_list(f"{w}.apis", rule.get("apis"))
        if len(rule_apis) < 2 or any(a not in known for a in rule_apis):
            raise ConfigError(f"{w}.apis: two or more APIs in this file")
        match = _patterns(f"{w}.match", rule.get("match"))
        if not match:
            raise ConfigError(f"{w}.match: required")
        together.append({"apis": rule_apis, "match": match})
    return mode, apis, together


def _api(where: str, raw: Any, base: Path, env=None) -> APIRegistration:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a mapping")
    _check_keys(where, raw, API_KEYS, {})
    api_id = raw.get("id")
    if not isinstance(api_id, str) or not _API_ID.match(api_id):
        raise ConfigError(f"{where}.id: required; lowercase letters, digits and _, starting with a letter (got {api_id!r})")
    where = f"apis[{api_id}]"
    for required in ("base_url", "openapi"):
        if required not in raw:
            raise ConfigError(f"{where}.{required}: required")

    missing: list = []
    data = _sub({k: v for k, v in raw.items() if k != "id"}, missing, env)
    key_missing: list = []                          # the variables missing from the key alone
    raw_auth = raw.get("auth")
    _sub(raw_auth.get("key") if isinstance(raw_auth, dict) else None, key_missing, env)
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
    _check_keys(f"{where}.auth", auth, {"header", "key", "prefix", "key_by_tier"}, {})
    reg.auth_header_name = str(auth.get("header") or "")
    reg.api_key = str(auth.get("key") or "")
    reg.auth_header_value_prefix = str(auth.get("prefix") or "")
    tiers = _mapping(f"{where}.auth.key_by_tier", auth.get("key_by_tier"))
    _check_keys(f"{where}.auth.key_by_tier", tiers, set(TIERS), {})
    reg.key_by_tier = {t: str(k) for t, k in tiers.items() if k}
    if (reg.api_key or tiers) and not reg.auth_header_name:
        raise ConfigError(f"{where}.auth.header: required when a key is set")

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
    _check_keys(f"{where}.health", health, {"url", "path", "auth_check"}, {})
    reg.health_url = str(health.get("url") or "")
    reg.health_path = str(health.get("path") or "")
    reg.auth_check = str(health.get("auth_check") or "")

    reg.instructions = _text(f"{where}.instructions", data.get("instructions"), base)
    if "priority_operations" in data:
        reg.priority_operations = _str_list(f"{where}.priority_operations", data["priority_operations"])
    reg.companions = _str_list(f"{where}.companions", data.get("companions"))
    reg.transforms = _str_list(f"{where}.transforms", data.get("transforms"))
    reg.access = str(data.get("access") or "")
    if reg.access and reg.access not in ACCESS_POLICIES:
        raise ConfigError(f"{where}.access: unknown policy {reg.access!r} (known: {', '.join(sorted(ACCESS_POLICIES))})")
    reg.match = _patterns(f"{where}.match", raw.get("match"))          # not ${VAR}-substituted
    reg.weak_match = _patterns(f"{where}.weak_match", raw.get("weak_match"))
    if reg.key_by_tier and not reg.access:
        raise ConfigError(f"{where}.auth.key_by_tier: needs an access policy (access: workspace_knowledge)")

    if missing and set(missing) <= set(key_missing) and reg.auth_header_name and not reg.key_by_tier \
            and not reg.access:
        # Only the key is missing: loaded without one, for workspaces that send their own (spec 002 amendment).
        reg.workspace_key_only = ", ".join(sorted(set(key_missing)))
        missing = []
    if missing:
        reg.unavailable_reason = "not configured: " + ", ".join(sorted(set(missing))) + " not set"
    elif not reg.base_url:
        raise ConfigError(f"{where}.base_url: required")
    elif not reg.openapi_url and not reg.openapi_file:
        raise ConfigError(f"{where}.openapi: needs a url or a file")
    return reg


def load_config(path: str | os.PathLike, base: AgentConfig | None = None, env=None,
                agent_settings: bool = True) -> AgentConfig:
    """Read a MARS config file into an AgentConfig. ``base`` supplies values the file doesn't set (for
    example the Anthropic key, which stays in the environment). ``env`` replaces os.environ for ${VAR};
    with ``agent_settings=False`` only the APIs, plug-ins and (when ``base`` has none) the instructions
    are taken from the file."""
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
    _check_keys("agent", agent, AGENT_KEYS, {})
    missing: list = []
    agent = _sub(agent, missing, env)
    if missing:
        raise ConfigError(f"agent: {', '.join(sorted(set(missing)))} not set")
    try:
        plugins = parse_plugins(agent.get("plugins"))
    except ValueError as e:
        raise ConfigError(f"agent.plugins: {e}") from None
    cfg.plugins = [{n: o} if o else n for n, o in plugins]
    instructions = _text("agent.instructions", agent.get("instructions"), file.parent.resolve())
    if instructions and (agent_settings or not cfg.system_prompt):
        cfg.system_prompt = instructions
    agent_raw_routing = agent.get("routing")
    if not agent_settings:
        agent = {}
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

    apis = raw.get("apis")
    if not isinstance(apis, list) or not apis:
        raise ConfigError("apis: required, a list with at least one API")
    regs, seen = [], set()
    for i, item in enumerate(apis):
        reg = _api(f"apis[{i}]", item, file.parent.resolve(), env)
        if reg.api_id in seen:
            raise ConfigError(f"apis[{reg.api_id}]: the id is used twice")
        seen.add(reg.api_id)
        regs.append(reg)
    known_transforms = transform_names(cfg.plugins)
    for reg in regs:
        for c in reg.companions:
            if c not in seen or c == reg.api_id:
                raise ConfigError(f"apis[{reg.api_id}].companions: {c!r} is not another API in this file")
        for t in reg.transforms:
            if t not in known_transforms:
                raise ConfigError(f"apis[{reg.api_id}].transforms: unknown transform {t!r} (available: "
                                  f"{', '.join(sorted(known_transforms))}; plug-ins add more)")
    for name, options in plugins:
        chain = options.get("chain_api")
        if chain is not None and chain not in seen:
            raise ConfigError(f"agent.plugins: {name}.chain_api: {chain!r} is not an API in this file")
    mode, fixed, together = _routing("agent.routing", agent_raw_routing, seen)
    cfg.routing_together = together
    if agent_settings:
        cfg.routing_mode, cfg.routing_apis = mode, fixed
    cfg.api_registrations = regs
    return cfg


# The old environment variables (before MARS_CONFIG) and their names in config/cardano.yaml.
LEGACY_NAMES = {"CARDANO_KB_BASE_URL": "BRIDGEBOT_KB_URL", "CARDANO_KB_API_KEY": "BRIDGEBOT_KB_API_KEY",
                "CARDANO_KB_OPENAPI_URL": "BRIDGEBOT_KB_OPENAPI_URL", "CARDANO_KB_OPENAPI_FILE": "BRIDGEBOT_KB_OPENAPI_FILE",
                "CARDANO_KB_API_KEY_PUBLIC": "BRIDGEBOT_KB_API_KEY_PUBLIC",
                "CARDANO_KB_API_KEY_FULL": "BRIDGEBOT_KB_API_KEY_FULL"}


# AGENT_API_ROUTING_MODE's values before step 4, as fixed API lists.
LEGACY_ROUTING_MODES = {"gridscan_only": ["gridscan"], "cardano_kb_only": ["bridgebot_kb"],
                        "bridgebot_kb_only": ["bridgebot_kb"], "both": ["gridscan", "bridgebot_kb"]}


def legacy_config(base: AgentConfig) -> AgentConfig:
    """The deprecated setup without a config file: the bundled config/cardano.yaml, with the old
    environment variable names and the Gridscan settings of AgentConfig. Removed one release after
    MARS_CONFIG (spec 001)."""
    env = dict(os.environ)
    for old, new in LEGACY_NAMES.items():
        if env.get(old) and not env.get(new):
            env[new] = env[old]
    if env.get("CARDANO_KB_OPENAPI_FILE"):          # it was relative to the working directory
        env["BRIDGEBOT_KB_OPENAPI_FILE"] = str(Path(env["CARDANO_KB_OPENAPI_FILE"]).resolve())
    # The knowledge base loaded only when switched on or given a key.
    on = os.environ.get("CARDANO_KB_API_ENABLED", "false").lower() in ("true", "1", "yes")
    env["BRIDGEBOT_KB_ENABLED"] = "true" if (on or os.environ.get("CARDANO_KB_API_KEY")) else "false"
    if base.gridscan_api_key:                       # unset: Gridscan is reported as not configured
        env["GRIDSCAN_API_KEY"] = base.gridscan_api_key
    env["GRIDSCAN_BASE_URL"] = base.gridscan_base_url
    cfg = load_config(BUNDLED_CARDANO, base=base, env=env, agent_settings=False)
    for reg in cfg.api_registrations:
        if reg.api_id == "gridscan":                # AgentConfig's old Gridscan fields still apply
            reg.openapi_url = base.openapi_spec_url
            reg.max_requests_per_minute = base.max_requests_per_minute
            reg.request_timeout = base.request_timeout
            reg.excluded_operations = list(base.excluded_endpoints)
            reg.included_tags = base.included_tags
    fixed = LEGACY_ROUTING_MODES.get(base.routing_mode)
    if fixed:                                       # AGENT_API_ROUTING_MODE's old values
        cfg.routing_mode, cfg.routing_apis = "fixed", list(fixed)
    elif base.routing_mode not in ROUTING_MODES:
        cfg.routing_mode = "auto"
    return cfg
