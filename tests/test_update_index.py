"""Tests for the publisher script.

The bug these guard against: an earlier revision of update-index.py copied
only labels starting with "org.flatpak." into the index, silently discarding
the org.freedesktop.appstream.* labels that flatpak build-bundle had written.
Flatpak builds a remote's AppStream catalogue from those labels, so every app
in the remote rendered in software centres as a bare application ID with an
"Unknown" licence and no screenshots.
"""

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

_spec = importlib.util.spec_from_file_location(
    "update_index", ROOT / "scripts" / "update-index.py"
)
update_index = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update_index)


# Smallest thing that satisfies a "decodes to a PNG" check.
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

APPDATA = """<?xml version="1.0" encoding="UTF-8"?>
<components version="0.8" origin="flatpak">
  <component type="desktop-application">
    <id>org.tunaos.example</id>
    <name>Example</name>
    <summary>Do the thing you came for</summary>
    <project_license>MIT</project_license>
  </component>
</components>
"""

ICON = "data:image/png;base64," + base64.b64encode(PNG).decode()

FLATPAK_LABELS = {
    "org.flatpak.ref": "app/org.tunaos.example/x86_64/master",
    "org.flatpak.metadata": "[Application]\nname=org.tunaos.example\n",
    "org.flatpak.commit": "0" * 64,
    "org.flatpak.timestamp": "1780000000",
    "org.flatpak.installed-size": "1048576",
    "org.flatpak.download-size": "524288",
}

APPSTREAM_LABELS = {
    "org.freedesktop.appstream.appdata": APPDATA,
    "org.freedesktop.appstream.icon-64": ICON,
    "org.freedesktop.appstream.icon-128": ICON,
}


def sha256_digest(payload):
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def write_oci_layout(directory, labels, architecture="amd64"):
    """Build a minimal OCI layout the publisher can read."""
    blobs = directory / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    config = {
        "architecture": architecture,
        "os": "linux",
        "config": {"Labels": dict(labels)},
    }
    config_bytes = json.dumps(config).encode()
    config_digest = sha256_digest(config_bytes)
    (blobs / config_digest.split(":")[1]).write_bytes(config_bytes)

    manifest = {
        "schemaVersion": 2,
        "config": {"digest": config_digest, "size": len(config_bytes)},
        "layers": [],
    }
    manifest_bytes = json.dumps(manifest).encode()
    manifest_digest = sha256_digest(manifest_bytes)
    (blobs / manifest_digest.split(":")[1]).write_bytes(manifest_bytes)

    (directory / "index.json").write_text(
        json.dumps({"manifests": [{"digest": manifest_digest}]})
    )
    return manifest_digest


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def build_entry(self, labels, require_appstream=False, architecture="amd64"):
        oci_dir = Path(tempfile.mkdtemp(dir=self.tmp, prefix=f"oci-{architecture}-"))
        # The ref arch must match the image arch (the publisher enforces it).
        if "org.flatpak.ref" in labels:
            parts = labels["org.flatpak.ref"].split("/")
            parts[2] = update_index.ARCHES[architecture]
            labels = {**labels, "org.flatpak.ref": "/".join(parts)}
        digest = write_oci_layout(oci_dir, labels, architecture)
        _, config = update_index.read_oci_layout(oci_dir)
        return digest, update_index.build_image_entry(
            digest, config, ["latest"], require_appstream
        )

    def test_appstream_labels_survive_into_the_index(self):
        _, entry = self.build_entry({**FLATPAK_LABELS, **APPSTREAM_LABELS})
        for label in APPSTREAM_LABELS:
            self.assertIn(label, entry["Labels"], f"{label} was dropped")
        self.assertEqual(
            entry["Labels"]["org.freedesktop.appstream.appdata"], APPDATA
        )

    def test_flatpak_labels_survive_into_the_index(self):
        _, entry = self.build_entry({**FLATPAK_LABELS, **APPSTREAM_LABELS})
        for label in FLATPAK_LABELS:
            self.assertIn(label, entry["Labels"])

    def test_unrelated_labels_are_dropped(self):
        labels = {**FLATPAK_LABELS, "org.opencontainers.image.created": "now"}
        _, entry = self.build_entry(labels)
        self.assertNotIn("org.opencontainers.image.created", entry["Labels"])

    def test_missing_required_flatpak_label_is_an_error(self):
        labels = dict(FLATPAK_LABELS)
        del labels["org.flatpak.ref"]
        with self.assertRaises(ValueError):
            self.build_entry(labels)

    def test_missing_appstream_is_tolerated_by_default(self):
        with contextlib.redirect_stderr(io.StringIO()) as warning:
            _, entry = self.build_entry(FLATPAK_LABELS)
        self.assertIn("metainfo", warning.getvalue())
        self.assertNotIn("org.freedesktop.appstream.appdata", entry["Labels"])

    def test_require_appstream_rejects_an_image_without_metadata(self):
        with self.assertRaises(ValueError) as caught:
            self.build_entry(FLATPAK_LABELS, require_appstream=True)
        self.assertIn("metainfo", str(caught.exception))

    def test_second_architecture_is_added_not_replaced(self):
        index = {"Registry": "https://ghcr.io", "Results": []}
        for arch in ("amd64", "arm64"):
            _, entry = self.build_entry(
                {**FLATPAK_LABELS, **APPSTREAM_LABELS}, architecture=arch
            )
            update_index.merge_entry(index, "tuna-os/example", entry)

        images = index["Results"][0]["Images"]
        self.assertEqual([image["Architecture"] for image in images], ["amd64", "arm64"])

    def test_republishing_one_architecture_replaces_only_that_image(self):
        index = {"Registry": "https://ghcr.io", "Results": []}
        for arch in ("amd64", "arm64"):
            _, entry = self.build_entry(
                {**FLATPAK_LABELS, **APPSTREAM_LABELS}, architecture=arch
            )
            update_index.merge_entry(index, "tuna-os/example", entry)

        _, entry = self.build_entry({**FLATPAK_LABELS, **APPSTREAM_LABELS})
        entry["Digest"] = "sha256:" + "f" * 64
        update_index.merge_entry(index, "tuna-os/example", entry)

        images = index["Results"][0]["Images"]
        self.assertEqual(len(images), 2)
        by_arch = {image["Architecture"]: image["Digest"] for image in images}
        self.assertEqual(by_arch["amd64"], "sha256:" + "f" * 64)
        self.assertTrue(by_arch["arm64"].startswith("sha256:"))

    def test_an_app_is_indexed_under_its_repo_name_not_its_app_id(self):
        # Compass's ID is org.tunaos.compass and it publishes to
        # ghcr.io/tuna-os/compass: the index Name is the registry path, and
        # nothing may assume it matches the app ID.
        labels = {
            **FLATPAK_LABELS,
            **APPSTREAM_LABELS,
            "org.flatpak.ref": "app/org.tunaos.compass/x86_64/master",
            "org.flatpak.metadata": "[Application]\nname=org.tunaos.compass\n",
        }
        index = {"Registry": "https://ghcr.io", "Results": []}
        for name in ("tuna-os/mariner", "tuna-os/letters"):
            _, entry = self.build_entry({**FLATPAK_LABELS, **APPSTREAM_LABELS})
            update_index.merge_entry(index, name, entry)

        _, entry = self.build_entry(labels, require_appstream=True)
        update_index.merge_entry(index, "tuna-os/compass", entry)

        names = [result["Name"] for result in index["Results"]]
        self.assertEqual(names, ["tuna-os/compass", "tuna-os/letters", "tuna-os/mariner"])
        compass = index["Results"][0]["Images"][0]["Labels"]
        self.assertEqual(compass["org.flatpak.ref"], "app/org.tunaos.compass/x86_64/master")
        self.assertIn("org.freedesktop.appstream.appdata", compass)

    def test_two_apps_sharing_a_repo_and_arch_coexist(self):
        # Five installer frontends publish under tuna-os/bootc-installer.
        # Merging by architecture alone let concurrent frontend publishes
        # overwrite each other until a single frontend was left standing.
        index = {"Registry": "https://ghcr.io", "Results": []}
        refs = [
            "app/org.tunaos.InstallerCosmic/x86_64/stable",
            "app/org.tunaos.InstallerGnome/x86_64/stable",
        ]
        for ref in refs:
            labels = {**FLATPAK_LABELS, **APPSTREAM_LABELS, "org.flatpak.ref": ref}
            _, entry = self.build_entry(labels)
            update_index.merge_entry(index, "tuna-os/bootc-installer", entry)

        images = index["Results"][0]["Images"]
        self.assertEqual(len(images), 2)
        got = sorted(image["Labels"]["org.flatpak.ref"] for image in images)
        self.assertEqual(got, sorted(refs))

    def test_republishing_one_app_leaves_the_other_app_alone(self):
        index = {"Registry": "https://ghcr.io", "Results": []}
        refs = [
            "app/org.tunaos.InstallerCosmic/x86_64/stable",
            "app/org.tunaos.InstallerGnome/x86_64/stable",
        ]
        for ref in refs:
            labels = {**FLATPAK_LABELS, **APPSTREAM_LABELS, "org.flatpak.ref": ref}
            _, entry = self.build_entry(labels)
            update_index.merge_entry(index, "tuna-os/bootc-installer", entry)

        labels = {
            **FLATPAK_LABELS,
            **APPSTREAM_LABELS,
            "org.flatpak.ref": refs[0],
        }
        _, entry = self.build_entry(labels)
        entry["Digest"] = "sha256:" + "f" * 64
        update_index.merge_entry(index, "tuna-os/bootc-installer", entry)

        images = index["Results"][0]["Images"]
        self.assertEqual(len(images), 2)
        by_ref = {
            image["Labels"]["org.flatpak.ref"]: image["Digest"] for image in images
        }
        self.assertEqual(by_ref[refs[0]], "sha256:" + "f" * 64)
        self.assertTrue(by_ref[refs[1]].startswith("sha256:"))

    def assert_build_rejected(self, config, pattern):
        with self.subTest(config=config), self.assertRaisesRegex(ValueError, pattern):
            update_index.build_image_entry("sha256:" + "a" * 64, config, ["latest"], False)

    def test_null_or_missing_nested_config_means_no_labels(self):
        for config in ({"config": None}, {}, {"config": {"Labels": None}}):
            self.assert_build_rejected(config, "Missing required label")

    def test_non_object_nested_config_or_labels_is_a_value_error(self):
        for config in (
            {"config": []},
            {"config": "x"},
            {"config": 5},
            {"config": {"Labels": []}},
            {"config": {"Labels": "x"}},
        ):
            self.assert_build_rejected(config, "not an object")

    def test_non_string_architecture_is_a_value_error(self):
        for architecture in ([], {}, 5, None):
            config = {"architecture": architecture, "config": {"Labels": FLATPAK_LABELS}}
            self.assert_build_rejected(config, "architecture")

    def test_non_linux_or_non_string_os_is_a_value_error(self):
        for os_name in ("windows", "", "Linux", None, [], {}, 5):
            config = {"os": os_name, "config": {"Labels": FLATPAK_LABELS}}
            self.assert_build_rejected(config, "'os'")

    def test_linux_or_absent_os_is_accepted(self):
        _, entry = self.build_entry(FLATPAK_LABELS)
        self.assertEqual(entry["OS"], "linux")
        config = {"config": {"Labels": FLATPAK_LABELS}}
        entry = update_index.build_image_entry("sha256:" + "a" * 64, config, ["latest"], False)
        self.assertEqual(entry["OS"], "linux")

    def test_read_oci_layout_missing_index_file(self):
        missing_dir = self.tmp / "nonexistent-oci"
        with self.assertRaises(FileNotFoundError):
            update_index.read_oci_layout(missing_dir)

    def test_read_oci_layout_empty_manifests(self):
        oci_dir = self.tmp / "empty-manifests-oci"
        oci_dir.mkdir(parents=True, exist_ok=True)
        (oci_dir / "index.json").write_text(json.dumps({"manifests": []}))
        with self.assertRaises(ValueError) as caught:
            update_index.read_oci_layout(oci_dir)
        self.assertIn("No manifests listed", str(caught.exception))

    def test_read_oci_layout_rejects_non_sha256_or_malformed_digests(self):
        good = "sha256:" + "a" * 64
        bad_digests = (
            "sha512:mani",
            "md5:cfgx",
            "sha512:" + "a" * 128,
            "md5:" + "a" * 64,
            "a" * 64,
            "sha256:" + "a" * 63,
            "sha256:" + "a" * 65,
            "sha256:" + "A" * 64,
            "sha256:" + "g" * 64,
            good + "\n",
        )
        config = json.dumps({"architecture": "amd64"})
        for number, bad in enumerate(bad_digests):
            # The manifest blob matches its digest, so the bad config digest is reached.
            manifest = json.dumps({"config": {"digest": bad}})
            for where, manifest_digest, config_digest in (
                ("index.json", bad, bad),
                ("manifest", sha256_digest(manifest.encode()), bad),
            ):
                with self.subTest(digest=bad, where=where):
                    # The blobs exist under the bad name, so only digest
                    # validation can stop the layout from being accepted.
                    oci_dir = self.tmp / f"bad-digest-{number}-{where}"
                    blobs = oci_dir / "blobs" / "sha256"
                    blobs.mkdir(parents=True)
                    (oci_dir / "index.json").write_text(
                        json.dumps({"manifests": [{"digest": manifest_digest}]})
                    )
                    (blobs / config_digest.split(":")[-1]).write_text(config)
                    (blobs / manifest_digest.split(":")[-1]).write_text(manifest)
                    with self.assertRaisesRegex(ValueError, f"digest in .*{where}"):
                        update_index.read_oci_layout(oci_dir)


ENTRY = {"Architecture": "amd64", "Tags": ["latest"], "Labels": {}}

MALFORMED_INDEXES = {
    "results missing Images": {"Results": [{"Name": "r"}]},
    "image is a string": {"Results": [{"Name": "r", "Images": ["x"]}]},
    "Results is an object": {"Results": {}},
    "Results is null": {"Results": None},
    "result without Name": {"Results": [{}]},
    "result is not an object": {"Results": ["r"]},
    "Name is not a string": {"Results": [{"Name": 5, "Images": []}]},
    "Images is not a list": {"Results": [{"Name": "r", "Images": {}}]},
    "image without Architecture": {"Results": [{"Name": "r", "Images": [{}]}]},
    "Tags is null": {
        "Results": [{"Name": "r", "Images": [{"Architecture": "amd64", "Tags": None}]}]
    },
    "Labels is a list": {
        "Results": [{"Name": "r", "Images": [{"Architecture": "amd64", "Labels": []}]}]
    },
    "index is a list": [],
}


class MalformedIndexTests(unittest.TestCase):
    """An existing index with the wrong shape is a ValueError, not a traceback."""

    def test_merge_entry_rejects_malformed_indexes(self):
        for name, index in MALFORMED_INDEXES.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "Malformed index"):
                update_index.merge_entry(index, "r", dict(ENTRY))

    def test_check_has_latest_rejects_malformed_indexes(self):
        for name, index in MALFORMED_INDEXES.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "Malformed index"):
                update_index.check_has_latest(index, "r")

    def test_error_names_the_offending_entry(self):
        index = {"Results": [{"Name": "a/b", "Images": [{"Architecture": "amd64"}, "x"]}]}
        with self.assertRaisesRegex(ValueError, r"Results\[0\] \('a/b'\) Images\[1\]"):
            update_index.merge_entry(index, "r", dict(ENTRY))

    def test_merge_entry_leaves_a_malformed_index_unchanged(self):
        index = {"Results": [{"Name": "a", "Images": []}, {"Name": "b"}]}
        before = json.dumps(index)
        with self.assertRaises(ValueError):
            update_index.merge_entry(index, "a", dict(ENTRY))
        self.assertEqual(json.dumps(index), before)

    def test_missing_results_key_is_still_accepted(self):
        index = {"Registry": "https://ghcr.io"}
        update_index.merge_entry(index, "r", dict(ENTRY))
        update_index.check_has_latest(index, "r")


class MainTests(unittest.TestCase):
    """The command-line entry point that application repos' publish workflows run."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.oci_dir = self.tmp / "oci"
        self.index_file = self.tmp / "index" / "static"

    def run_main(self, *extra):
        argv = [
            "update-index.py",
            "--oci-dir", str(self.oci_dir),
            "--index-file", str(self.index_file),
            "--repo-name", "tuna-os/example",
            *extra,
        ]
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            update_index.main()
        return out.getvalue()

    def test_creates_the_index_and_its_parent_directory(self):
        write_oci_layout(self.oci_dir, {**FLATPAK_LABELS, **APPSTREAM_LABELS})
        output = self.run_main()

        index = json.loads(self.index_file.read_text())
        self.assertEqual(index["Registry"], "https://ghcr.io")
        self.assertEqual([r["Name"] for r in index["Results"]], ["tuna-os/example"])
        self.assertEqual(index["Results"][0]["Images"][0]["Tags"], ["latest"])
        self.assertIn("appstream=yes", output)

    def test_existing_index_mode_is_preserved(self):
        self.index_file.parent.mkdir(parents=True)
        self.index_file.write_text('{"Registry":"https://ghcr.io","Results":[]}\n')
        self.index_file.chmod(0o640)
        write_oci_layout(self.oci_dir, FLATPAK_LABELS)

        self.run_main()

        self.assertEqual(self.index_file.stat().st_mode & 0o777, 0o640)

    def test_new_index_mode_uses_the_process_umask(self):
        write_oci_layout(self.oci_dir, FLATPAK_LABELS)
        previous_umask = os.umask(0o027)
        try:
            self.run_main()
        finally:
            os.umask(previous_umask)

        self.assertEqual(self.index_file.stat().st_mode & 0o777, 0o640)

    def assert_tampered_blob_rejected(self, digest, tampered):
        """Overwrite the blob at a valid digest; main() must stop before using it."""
        (self.oci_dir / "blobs" / "sha256" / digest.split(":")[1]).write_bytes(tampered)
        with (
            mock.patch.object(update_index, "build_image_entry") as build,
            self.assertRaisesRegex(ValueError, f"Digest mismatch.*{digest}"),
        ):
            self.run_main()
        build.assert_not_called()
        self.assertFalse(self.index_file.exists())

    def test_tampered_manifest_bytes_are_rejected(self):
        digest = write_oci_layout(self.oci_dir, FLATPAK_LABELS)
        # The replacement manifest points at a config that is itself consistent,
        # so only the manifest's own digest can expose the swap.
        evil_dir = self.tmp / "evil"
        evil = write_oci_layout(
            evil_dir, {**FLATPAK_LABELS, "org.flatpak.ref": "app/evil/x86_64/stable"}
        )
        for blob in (evil_dir / "blobs" / "sha256").iterdir():
            (self.oci_dir / "blobs" / "sha256" / blob.name).write_bytes(blob.read_bytes())
        tampered = (evil_dir / "blobs" / "sha256" / evil.split(":")[1]).read_bytes()
        self.assert_tampered_blob_rejected(digest, tampered)

    def test_tampered_config_bytes_are_rejected(self):
        digest = write_oci_layout(self.oci_dir, FLATPAK_LABELS)
        blobs = self.oci_dir / "blobs" / "sha256"
        manifest = json.loads((blobs / digest.split(":")[1]).read_text())
        config_digest = manifest["config"]["digest"]
        config = json.loads((blobs / config_digest.split(":")[1]).read_text())
        config["config"]["Labels"]["org.flatpak.ref"] = "app/evil/x86_64/stable"
        self.assert_tampered_blob_rejected(config_digest, json.dumps(config).encode())

    def test_blob_digest_is_checked_before_parsing(self):
        digest = write_oci_layout(self.oci_dir, FLATPAK_LABELS)
        self.assert_tampered_blob_rejected(digest, b"not json")

    def test_registry_and_tags_options_reach_the_index(self):
        write_oci_layout(self.oci_dir, {**FLATPAK_LABELS, **APPSTREAM_LABELS})
        self.run_main("--registry", "registry.example", "--tags", "latest", "beta")

        index = json.loads(self.index_file.read_text())
        self.assertEqual(index["Registry"], "https://registry.example")
        self.assertEqual(index["Results"][0]["Images"][0]["Tags"], ["latest", "beta"])

    def test_merges_into_an_existing_index_and_keeps_other_apps(self):
        self.index_file.parent.mkdir(parents=True)
        other = {"Name": "tuna-os/other", "Images": []}
        self.index_file.write_text(
            json.dumps({"Registry": "https://ghcr.io", "Results": [other]})
        )
        write_oci_layout(self.oci_dir, FLATPAK_LABELS)
        output = self.run_main()

        index = json.loads(self.index_file.read_text())
        self.assertEqual(
            [r["Name"] for r in index["Results"]], ["tuna-os/example", "tuna-os/other"]
        )
        self.assertIn("appstream=no", output)

    def test_require_appstream_failure_leaves_the_index_untouched(self):
        self.index_file.parent.mkdir(parents=True)
        before = json.dumps({"Registry": "https://ghcr.io", "Results": []})
        self.index_file.write_text(before)
        write_oci_layout(self.oci_dir, FLATPAK_LABELS)

        with self.assertRaises(ValueError):
            self.run_main("--require-appstream")
        self.assertEqual(self.index_file.read_text(), before)

    def test_malformed_existing_index_is_rejected_and_left_byte_identical(self):
        self.index_file.parent.mkdir(parents=True)
        before = b'{"Results":[{"Name":"a/b"}]}'
        self.index_file.write_bytes(before)
        write_oci_layout(self.oci_dir, FLATPAK_LABELS)

        with self.assertRaisesRegex(ValueError, r"Results\[0\] \('a/b'\) has no Images"):
            self.run_main()
        self.assertEqual(self.index_file.read_bytes(), before)

    def test_write_failure_leaves_existing_index_byte_identical(self):
        self.index_file.parent.mkdir(parents=True)
        before = b'{"Registry":"https://ghcr.io","Results":[]}\n'
        self.index_file.write_bytes(before)
        write_oci_layout(self.oci_dir, FLATPAK_LABELS)

        with mock.patch(
            "os.replace", side_effect=OSError("simulated index write failure")
        ) as replace, self.assertRaisesRegex(
            OSError, "simulated index write failure"
        ):
            self.run_main()

        replace.assert_called_once()
        self.assertEqual(self.index_file.read_bytes(), before)
        self.assertEqual(list(self.index_file.parent.glob(".static.*.tmp")), [])

    def test_cli_prints_a_one_line_error_for_a_malformed_index(self):
        self.index_file.parent.mkdir(parents=True)
        self.index_file.write_bytes(b'{"Results":[{"Name":"a/b"}]}')
        write_oci_layout(self.oci_dir, {**FLATPAK_LABELS, **APPSTREAM_LABELS})
        proc = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "update-index.py"),
                "--oci-dir", str(self.oci_dir),
                "--index-file", str(self.index_file),
                "--repo-name", "tuna-os/example",
            ],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1)
        self.assertEqual(self.index_file.read_bytes(), b'{"Results":[{"Name":"a/b"}]}')

    def test_cli_reports_a_missing_blob_as_a_one_line_error(self):
        for which in ("manifest", "config"):
            with self.subTest(which):
                self.oci_dir = self.tmp / f"oci-without-{which}"
                digest = write_oci_layout(self.oci_dir, FLATPAK_LABELS)
                blobs = self.oci_dir / "blobs" / "sha256"
                if which == "config":
                    manifest = json.loads((blobs / digest.split(":")[1]).read_text())
                    digest = manifest["config"]["digest"]
                blob = blobs / digest.split(":")[1]
                blob.unlink()

                proc = subprocess.run(
                    [
                        sys.executable, str(ROOT / "scripts" / "update-index.py"),
                        "--oci-dir", str(self.oci_dir),
                        "--index-file", str(self.index_file),
                        "--repo-name", "tuna-os/example",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("Traceback", proc.stderr)
                lines = proc.stderr.strip().splitlines()
                self.assertEqual(len(lines), 1, proc.stderr)
                self.assertTrue(lines[0].startswith("error: "), lines[0])
                self.assertIn(digest, lines[0])
                self.assertIn(str(blob), lines[0])
                self.assertFalse(self.index_file.exists())

    def test_null_nested_config_exits_with_a_clean_error(self):
        config = json.dumps({"config": None}).encode()
        config_digest = sha256_digest(config)
        manifest = json.dumps({"config": {"digest": config_digest}}).encode()
        manifest_digest = sha256_digest(manifest)
        blobs = self.oci_dir / "blobs" / "sha256"
        blobs.mkdir(parents=True)
        (blobs / config_digest.split(":")[1]).write_bytes(config)
        (blobs / manifest_digest.split(":")[1]).write_bytes(manifest)
        (self.oci_dir / "index.json").write_text(
            json.dumps({"manifests": [{"digest": manifest_digest}]})
        )

        result = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "update-index.py"),
                "--oci-dir", str(self.oci_dir),
                "--index-file", str(self.index_file),
                "--repo-name", "a/b",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing required label", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.index_file.exists())


if __name__ == "__main__":
    unittest.main()

