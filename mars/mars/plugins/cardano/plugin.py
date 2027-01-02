"""The cardano plug-in: Cardano identifiers, their memory, and the chain API's result transforms.

Switched on with ``plugins: [cardano]`` (option ``chain_api``: the API with GridScan's endpoints, default
"gridscan"). It provides:
- a checked note on every identifier in the user's message (bech32 prefixes and checksums; a 64-hex hash is
  looked up on the chain API to tell a transaction from a block), and /api/identify;
- identifier memory, so "that address" and "the tx ending 92b" resolve, and shortened identifiers in a reply
  are written in full;
- the "never-used address" rule: the chain API's 404 on a valid address is an answer, not an error;
- the ``unix_times_utc`` and ``cardano_token_amounts`` transforms.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from mars import access
from mars.plugins import Plugin
from mars.plugins.cardano import identifiers
from mars.plugins.cardano.memory import (CardanoMemory, expand_shortened, extract_identifiers,
                                         remember_api_result, resolve_partial_references)
from mars.plugins.cardano.transforms import with_amounts, with_utc_times

logger = logging.getLogger("mars")

# Transaction and block hashes look the same (64 hex), so a pasted one is looked up to see which it is:
# GridScan's transaction endpoint first, then its block endpoint. At most this many per message.
HASH_PROBES = (("tx_hash", "/api/txs/{hash}"), ("block_hash", "/api/blocks/{hash_or_number}"))
MAX_HASH_PROBES = 3


NO_HISTORY_MESSAGE = (
    "This is a valid Cardano {label}, but it has no transactions on chain yet: GridScan has no record of it "
    "because it has never been used. Tell the user plainly that it has no transaction history (nothing received, "
    "no balance); this is not an error, so don't mention HTTP codes. If they asked about the Midnight Glacier Drop "
    "or NIGHT redemption, still check its redemption (thaw) schedule with midnight_getThawSchedule: that doesn't "
    "depend on on-chain history.")


def _unused_identifier(arguments: dict) -> dict | None:
    """The answer for a GridScan 404 on a valid address or stake address: it has never been used."""
    for name in ("address", "stake_address"):
        value = arguments.get(name) if isinstance(arguments, dict) else None
        if not isinstance(value, str):
            continue
        ident = identifiers.classify(value)
        if ident.valid and ident.kind in ("payment_address", "stake_address", "byron_address"):
            return {"no_history": True, name: value, "transactions": 0,
                    "message": NO_HISTORY_MESSAGE.format(
                        label=ident.label.removeprefix("a ").removeprefix("Cardano ").split(",")[0])}
    return None


class CardanoPlugin(Plugin):
    name = "cardano"
    options = frozenset({"chain_api"})
    transforms = {"unix_times_utc": with_utc_times, "cardano_token_amounts": with_amounts}

    @property
    def chain_api(self) -> str:
        return self.options_set.get("chain_api") or "gridscan"

    def _state(self, session_id: str) -> CardanoMemory:
        return self.agent._context.get_memory(session_id).plugins[self.name]

    # --- session state --------------------------------------------------------------------------
    def new_state(self) -> CardanoMemory:
        return CardanoMemory()

    def state_dict(self, state: CardanoMemory | None) -> dict:
        return (state or CardanoMemory()).to_dict()

    def observe(self, state: CardanoMemory | None, text: str, role: str) -> None:
        if state is None:
            return
        # The reply mentions many identifiers in passing (the stake key, a source tx); the
        # entity the user means by "that transaction" is the one last asked or looked up.
        extract_identifiers(state, text, set_last=(role != "assistant"))

    def remember(self, state, api_id, tool_name, arguments, payload) -> None:
        if state is not None:
            remember_api_result(state, tool_name, arguments, payload)

    def expand_references(self, state, text: str) -> str:
        return expand_shortened(state, text) if state is not None else text

    def on_not_found(self, api_id: str, tool_name: str, arguments: dict) -> dict | None:
        # The chain API has no record of an address that has never been used: that's an answer, not an error.
        return _unused_identifier(arguments) if api_id == self.chain_api else None

    # --- the user's message ---------------------------------------------------------------------
    async def inspect_message(self, session_id: str, text: str) -> str:
        return self._partial_reference_note(self._state(session_id), text) + await self._identifier_note(session_id, text)

    def _partial_reference_note(self, state: CardanoMemory, message: str) -> str:
        """Resolve "the tx ending 92b" / "43ab5bc9...7d6192b" to full identifiers the session
        knows, so the model uses the real value instead of guessing one."""
        refs = resolve_partial_references(state, message)
        if not refs:
            return ""
        lines = ["", "", "## Partial identifiers in this message"]
        for r in refs:
            m = r["matches"]
            if len(m) == 1:
                lines.append(f'- "{r["written"]}" is {m[0]["kind"]} {m[0]["value"]} (from {m[0]["source"]}). Use this full value.')
            elif m:
                lines.append(f'- "{r["written"]}" matches {len(m)} remembered identifiers: '
                             + ", ".join(x["value"] for x in m[:5]) + (" …" if len(m) > 5 else "")
                             + ". Use them only if the user means all of them; otherwise ask which one.")
            else:
                lines.append(f'- "{r["written"]}" matches nothing remembered in this session. Do not guess the rest of it: '
                             "call the endpoint that listed it again (for example the address's transactions) and find "
                             "the full value there, or ask the user for it.")
        return "\n".join(lines)

    def _chain_get_tool(self, path: str) -> tuple[Any, dict | None]:
        """(client, tool_def) for the chain API's GET endpoint at path, or (None, None) when it isn't loaded."""
        from mars import workspace_apis
        registry = self.agent.registry
        client = self.agent.client_for(self.chain_api, workspace_apis.current.get())  # the workspace's own key
        if client is None:
            return None, None
        for t in registry.get_tools(self.chain_api):
            if t.get("_path") == path and t.get("_method") == "GET":
                return client, t
        return None, None

    async def _probe_hash(self, value: str) -> tuple[str | None, str]:
        """What a 64-hex hash is on chain: ("tx_hash" | "block_hash", how it was found), or (None, why not)."""
        tried = False
        for kind, path in HASH_PROBES:
            client, tool = self._chain_get_tool(path)
            if not client:
                continue
            tried = True
            param = re.search(r"\{(\w+)\}", path).group(1)
            r = await client.call_tool(tool, {param: value})
            if r.get("success"):
                return kind, f"GET {path}"
            if r.get("status_code") not in (400, 404):
                return None, f"not looked up: GridScan returned HTTP {r.get('status_code')}"
        if not tried:
            return None, "not looked up: GridScan isn't available"
        return None, ("GridScan has no transaction or block with this hash: it may be from a testnet, not on "
                      "chain yet, or mistyped")

    async def identify(self, text: str, session_id: str | None = None, probe: bool = True) -> list:
        """The identifiers in text, each saying what it really is. A valid 64-hex hash is looked up
        (transaction, then block) when the caller may use GridScan; what a lookup settles is
        remembered for the session, so the same hash isn't looked up twice."""
        idents = identifiers.find_identifiers(text)
        memory = self._state(session_id) if session_id else None
        acc = access.current.get()
        can_probe = probe and (acc is None or self.chain_api in acc.apis)
        probes = 0
        for ident in idents:
            if ident.kind != "hash" or not ident.valid:
                continue
            known = memory.checked_hashes.get(ident.value) if memory else None
            if not known and memory and memory.seen_as_block_hash(ident.value):
                known = "block_hash"
            if known:
                ident.kind = known
                continue
            if not can_probe or probes >= MAX_HASH_PROBES:
                ident.details["lookup"] = "not looked up, so which one it is isn't known"
                continue
            probes += 1
            try:
                kind, how = await self._probe_hash(ident.value)
            except Exception as e:
                kind, how = None, f"not looked up: {type(e).__name__}"
            if kind:
                ident.kind = kind
                ident.details["found_by"] = how
                if memory:
                    memory.set_hash_kind(ident.value, kind)
            else:
                ident.details["lookup"] = how
        return idents

    async def _identifier_note(self, session_id: str, message: str) -> str:
        """What each identifier in the user's message really is, for the system prompt ("" if none)."""
        try:
            return identifiers.note(await self.identify(message, session_id))
        except Exception as e:
            logger.warning(f"Identifier check failed: {type(e).__name__}: {e}")
            return ""
