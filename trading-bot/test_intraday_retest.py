import unittest

from intraday_paper import _find_retest_signal


def bar(high, low, close):
    return [0, close, high, low, close, 0, 1]


class IntradayRetestSignalTests(unittest.TestCase):
    def test_long_waits_for_later_retest(self):
        rows = [bar(101, 99, 100.5), bar(103, 101, 102.5)]
        self.assertEqual(
            _find_retest_signal(rows, "LONG", 101, 95, 0.1),
            (None, "WAIT_RETEST"),
        )
        rows.append(bar(102, 100.8, 101.4))
        self.assertEqual(
            _find_retest_signal(rows, "LONG", 101, 95, 0.1),
            ("LONG", "RETEST_CONFIRMED"),
        )

    def test_short_waits_for_later_retest(self):
        rows = [bar(101, 99, 99.5), bar(99, 96, 96.5), bar(97.2, 96, 96.8)]
        self.assertEqual(
            _find_retest_signal(rows, "SHORT", 105, 97, 0.1),
            ("SHORT", "RETEST_CONFIRMED"),
        )

    def test_rejects_stale_retest_after_restart(self):
        rows = [
            bar(103, 101, 102.5),
            bar(102, 100.8, 101.4),
            bar(104, 102, 103.5),
        ]
        self.assertEqual(
            _find_retest_signal(rows, "LONG", 101, 95, 0.1),
            (None, "STALE_RETEST"),
        )

    def test_does_not_treat_breakout_bar_as_retest(self):
        rows = [bar(103, 99, 102.5)]
        self.assertEqual(
            _find_retest_signal(rows, "LONG", 101, 95, 0.1),
            (None, "WAIT_RETEST"),
        )


if __name__ == "__main__":
    unittest.main()
