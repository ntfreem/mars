"""Cardano identifier memory for a session (the cardano plug-in).

Remembers the addresses, hashes, pool and DRep IDs a conversation mentions and that API results show, so
"that address" or "the tx ending 92b" can be resolved, and shortened identifiers in a reply written in full.
Moved here unchanged from context.py (spec 001, step 3).
"""
import re
from dataclasses import dataclass, field
from typing import Any


# Regex patterns for Cardano identifiers
PATTERNS = {
    "stake_address": re.compile(r'\bstake1[a-z0-9]{50,60}\b'),
    "payment_address": re.compile(r'\baddr1[a-z0-9]{50,110}\b'),
    "pool_id": re.compile(r'\bpool1[a-z0-9]{50,60}\b'),
    "drep_id": re.compile(r'\bdrep(?:_script)?1[a-z0-9]{50,60}\b'),
    "tx_hash": re.compile(r'\b[a-f0-9]{64}\b'),
    "asset_unit": re.compile(r'\b[a-f0-9]{56}[a-f0-9]+\b'),
    "epoch": re.compile(r'\bepoch\s+(\d+)\b', re.IGNORECASE),
    "block_number": re.compile(r'\bblock\s+#?(\d+)\b', re.IGNORECASE),
}


SEEN_LIMIT = 500        # full identifiers remembered from API results, per session
SEEN_IN_PROMPT = 25     # of those, listed in the system prompt

# Whole-value identifiers in API results.
_FULL_ID = {
    "stake_address": re.compile(r'stake1[a-z0-9]{50,60}'),
    "payment_address": re.compile(r'addr1[a-z0-9]{50,110}'),
    "pool_id": re.compile(r'pool1[a-z0-9]{50,60}'),
    "drep_id": re.compile(r'drep(?:_script)?1[a-z0-9]{50,60}'),
    "hash": re.compile(r'[a-f0-9]{64}'),
}

# Partial references to an identifier in a user message.
_FRAG = r'([a-z0-9_]{3,})'
_PARTIAL = [
    ("prefix_suffix", re.compile(r'(?<![a-z0-9_])([a-z0-9_]{4,})\s?(?:\.{2,}|\u2026)\s?([a-z0-9]{3,})(?![a-z0-9])')),
    ("suffix", re.compile(r'\b(?:ending|ends|end)\s+(?:in\s+|with\s+)?(?:\.{2,}|\u2026)?' + _FRAG + r'\b')),
    ("prefix", re.compile(r'\b(?:starting|starts|start|beginning|begins)\s+(?:with\s+)?' + _FRAG + r'(?:\.{2,}|\u2026)?')),
]


def find_partial_references(text: str) -> list[tuple[str, str, str]]:
    """Partial identifiers in a message: (as written, prefix, suffix)."""
    low = text.lower()
    out = []
    for kind, rx in _PARTIAL:
        for m in rx.finditer(low):
            if kind == "prefix_suffix":
                pre, suf = m.group(1), m.group(2)
            elif kind == "suffix":
                pre, suf = "", m.group(1)
            else:
                pre, suf = m.group(1), ""
            frag = pre + suf
            # Only fragments that look like part of an identifier (hex, or bech32 with a digit).
            if not (re.fullmatch(r'[a-f0-9]+', frag) or (re.search(r'\d', frag) and re.fullmatch(r'[a-z0-9_]+', frag))):
                continue
            if any(o[1] == pre and o[2] == suf for o in out):
                continue
            out.append((m.group(0).strip(), pre, suf))
    return out


# Memory list for each identifier type. (Deriving the name by adding "s" made "tx_hashs", so
# transaction hashes were never remembered.)
_LIST_FOR = {
    "stake_address": "stake_addresses",
    "payment_address": "payment_addresses",
    "pool_id": "pool_ids",
    "drep_id": "drep_ids",
    "tx_hash": "tx_hashes",
    "block_hash": "block_hashes",
    "asset_unit": "asset_units",
    "epoch": "epochs",
    "block_number": "block_numbers",
}

# "block 9cda…", "block hash: `9cda…`": the word "block" shortly before a 64-hex hash.
_BLOCK_BEFORE = re.compile(r'\bblocks?\b(?:\s+hash(?:es)?)?\W{0,4}$', re.IGNORECASE)

# API result fields that hold a block hash.
_BLOCK_FIELDS = {"block", "block_hash", "previous_block", "next_block"}

_SHORTENED = re.compile(r'(?<![a-z0-9_])([a-z0-9_]{4,})(\.{2,}|\u2026)([a-z0-9]{3,})(?![a-z0-9])')


@dataclass
class CardanoMemory:
    """Remembered Cardano identifiers for one session."""
    stake_addresses: list[str] = field(default_factory=list)
    payment_addresses: list[str] = field(default_factory=list)
    pool_ids: list[str] = field(default_factory=list)
    drep_ids: list[str] = field(default_factory=list)
    tx_hashes: list[str] = field(default_factory=list)
    block_hashes: list[str] = field(default_factory=list)
    asset_units: list[str] = field(default_factory=list)
    epochs: list[int] = field(default_factory=list)
    block_numbers: list[int] = field(default_factory=list)
    last_entity_type: str = ""
    last_entity_value: str = ""
    # Full identifiers seen in API results: (value, kind, label), most recent first.
    # The model only ever sees a tool result during the turn it was fetched, so without
    # this a later "the tx ending 92b" can't be resolved to the full hash.
    seen: list = field(default_factory=list)
    # 64-hex hashes whose kind a GridScan lookup settled: value -> "tx_hash" or "block_hash"
    checked_hashes: dict = field(default_factory=dict)

    def add(self, entity_type: str, value: str | int, set_last: bool = True):
        """Add an identifier to memory, keeping most recent first.

        ``set_last=False`` remembers it without making it the last referenced entity (used for
        identifiers that only appear in the agent's own reply)."""
        target = getattr(self, _LIST_FOR.get(entity_type, ""), None)
        if target is not None:
            if value in target:
                target.remove(value)
            target.insert(0, value)
            # Keep last 10
            while len(target) > 10:
                target.pop()
        if set_last:
            self.last_entity_type = entity_type
            self.last_entity_value = str(value)

    def remember_seen(self, value: str, kind: str, label: str):
        """Remember a full identifier from an API result (most recent first, capped)."""
        self.seen = [s for s in self.seen if s[0] != value]
        self.seen.insert(0, (value, kind, label))
        del self.seen[SEEN_LIMIT:]

    # KB-specific helpers — bounded, most recent first, deduped

    def set_hash_kind(self, value: str, kind: str):
        """Record what a lookup found a 64-hex hash to be, and file it under that kind (it was filed
        as a tx hash when the user's message was read, unless the word "block" came before it)."""
        self.checked_hashes[value] = kind
        while len(self.checked_hashes) > 50:
            self.checked_hashes.pop(next(iter(self.checked_hashes)))
        for other in ("tx_hash", "block_hash"):
            target = getattr(self, _LIST_FOR[other])
            if other != kind and value in target:
                target.remove(value)
        was_last = self.last_entity_value == value
        self.add(kind, value, set_last=was_last)

    def seen_as_block_hash(self, value: str) -> bool:
        """Whether an API result showed this value as a block hash: a block field, or the "hash"
        of a block endpoint's result (not its transaction lists)."""
        for v, _kind, label in self.seen:
            if v != value:
                continue
            field, _, tool = label.partition(" from ")
            if field in _BLOCK_FIELDS:
                return True
            if field == "hash" and "_api_blocks" in tool and "txs" not in tool:
                return True
        return False

    def known_values(self) -> list[tuple[str, str, str]]:
        """Every full identifier this session knows: (value, kind, where it came from)."""
        out, have = [], set()
        for kind, values in (("stake_address", self.stake_addresses), ("payment_address", self.payment_addresses),
                             ("pool_id", self.pool_ids), ("drep_id", self.drep_ids), ("tx_hash", self.tx_hashes),
                             ("block_hash", self.block_hashes), ("asset_unit", self.asset_units)):
            for v in values:
                if v not in have:
                    have.add(v); out.append((v, kind, "conversation"))
        for v, kind, label in self.seen:
            if v not in have:
                have.add(v); out.append((v, kind, label))
        return out

    def summary(self) -> str:
        """The Cardano lines of the prompt's session context. Identifiers are always listed in full:
        a shortened one can't be used in an API call."""
        parts = []
        if self.stake_addresses:
            parts.append(f"Remembered stake addresses: {', '.join(self.stake_addresses[:5])}")
        if self.payment_addresses:
            parts.append(f"Remembered payment addresses: {', '.join(self.payment_addresses[:5])}")
        if self.pool_ids:
            parts.append(f"Remembered pool IDs: {', '.join(self.pool_ids[:5])}")
        if self.tx_hashes:
            parts.append(f"Remembered tx hashes: {', '.join(self.tx_hashes[:10])}")
        if self.block_hashes:
            parts.append(f"Remembered block hashes: {', '.join(self.block_hashes[:5])}")
        if self.drep_ids:
            parts.append(f"Remembered DRep IDs: {', '.join(self.drep_ids[:5])}")
        if self.asset_units:
            parts.append(f"Remembered assets: {', '.join(self.asset_units[:5])}")
        if self.last_entity_type:
            parts.append(f"Last referenced entity: {self.last_entity_type} = {self.last_entity_value}")
        if self.seen:
            recent = self.seen[:SEEN_IN_PROMPT]
            more = len(self.seen) - len(recent)
            parts.append("Identifiers from recent API results (full values, most recent first"
                         + (f"; {more} more remembered" if more > 0 else "") + "):\n"
                         + "\n".join(f"- {label}: {v}" for v, _kind, label in recent))
        return "\n".join(parts)

    def to_dict(self) -> dict:
        """As returned by /api/sessions/{id}/memory."""
        return {"stake_addresses": self.stake_addresses, "payment_addresses": self.payment_addresses,
                "pool_ids": self.pool_ids, "tx_hashes": self.tx_hashes, "block_hashes": self.block_hashes,
                "drep_ids": self.drep_ids, "asset_units": self.asset_units, "epochs": self.epochs,
                "block_numbers": self.block_numbers,
                "last_entity": {"type": self.last_entity_type, "value": self.last_entity_value}}


def extract_identifiers(memory: "CardanoMemory", text: str, set_last: bool = True,
                    hash_kind: str | None = None):
    """Scan text for Cardano identifiers and add them to session memory.

    Block and transaction hashes look the same (64 hex). ``hash_kind`` says which one a hash
    is when the caller knows; otherwise a hash just after the word "block" is a block hash."""
    add = memory.add
    if not set_last:
        def add(kind, value):
            memory.add(kind, value, set_last=False)

    for match in PATTERNS["stake_address"].finditer(text):
        add("stake_address", match.group())
    for match in PATTERNS["payment_address"].finditer(text):
        add("payment_address", match.group())
    for match in PATTERNS["pool_id"].finditer(text):
        add("pool_id", match.group())
    for match in PATTERNS["drep_id"].finditer(text):
        add("drep_id", match.group())
    for match in PATTERNS["tx_hash"].finditer(text):
        val = match.group()
        # Distinguish tx hashes from asset policy IDs (both 64 hex)
        # Policy IDs are part of asset units (longer), tx hashes stand alone
        if len(val) == 64:
            kind = hash_kind or ("block_hash" if memory.seen_as_block_hash(val)
                                 or _BLOCK_BEFORE.search(text[:match.start()]) else "tx_hash")
            add(kind, val)
    for match in PATTERNS["epoch"].finditer(text):
        add("epoch", int(match.group(1)))
    for match in PATTERNS["block_number"].finditer(text):
        add("block_number", int(match.group(1)))


def remember_api_result(memory: "CardanoMemory", tool_name: str, arguments: dict, payload: Any):
    """Remember full identifiers from a tool call: the ones it was called with (these become
    the last referenced entity) and every one in its response, labelled by field name."""
    found: list[tuple[str, str, str]] = []

    def walk(node, key):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str):
            for kind, rx in _FULL_ID.items():
                if rx.fullmatch(node):
                    found.append((node, kind, f"{key} from {tool_name}" if key else tool_name))
                    break

    walk(payload, "")
    # Insert in reverse so the first item of a list ends up most recent (lists are newest first).
    for value, kind, label in reversed(found):
        memory.remember_seen(value, kind, label)
    for name, v in (arguments or {}).items():
        if isinstance(v, str):
            # Gridscan's block endpoints take "hash_or_number"; tx endpoints "hash"/"tx_hash".
            extract_identifiers(memory, v,
                                hash_kind="block_hash" if name == "hash_or_number" else "tx_hash")


def resolve_partial_references(memory: "CardanoMemory", text: str) -> list[dict]:
    """Match partial identifiers in a message ("the tx ending 92b", "43ab5bc9...7d6192b")
    against every full identifier the session knows."""
    known = memory.known_values()
    out = []
    for written, pre, suf in find_partial_references(text):
        matches = [{"value": v, "kind": kind, "source": src} for v, kind, src in known
                   if v.startswith(pre) and v.endswith(suf) and len(v) > len(pre) + len(suf)]
        out.append({"written": written, "prefix": pre, "suffix": suf, "matches": matches})
    return out


def expand_shortened(memory: "CardanoMemory", text: str) -> str:
    """Replace shortened identifiers ("43ab5bc9...7d6192b") with the full value when exactly one
    identifier this session knows matches; anything else is left as written."""
    known = [v for v, _k, _s in memory.known_values()]

    def full(m):
        pre, suf = m.group(1), m.group(3)
        hits = {v for v in known if v.startswith(pre) and v.endswith(suf) and len(v) > len(pre) + len(suf)}
        return hits.pop() if len(hits) == 1 else m.group(0)

    return _SHORTENED.sub(full, text)
