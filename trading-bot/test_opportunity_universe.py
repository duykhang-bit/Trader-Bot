import unittest
from types import SimpleNamespace

from opportunity_universe import (
    rank_opportunity_universe,
    select_rotating_universe,
)


class OpportunityUniverseTests(unittest.TestCase):
    cfg = SimpleNamespace(
        UNIVERSE_MIN_QUOTE_VOLUME=20_000_000,
        UNIVERSE_MAX_SPREAD_PCT=0.08,
        UNIVERSE_MIN_RANGE_PCT=1.0,
        UNIVERSE_MAX_RANGE_PCT=25.0,
        UNIVERSE_MAX_ABS_CHANGE_PCT=20.0,
    )

    @staticmethod
    def ticker(symbol, volume=100_000_000, low=100, high=105, change=2):
        return {"symbol": symbol, "quoteVolume": str(volume),
                "lowPrice": str(low), "highPrice": str(high),
                "priceChangePercent": str(change)}

    @staticmethod
    def book(symbol, bid=100, ask=100.02):
        return {"symbol": symbol, "bidPrice": str(bid), "askPrice": str(ask)}

    def test_filters_thin_wide_dead_chaotic_and_exhausted_markets(self):
        tickers = [
            self.ticker("GOODUSDT"),
            self.ticker("THINUSDT", volume=5_000_000),
            self.ticker("DEADUSDT", high=100.5),
            self.ticker("CHAOSUSDT", high=140),
            self.ticker("CHASEUSDT", change=25),
            self.ticker("WIDEUSDT"),
        ]
        books = [self.book(row["symbol"]) for row in tickers]
        books[-1] = self.book("WIDEUSDT", ask=100.2)
        self.assertEqual(
            rank_opportunity_universe(tickers, books, top_n=15, cfg=self.cfg),
            ["GOODUSDT"],
        )

    def test_honors_watchlist_and_limit(self):
        tickers = [self.ticker("AUSDT", volume=300_000_000),
                   self.ticker("BUSDT", volume=200_000_000),
                   self.ticker("CUSDT", volume=500_000_000)]
        books = [self.book(row["symbol"]) for row in tickers]
        self.assertEqual(
            rank_opportunity_universe(
                tickers, books, allowed_symbols=["AUSDT", "BUSDT"],
                top_n=1, cfg=self.cfg,
            ),
            ["AUSDT"],
        )

    def test_liquidity_outranks_daily_pump(self):
        tickers = [self.ticker("LIQUIDUSDT", volume=1_000_000_000),
                   self.ticker("PUMPEDUSDT", high=115, change=15)]
        books = [self.book(row["symbol"]) for row in tickers]
        result = rank_opportunity_universe(tickers, books, top_n=2, cfg=self.cfg)
        self.assertEqual(result[0], "LIQUIDUSDT")

    def test_rotation_keeps_core_and_covers_every_eligible_tail(self):
        ranked = [f"C{i}USDT" for i in range(45)]
        offset = 0
        cycles = []
        for _ in range(2):
            selected, offset = select_rotating_universe(
                ranked, top_n=30, core_size=15,
                rotation_offset=offset,
            )
            cycles.append(selected)
        self.assertEqual(cycles[0][:15], ranked[:15])
        self.assertEqual(cycles[1][:15], ranked[:15])
        self.assertEqual(len(cycles[0]), 30)
        self.assertEqual(len(cycles[1]), 30)
        self.assertEqual(set(cycles[0][15:]) | set(cycles[1][15:]),
                         set(ranked[15:]))

    def test_rotation_deduplicates_and_handles_small_universe(self):
        selected, next_offset = select_rotating_universe(
            ["AUSDT", "AUSDT", "BUSDT"],
            top_n=30, core_size=15, rotation_offset=99,
        )
        self.assertEqual(selected, ["AUSDT", "BUSDT"])
        self.assertEqual(next_offset, 0)


if __name__ == "__main__":
    unittest.main()
