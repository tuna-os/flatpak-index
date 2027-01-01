"""Pin the publisher to the entry contract the production audit enforces.

scripts/update-index.py decides what enters the index; tests/test_index.py
(IndexTests) and scripts/catalog.py (check_coverage) audit the served index.
Every entry the publisher accepts must pass both, and each way the audit can
reject an entry must be rejected by the publisher first (tuna-os/flatpak-index#270).
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import catalog  # noqa: E402
import test_index  # noqa: E402
from test_update_index import (  # noqa: E402
    APPSTREAM_LABELS,
    FLATPAK_LABELS,
    write_oci_layout,
)

_spec = importlib.util.spec_from_file_location(
    "update_index", ROOT / "scripts" / "update-index.py"
)
update_index = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update_index)

REPO = "tuna-os/example"
APP_ID = "org.tunaos.example"
LABELS = {**FLATPAK_LABELS, **APPSTREAM_LABELS}


def publish(labels, architecture="amd64", tags=("latest",)):
    """Run the publisher's build + merge + latest check; return the index."""
    with tempfile.TemporaryDirectory() as tmp:
        oci = Path(tmp)
        digest = write_oci_layout(oci, labels, architecture)
        _, config = update_index.read_oci_layout(oci)
        with contextlib.redirect_stderr(io.StringIO()):
            entry = update_index.build_image_entry(digest, config, list(tags), True)
    entry["Digest"] = "sha256:" + "d" * 64
    index = {"Registry": "https://ghcr.io", "Results": []}
    update_index.merge_entry(index, REPO, entry)
    update_index.check_has_latest(index, REPO)
    return index


def audit(index, archs):
    """Run the production audit's checks against an index."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "index.json"
        path.write_text(json.dumps(index))
        old = os.environ.get("FLATPAK_INDEX_FILE")
        os.environ["FLATPAK_INDEX_FILE"] = str(path)
        try:
            suite = unittest.TestSuite()
            suite.addTests(
                unittest.defaultTestLoader.loadTestsFromTestCase(test_index.IndexTests)
            )
            result = unittest.TestResult()
            suite.run(result)
        finally:
            if old is None:
                del os.environ["FLATPAK_INDEX_FILE"]
            else:
                os.environ["FLATPAK_INDEX_FILE"] = old
    declaration = {"apps": [{"name": REPO, "id": APP_ID, "archs": archs}]}
    return result.failures + result.errors, catalog.check_coverage(declaration, index)


class EntryContract(unittest.TestCase):
    def test_accepted_entry_passes_the_audit(self):
        index = publish(LABELS)
        failures, coverage = audit(index, ["amd64"])
        self.assertEqual(failures, [])
        self.assertEqual(coverage, [])

    def test_accepted_arm64_entry_passes_the_audit(self):
        labels = {**LABELS, "org.flatpak.ref": f"app/{APP_ID}/aarch64/stable"}
        index = publish(labels, architecture="arm64")
        failures, coverage = audit(index, ["arm64"])
        self.assertEqual(failures, [])
        self.assertEqual(coverage, [])

    def test_missing_commit_timestamp_and_sizes_are_rejected(self):
        for drop in (
            "org.flatpak.commit",
            "org.flatpak.timestamp",
            "org.flatpak.installed-size",
            "org.flatpak.download-size",
        ):
            with self.subTest(drop=drop):
                labels = {k: v for k, v in LABELS.items() if k != drop}
                with self.assertRaises(ValueError):
                    publish(labels)

    def test_short_commit_is_rejected(self):
        with self.assertRaises(ValueError):
            publish({**LABELS, "org.flatpak.commit": "a" * 40})

    def test_commit_with_trailing_newline_or_non_string_is_rejected(self):
        for value in ("a" * 64 + "\n", int("1" * 64), None, ["a" * 64]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "org.flatpak.commit"):
                    update_index.check_entry_contract(
                        {**LABELS, "org.flatpak.commit": value}, "amd64"
                    )
                with self.assertRaises(ValueError):
                    publish({**LABELS, "org.flatpak.commit": value})

    def test_audit_rejects_trailing_newline_commit_and_digest(self):
        for field, value in (
            ("commit", "a" * 64 + "\n"),
            ("commit", int("1" * 64)),
            ("digest", "sha256:" + "d" * 64 + "\n"),
        ):
            index = publish(LABELS)
            image = index["Results"][0]["Images"][0]
            if field == "commit":
                image["Labels"]["org.flatpak.commit"] = value
            else:
                image["Digest"] = value
            with self.subTest(field=field, value=value):
                failures, _ = audit(index, ["amd64"])
                self.assertTrue(failures)

    BAD_TIMESTAMPS = (
        "not-a-time", "1.5", "1\n", "0", "-5", "", "\u0661", True, 1780000000, [1], None,
    )

    def test_malformed_timestamps_are_rejected_by_the_publisher(self):
        for value in self.BAD_TIMESTAMPS:
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "org.flatpak.timestamp"),
            ):
                publish({**LABELS, "org.flatpak.timestamp": value})

    def test_audit_rejects_malformed_timestamps(self):
        for value in self.BAD_TIMESTAMPS:
            index = publish(LABELS)
            image = index["Results"][0]["Images"][0]
            image["Labels"]["org.flatpak.timestamp"] = value
            with self.subTest(value=value):
                failures, _ = audit(index, ["amd64"])
                self.assertTrue(failures)

    def test_positive_integer_timestamp_passes_publish_and_audit(self):
        index = publish({**LABELS, "org.flatpak.timestamp": "1780000000"})
        failures, coverage = audit(index, ["amd64"])
        self.assertEqual(failures, [])
        self.assertEqual(coverage, [])

    def test_non_positive_sizes_are_rejected(self):
        for value in ("0", "-5", "1.5", "big", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                publish({**LABELS, "org.flatpak.installed-size": value})

    def test_non_string_sizes_are_rejected(self):
        for name in update_index.SIZE_LABELS:
            for value in (5, True, None, ["5"]):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaisesRegex(ValueError, name),
                ):
                    publish({**LABELS, name: value})

    def test_string_positive_integer_sizes_pass_the_audit(self):
        index = publish({**LABELS, **dict.fromkeys(update_index.SIZE_LABELS, "5")})
        failures, coverage = audit(index, ["amd64"])
        self.assertEqual(failures, [])
        self.assertEqual(coverage, [])

    def test_wrong_arch_ref_is_rejected(self):
        labels = {**LABELS, "org.flatpak.ref": f"app/{APP_ID}/aarch64/stable"}
        with self.assertRaises(ValueError):
            publish(labels, architecture="amd64")

    def test_malformed_ref_is_rejected(self):
        for ref in ("org.tunaos.example", f"runtime/{APP_ID}/x86_64/stable",
                    f"app/{APP_ID}/x86_64"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                publish({**LABELS, "org.flatpak.ref": ref})

    def test_result_without_latest_is_rejected(self):
        with self.assertRaises(ValueError):
            publish(LABELS, tags=("v1",))


def result(name, *tag_lists):
    """One index Result named ``name`` with an image per tag list."""
    return {"Name": name, "Images": [{"Tags": list(tags)} for tags in tag_lists]}


class CheckHasLatest(unittest.TestCase):
    """The latest-tag check looks only at the repository being published."""

    def test_latest_is_found_after_other_repositories(self):
        index = {"Results": [result("tuna-os/other", ["v1"]), result(REPO, ["latest"])]}
        update_index.check_has_latest(index, REPO)

    def test_latest_on_any_image_of_the_repository_is_enough(self):
        index = {"Results": [result(REPO, ["v1"], ["v2", "latest"])]}
        update_index.check_has_latest(index, REPO)

    def test_latest_on_another_repository_does_not_count(self):
        index = {
            "Results": [result("tuna-os/other", ["latest"]), result(REPO, ["v1"])]
        }
        with self.assertRaisesRegex(ValueError, REPO):
            update_index.check_has_latest(index, REPO)

    def test_repository_missing_from_the_index_is_rejected(self):
        for results in ([], [result("tuna-os/other", ["latest"])]):
            with self.subTest(results=results), self.assertRaisesRegex(
                ValueError, REPO
            ):
                update_index.check_has_latest({"Results": results}, REPO)

    def test_index_without_results_key_is_rejected(self):
        with self.assertRaises(ValueError):
            update_index.check_has_latest({}, REPO)


if __name__ == "__main__":
    unittest.main()
