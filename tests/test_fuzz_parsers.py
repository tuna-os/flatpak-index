"""Bounded smoke pass of the parser fuzz harness (tests/fuzz_parsers.py)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fuzz_parsers  # noqa: E402


class FuzzSmokeTests(unittest.TestCase):
    def test_smoke(self):
        failures, _known = fuzz_parsers.run(300, 0)
        self.assertEqual(failures, [])

    def test_unknown_encoding_is_unparseable_not_a_crash(self):
        data = b'<?xml version="1.0" encoding="bogus"?><components/>'
        self.assertIsNone(fuzz_parsers.enrich.screenshot_count(data))

    def test_entry_contract_without_ref_is_rejected_cleanly(self):
        for labels in ({}, {"org.flatpak.ref": None}, {"org.flatpak.ref": 5}, []):
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                fuzz_parsers.update.check_entry_contract(labels, "amd64")

    def test_dtd_is_rejected(self):
        data = b'<!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>'
        self.assertIsNone(fuzz_parsers.enrich.screenshot_count(data))


if __name__ == "__main__":
    unittest.main()
