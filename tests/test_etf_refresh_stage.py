import unittest

from scripts.refresh_etf_stage import persistence_contract


class EtfPersistenceContractTests(unittest.TestCase):
    def test_publishable(self):
        result = persistence_contract(
            errors=[],
            holdings_ok=True,
            dividend_ok=True,
            price_ok=True,
            target_rows_committed=30,
        )
        self.assertEqual(result["persistence_class"], "publishable")
        self.assertFalse(result["safe_partial_persist"])

    def test_keeps_only_safe_price_partial(self):
        result = persistence_contract(
            errors=["ETF target-session price coverage 29/40; required 36"],
            holdings_ok=True,
            dividend_ok=True,
            price_ok=False,
            target_rows_committed=29,
        )
        self.assertEqual(result["persistence_class"], "cacheable_partial")
        self.assertTrue(result["safe_partial_persist"])
        self.assertEqual(result["target_rows_committed"], 29)

    def test_rejects_ambiguous_failure(self):
        result = persistence_contract(
            errors=["dividend source failed"],
            holdings_ok=True,
            dividend_ok=False,
            price_ok=False,
            target_rows_committed=29,
        )
        self.assertEqual(result["persistence_class"], "reject")
        self.assertFalse(result["safe_partial_persist"])


if __name__ == "__main__":
    unittest.main()
