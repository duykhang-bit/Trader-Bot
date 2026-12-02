"""Cheap, direction-neutral pre-filter for markets worth chart analysis."""
from __future__ import annotations

import math
from typing import Iterable


_EXCLUDED = {"USDCUSDT", "BUSDUSDT", "TUSDUSDT", "FDUSDUSDT", "USDTUSDT"}


def select_rotating_universe(ranked: Iterable[str], *, top_n: int,
                             core_size: int,
                             rotation_offset: int = 0) -> tuple[list[str], int]:
    """Keep the best liquid markets while rotating the remaining slots."""
    unique = list(dict.fromkeys(str(symbol).upper() for symbol in ranked if symbol))
    limit = max(1, int(top_n))
    if len(unique) <= limit:
        return unique, 0
    core_count = min(max(0, int(core_size)), limit, len(unique))
    core = unique[:core_count]
    tail = unique[core_count:]
    slots = min(limit - core_count, len(tail))
    if slots <= 0:
        return core[:limit], int(rotation_offset) % max(1, len(tail))
    start = int(rotation_offset) % len(tail)
    rotated = [tail[(start + index) % len(tail)] for index in range(slots)]
    next_offset = (start + slots) % len(tail)
    return core + rotated, next_offset


def rank_opportunity_universe(tickers: Iterable[dict], books: Iterable[dict], *,
                              allowed_symbols=None, top_n=15, cfg=None) -> list[str]:
    """Rank liquid markets without rewarding an already-finished daily pump."""
    allowed = ({str(value).upper() for value in allowed_symbols}
               if allowed_symbols is not None else None)
    min_volume = float(getattr(cfg, "UNIVERSE_MIN_QUOTE_VOLUME", 5_000_000))
    max_spread = float(getattr(cfg, "UNIVERSE_MAX_SPREAD_PCT", 0.08))
    min_range = float(getattr(cfg, "UNIVERSE_MIN_RANGE_PCT", 1.0))
    max_range = float(getattr(cfg, "UNIVERSE_MAX_RANGE_PCT", 25.0))
    max_change = float(getattr(cfg, "UNIVERSE_MAX_ABS_CHANGE_PCT", 20.0))
    book_map = {
        str(row.get("symbol", "")).upper(): row
        for row in (books or []) if isinstance(row, dict)
    }
    ranked = []
    for row in tickers or []:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol", "")).upper()
        if (not symbol.endswith("USDT") or symbol in _EXCLUDED
                or (allowed is not None and symbol not in allowed)):
            continue
        try:
            volume = float(row.get("quoteVolume") or 0)
            high = float(row.get("highPrice") or 0)
            low = float(row.get("lowPrice") or 0)
            change = abs(float(row.get("priceChangePercent") or 0))
            book = book_map.get(symbol, {})
            bid = float(book.get("bidPrice") or 0)
            ask = float(book.get("askPrice") or 0)
        except (TypeError, ValueError):
            continue
        if volume < min_volume or low <= 0 or not (ask > bid > 0):
            continue
        range_pct = (high - low) / low * 100.0
        spread_pct = (ask - bid) / ((ask + bid) / 2.0) * 100.0
        if (spread_pct > max_spread or range_pct < min_range
                or range_pct > max_range or change > max_change):
            continue
        liquidity = math.log10(max(volume / min_volume, 1.0)) * 30.0
        movement = min(range_pct, 8.0) / 8.0 * 30.0
        tight_book = max(0.0, 1.0 - spread_pct / max_spread) * 25.0
        chase_penalty = max(0.0, change - 8.0) * 2.0
        ranked.append((liquidity + movement + tight_book - chase_penalty,
                       volume, symbol))
    ranked.sort(reverse=True)
    return [symbol for _, _, symbol in ranked[:max(1, int(top_n))]]
