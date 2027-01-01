"""Regression checks: the redesign must not hide or orphan legacy controls."""
import re
import unittest
from pathlib import Path

import web_dashboard
from pro_dashboard import LEGACY_CONTROLS_PATH, PRO_HTML


class DashboardFeatureParityTests(unittest.TestCase):
    def test_all_legacy_api_references_have_registered_routes(self):
        html = LEGACY_CONTROLS_PATH.read_text(encoding="utf-8")
        references = {
            value.split("?", 1)[0]
            for value in re.findall(r'''["'](/api/[^"'`$<>{} ]+)''', html)
        }
        routes = {rule.rule for rule in web_dashboard.app.url_map.iter_rules()}
        self.assertEqual(set(), references - routes)
        self.assertGreaterEqual(len(references), 80)

    def test_single_shell_exposes_complete_controls(self):
        routes = {rule.rule for rule in web_dashboard.app.url_map.iter_rules()}
        self.assertIn('data-v="controls"', PRO_HTML)
        self.assertIn("/controls-panel", routes)
        self.assertNotIn("/classic", routes)

    def test_tp_only_control_and_configuration_route_are_exposed(self):
        html = LEGACY_CONTROLS_PATH.read_text(encoding="utf-8")
        routes = {rule.rule for rule in web_dashboard.app.url_map.iter_rules()}
        self.assertIn('id="add-coin-tp-only"', html)
        self.assertIn("setCoinTpOnly", html)
        self.assertIn("/api/coins/exit-policy", routes)
        self.assertIn("liquidation", html)


if __name__ == "__main__":
    unittest.main()
