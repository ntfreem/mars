"""Cardano result transforms (the cardano plug-in), listed per API in the config file's ``transforms``.

- ``unix_times_utc``: "<key>_utc" next to every Unix time, so the model reads dates instead of converting.
- ``cardano_token_amounts``: "quantity_display" for raw token quantities whose decimals are known.

Each returns a copy: the /raw payload is left as it is. Moved here unchanged from agent.py.
"""
from datetime import datetime, timezone
from typing import Any


# Assets whose decimals the API doesn't return (its "metadata" is null for them). Source: the
# Cardano Token Registry (tokens.cardano.org). Lovelace is ADA with 6 decimals.
KNOWN_ASSETS = {
    "lovelace": ("ADA", 6),
    "0691b2fecca1ac4f53cb6dfb00b7013e561d1f34403b957cbb5af1fa4e49474854": ("NIGHT", 6),
}

def display(quantity: int, decimals: int, ticker: str) -> str:
    whole, frac = divmod(abs(quantity), 10 ** decimals)
    sign = "-" if quantity < 0 else ""
    text = f"{sign}{whole:,}" + (f".{frac:0{decimals}d}" if decimals else "")
    return f"{text} {ticker}".strip()

def with_amounts(data: Any, known: dict | None = None) -> Any:
    """A copy of an API response where each raw token quantity whose decimals are known gets
    "quantity_display" ("46,832.755610 NIGHT") plus "asset_ticker" and "asset_decimals", so the
    model never guesses decimals. Decimals come from the response's own registry metadata,
    else KNOWN_ASSETS. The /raw payload is left as it is."""
    known = KNOWN_ASSETS if known is None else known
    if isinstance(data, list):
        return [with_amounts(v, known) for v in data]
    if not isinstance(data, dict):
        return data
    out = {key: with_amounts(value, known) for key, value in data.items()}
    unit = data.get("unit") or data.get("asset")
    quantity = data.get("quantity")
    if isinstance(unit, str) and "quantity_display" not in data and (
            isinstance(quantity, int) and not isinstance(quantity, bool)
            or isinstance(quantity, str) and quantity.lstrip("-").isdigit()):
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        decimals, ticker = meta.get("decimals"), meta.get("ticker") or meta.get("name")
        if not isinstance(decimals, int) or isinstance(decimals, bool):
            decimals = None
        if decimals is None and unit in known:
            ticker, decimals = known[unit]
        if decimals is not None and 0 <= decimals <= 18:
            ticker = ticker or ""
            out["quantity_display"] = display(int(quantity), decimals, ticker)
            out["asset_ticker"], out["asset_decimals"] = ticker, decimals
    return out

def with_utc_times(data: Any) -> Any:
    """A copy of an API response with "<key>_utc" added next to every Unix time in seconds
    (``time``, ``block_time``, ``start_time``...), so the model reads dates instead of
    converting timestamps itself, which it gets wrong. The /raw payload is left as it is."""
    if isinstance(data, list):
        return [with_utc_times(v) for v in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        out[key] = with_utc_times(value)
        if (key == "time" or key.endswith("_time")) and f"{key}_utc" not in data:
            seconds = value if isinstance(value, int) and not isinstance(value, bool) else (
                int(value) if isinstance(value, str) and value.isdigit() else None)
            if seconds is not None and 1_000_000_000 <= seconds <= 4_102_444_800:
                out[f"{key}_utc"] = datetime.fromtimestamp(seconds, timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S UTC")
    return out
