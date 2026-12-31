"""Unit tests for scripts/enrich-index.py.

Covers enrich() merge logic, AppStream screenshot counting, and the CLI interface.
"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from oci import RegistryError  # noqa: E402

spec = importlib.util.spec_from_file_location("enrich_index", SCRIPTS / "enrich-index.py")
enrich_index = importlib.util.module_from_spec(spec)
spec.loader.exec_module(enrich_index)

APPDATA_OK = "<component><screenshots><screenshot>x</screenshot></screenshots></component>"
APPDATA_NO_SHOTS = "<component></component>"
APPDATA_BROKEN = "<component"


class FakeRegistry:
    def __init__(self, labels_by_repo=None, errors=None):
        self.labels_by_repo = labels_by_repo or {}
        self.errors = errors or {}
        self.calls = []

    def image_labels(self, repository, digest):
        self.calls.append((repository, digest))
        if repository in self.errors:
            raise RegistryError(self.errors[repository])
        return self.labels_by_repo.get(repository, {})


def make_index(*images):
    return {
        "Registry": "example.com/repo",
        "Results": [{"Name": "app/one", "Images": list(images)}],
    }


class EnrichTests(unittest.TestCase):
    def test_colonless_digest_is_rejected(self):
        for bad in ("latest", None):
            index = make_index({"Digest": bad, "Architecture": "amd64", "Labels": {}})
            registry = FakeRegistry()
            updated, problems, _ = enrich_index.enrich(index, registry, verbose=False)
            self.assertEqual(updated, 0)
            self.assertEqual(len(problems), 1)
            self.assertEqual(registry.calls, [])

    def test_malformed_index_entries_are_reported_not_raised(self):
        image = {"Digest": "sha256:a", "Architecture": "amd64"}
        cases = {
            "Results null": None,
            "Results not a list": 5,
            "result not a dict": ["x"],
            "Name missing": [{"Images": [image]}],
            "Name not a string": [{"Name": 5, "Images": [image]}],
            "Images null": [{"Name": "app/one", "Images": None}],
            "Images not a list": [{"Name": "app/one", "Images": {"a": 1}}],
            "image not a dict": [{"Name": "app/one", "Images": ["x"]}],
            "Digest missing": [{"Name": "app/one", "Images": [{"Architecture": "amd64"}]}],
            "Labels not a dict": [{"Name": "app/one", "Images": [{**image, "Labels": ["x"]}]}],
        }
        for value in ([], "", 0, False):
            cases[f"Labels {value!r}"] = [
                {"Name": "app/one", "Images": [{**image, "Labels": value}]}
            ]
        for case, results in cases.items():
            with self.subTest(case):
                registry = FakeRegistry()
                index = {"Results": results}
                before = json.dumps(index)
                updated, problems, _ = enrich_index.enrich(index, registry, verbose=False)
                self.assertEqual(json.dumps(index), before)
                self.assertEqual(updated, 0)
                self.assertEqual(len(problems), 1)
                self.assertIn("malformed index entry", problems[0])
                self.assertEqual(registry.calls, [])

    def test_entries_after_a_malformed_one_are_still_read(self):
        index = make_index({"Architecture": "amd64"}, {"Digest": "sha256:a"})
        index["Results"].insert(0, "x")
        registry = FakeRegistry()
        enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(registry.calls, [("app/one", "sha256:a")])

    def test_adds_missing_appstream_labels(self):
        index = make_index({"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": {}})
        registry = FakeRegistry(
            labels_by_repo={
                "app/one": {
                    "org.freedesktop.appstream.appdata": APPDATA_OK,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
            }
        )
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(updated, 1)
        self.assertEqual(problems, [])
        self.assertEqual(warnings, [])
        labels = index["Results"][0]["Images"][0]["Labels"]
        self.assertIn("org.freedesktop.appstream.appdata", labels)

    def test_null_labels_tolerated(self):
        index = make_index({"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": None})
        registry = FakeRegistry(
            labels_by_repo={"app/one": {"org.freedesktop.appstream.icon-64": "i"}}
        )
        updated, _, _ = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(updated, 1)
        self.assertEqual(index["Results"][0]["Images"][0]["Labels"],
                         {"org.freedesktop.appstream.icon-64": "i"})

    def test_changed_values_reported_not_empty_added(self):
        key = "org.freedesktop.appstream.icon-64"
        index = make_index(
            {"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": {key: "old"}}
        )
        registry = FakeRegistry(labels_by_repo={"app/one": {key: "new"}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            updated, _, _ = enrich_index.enrich(index, registry, verbose=True)
        self.assertEqual(updated, 1)
        self.assertNotIn("added \n", buf.getvalue())
        self.assertIn(f"updated {key}", buf.getvalue())

    def test_already_complete_reports_no_update(self):
        labels = {
            "org.freedesktop.appstream.appdata": APPDATA_OK,
            "org.freedesktop.appstream.icon-64": "icon64",
            "org.freedesktop.appstream.icon-128": "icon128",
        }
        index = make_index(
            {"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": dict(labels)}
        )
        registry = FakeRegistry(labels_by_repo={"app/one": labels})
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(updated, 0)
        self.assertEqual(problems, [])
        self.assertEqual(warnings, [])

    def test_registry_error_becomes_problem_not_crash(self):
        index = make_index({"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": {}})
        registry = FakeRegistry(errors={"app/one": "401 unauthorized"})
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(updated, 0)
        self.assertEqual(len(problems), 1)
        self.assertIn("could not read labels", problems[0])

    def test_missing_appstream_metadata_is_a_problem(self):
        index = make_index({"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": {}})
        registry = FakeRegistry(labels_by_repo={"app/one": {}})
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("no AppStream metadata", problems[0])

    def test_zero_screenshots_is_a_warning_not_a_problem(self):
        index = make_index({"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": {}})
        registry = FakeRegistry(
            labels_by_repo={
                "app/one": {
                    "org.freedesktop.appstream.appdata": APPDATA_NO_SHOTS,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
            }
        )
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(problems, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("no <screenshots>", warnings[0])

    def test_unparseable_appdata_is_a_problem(self):
        index = make_index({"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": {}})
        registry = FakeRegistry(
            labels_by_repo={
                "app/one": {
                    "org.freedesktop.appstream.appdata": APPDATA_BROKEN,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
            }
        )
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("does not parse", problems[0])

    def test_site_icon_stripped_appdata_matches_registry_and_keeps_existing(self):
        site_appdata = (
            "<component><screenshots><screenshot>x</screenshot></screenshots></component>\n"
            '    <icon type="remote" width="128" height="128">'
            "https://tunaos.org/flatpak/icons/foo.png</icon>\n"
        )
        registry_appdata = (
            "<component><screenshots><screenshot>x</screenshot></screenshots></component>\n"
        )
        index = make_index(
            {
                "Digest": "sha256:aaa",
                "Architecture": "amd64",
                "Labels": {
                    "org.freedesktop.appstream.appdata": site_appdata,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                },
            }
        )
        registry = FakeRegistry(
            labels_by_repo={
                "app/one": {
                    "org.freedesktop.appstream.appdata": registry_appdata,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
            }
        )
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(updated, 0)
        self.assertEqual(
            index["Results"][0]["Images"][0]["Labels"]["org.freedesktop.appstream.appdata"],
            site_appdata,
        )

    def test_multiple_images_processed_independently(self):
        index = make_index(
            {"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": {}},
            {"Digest": "sha256:bbb", "Architecture": "arm64", "Labels": {}},
        )
        registry = FakeRegistry(
            labels_by_repo={
                "app/one": {
                    "org.freedesktop.appstream.appdata": APPDATA_OK,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
            }
        )
        updated, problems, warnings = enrich_index.enrich(index, registry, verbose=False)
        self.assertEqual(updated, 2)
        self.assertEqual(len(registry.calls), 2)


class NonStringLabelTests(unittest.TestCase):
    """Registry and index JSON may carry any JSON type as a label value."""

    GOOD = {
        "org.freedesktop.appstream.appdata": APPDATA_OK,
        "org.freedesktop.appstream.icon-64": "icon64",
        "org.freedesktop.appstream.icon-128": "icon128",
    }

    def cases(self):
        """Yield (source, label name, index labels, registry labels)."""
        for name in self.GOOD:
            for value in (5, None, [], {}):
                bad = {**self.GOOD, name: value}
                for source, existing, published in (
                    ("registry", {}, bad),
                    ("index", bad, self.GOOD),
                ):
                    yield source, name, dict(existing), dict(published)

    def test_enrich_reports_problem(self):
        for source, name, existing, published in self.cases():
            with self.subTest(source=source, existing=existing, published=published):
                index = make_index(
                    {"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": dict(existing)}
                )
                registry = FakeRegistry(labels_by_repo={"app/one": published})
                updated, problems, _ = enrich_index.enrich(index, registry, verbose=False)
                self.assertEqual(updated, 0)
                self.assertEqual(len(problems), 1)
                self.assertIn(f"{source} label {name} is not a string", problems[0])
                self.assertEqual(index["Results"][0]["Images"][0]["Labels"], existing)

    def test_main_returns_1_without_writing(self):
        for source, _name, existing, published in self.cases():
            with self.subTest(source=source, existing=existing, published=published):
                index = make_index(
                    {"Digest": "sha256:aaa", "Architecture": "amd64", "Labels": existing}
                )
                index["Registry"] = enrich_index.EXPECTED_REGISTRY
                for flags in ([], ["--check"]):
                    with tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / "index.json"
                        path.write_text(json.dumps(index))
                        before = path.read_bytes()
                        with (
                            patch.object(
                                enrich_index.Registry, "image_labels", return_value=published
                            ),
                            patch("sys.argv", ["enrich-index.py", str(path), *flags]),
                            contextlib.redirect_stdout(io.StringIO()),
                            contextlib.redirect_stderr(io.StringIO()),
                        ):
                            self.assertEqual(enrich_index.main(), 1)
                        self.assertEqual(path.read_bytes(), before)


class ScreenshotCountTests(unittest.TestCase):
    """Cover the screenshot audit in scripts/enrich-index.py.

    An app with metadata but no screenshots renders an empty frame in a
    software centre. That is invisible from the index unless something looks
    inside the catalogue, which is what this guards.
    """

    def catalogue(self, body):
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<components version="0.8" origin="flatpak">'
            '<component type="desktop-application">'
            "<id>org.tunaos.demo</id>" + body + "</component></components>"
        )

    def test_counts_screenshots(self):
        body = (
            "<screenshots>"
            '<screenshot type="default"><image>https://e/1.png</image></screenshot>'
            "<screenshot><image>https://e/2.png</image></screenshot>"
            "</screenshots>"
        )
        self.assertEqual(enrich_index.screenshot_count(self.catalogue(body)), 2)

    def test_no_screenshots_is_zero_not_none(self):
        # Zero and unparseable must stay distinguishable: one is a presentation
        # problem, the other a broken catalogue.
        self.assertEqual(enrich_index.screenshot_count(self.catalogue("")), 0)

    def test_empty_screenshots_element_is_zero(self):
        self.assertEqual(
            enrich_index.screenshot_count(self.catalogue("<screenshots></screenshots>")), 0
        )

    def test_unparseable_catalogue_is_none(self):
        self.assertIsNone(enrich_index.screenshot_count("<components><broken"))

    def test_lone_surrogate_catalogue_is_none(self):
        catalogue = json.loads('"<components>\\ud800</components>"')
        self.assertIsNone(enrich_index.screenshot_count(catalogue))

    def test_non_string_catalogue_is_none(self):
        for bad in (5, None, [], {}):
            with self.subTest(value=bad):
                self.assertIsNone(enrich_index.screenshot_count(bad))

    def test_billion_laughs_doctype_is_none(self):
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE lolz ['
            '<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]'
            "><components><component><id>x</id>"
            "<screenshots><screenshot>x</screenshot></screenshots>"
            "</component></components>&lol2;"
        )
        self.assertIsNone(enrich_index.screenshot_count(catalogue))

    def test_external_entity_doctype_is_none(self):
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE components ['
            '<!ENTITY xxe SYSTEM "file:///etc/hostname">'
            "]>"
            "><components><component><id>x</id>"
            "<screenshots><screenshot>x</screenshot></screenshots>"
            "</component></components>&xxe;"
        )
        self.assertIsNone(enrich_index.screenshot_count(catalogue))

    def test_doctype_text_inside_comment_is_not_rejected(self):
        # A <!DOCTYPE> written inside a comment is text, not a declaration. The
        # parser-based rejection must not treat it as a real DTD.
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<components><component><id>x</id>"
            "<!-- documentation only: <!DOCTYPE foo> -->"
            "<screenshots><screenshot>x</screenshot></screenshots>"
            "</component></components>"
        )
        self.assertEqual(enrich_index.screenshot_count(catalogue), 1)

    def test_site_icon_extension_does_not_make_catalogue_stale(self):
        # Pin prepare-flatpak-icons.mjs's stock-icon insertion format; see the
        # producer link beside SITE_ICON. Preserve the registry's stock icon.
        original = self.catalogue(
            '<name>Demo</name>\n    <icon type="stock">org.tunaos.demo</icon>\n'
        )
        remote_icon = (
            '<icon type="remote" width="128" height="128">'
            'https://tunaos.org/flatpak/icons/org.tunaos.demo-x86_64.png'
            '</icon>\n'
        )
        enriched = original.replace(
            '<icon type="stock">', remote_icon + '    <icon type="stock">'
        )
        self.assertEqual(enrich_index.without_site_icon(enriched), original)


class EnrichIndexTests(unittest.TestCase):
    """Cover enrich() and main() in scripts/enrich-index.py."""

    def test_enrich_success_and_warnings(self):
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<components version="0.8" origin="flatpak">'
            '<component type="desktop-application">'
            '<id>org.tunaos.demo</id>'
            '</component></components>'
        )
        mock_registry = MagicMock()
        mock_registry.image_labels.return_value = {
            "org.freedesktop.appstream.appdata": catalogue,
            "org.freedesktop.appstream.icon-64": "data:image/png;base64,123",
            "org.freedesktop.appstream.icon-128": "data:image/png;base64,456",
        }
        index_data = {
            "Results": [
                {
                    "Name": "tuna-os/demo",
                    "Images": [
                        {
                            "Architecture": "amd64",
                            "Digest": "sha256:" + "a" * 64,
                            "Labels": {},
                        }
                    ],
                }
            ]
        }
        updated, problems, warnings = enrich_index.enrich(
            index_data, mock_registry, verbose=False
        )
        self.assertEqual(updated, 1)
        self.assertEqual(len(problems), 0)
        self.assertEqual(len(warnings), 1)
        self.assertIn("no <screenshots> declared", warnings[0])

    def test_enrich_registry_error_and_missing_metadata(self):
        mock_registry = MagicMock()
        mock_registry.image_labels.side_effect = RegistryError("404 Not Found")
        index_data = {
            "Results": [
                {
                    "Name": "tuna-os/demo",
                    "Images": [{"Architecture": "amd64", "Digest": "sha256:" + "a" * 64}],
                }
            ]
        }
        updated, problems, warnings = enrich_index.enrich(
            index_data, mock_registry, verbose=False
        )
        self.assertEqual(updated, 0)
        self.assertEqual(len(problems), 1)
        self.assertIn("could not read labels", problems[0])

        mock_registry.image_labels.side_effect = None
        mock_registry.image_labels.return_value = {}
        index_data_2 = {
            "Results": [
                {
                    "Name": "tuna-os/demo",
                    "Images": [
                        {
                            "Architecture": "amd64",
                            "Digest": "sha256:" + "a" * 64,
                            "Labels": {},
                        }
                    ],
                }
            ]
        }
        updated, problems, warnings = enrich_index.enrich(
            index_data_2, mock_registry, verbose=False
        )
        self.assertEqual(updated, 0)
        self.assertEqual(len(problems), 1)
        self.assertIn("image has no AppStream metadata", problems[0])

    def test_main_check_mode(self):
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<components version="0.8" origin="flatpak">'
            '<component type="desktop-application">'
            '<id>org.tunaos.demo</id>'
            '<screenshots><screenshot><image>https://e/1.png</image></screenshot></screenshots>'
            '</component></components>'
        )
        index = {
            "Registry": "https://ghcr.io",
            "Results": [
                {
                    "Name": "tuna-os/demo",
                    "Images": [
                        {
                            "Architecture": "amd64",
                            "Digest": "sha256:" + "a" * 64,
                            "Labels": {
                                "org.freedesktop.appstream.appdata": catalogue,
                                "org.freedesktop.appstream.icon-64": "icon64",
                                "org.freedesktop.appstream.icon-128": "icon128",
                            },
                        }
                    ],
                }
            ],
        }

        with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
            json.dump(index, tmp)
            tmp_path = Path(tmp.name)

        try:
            with patch.object(enrich_index.Registry, "image_labels") as mock_labels:
                mock_labels.return_value = {
                    "org.freedesktop.appstream.appdata": catalogue,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
                with patch("sys.argv", ["enrich-index.py", str(tmp_path), "--check"]):
                    res = enrich_index.main()
                    self.assertEqual(res, 0)
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_main_prints_screenshot_warnings_without_failing(self):
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<components version="0.8" origin="flatpak">'
            '<component type="desktop-application"><id>org.tunaos.demo</id></component>'
            '</components>'
        )
        labels = {
            "org.freedesktop.appstream.appdata": catalogue,
            "org.freedesktop.appstream.icon-64": "icon64",
            "org.freedesktop.appstream.icon-128": "icon128",
        }
        index = {
            "Registry": "https://ghcr.io",
            "Results": [{"Name": "tuna-os/demo", "Images": [
                {"Architecture": "amd64", "Digest": "sha256:" + "a" * 64, "Labels": dict(labels)}
            ]}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.json"
            path.write_text(json.dumps(index))
            stderr = io.StringIO()
            with (patch.object(enrich_index.Registry, "image_labels", return_value=labels),
                  patch("sys.argv", ["enrich-index.py", str(path), "--check"]),
                  contextlib.redirect_stdout(io.StringIO()),
                  contextlib.redirect_stderr(stderr)):
                res = enrich_index.main()
        self.assertEqual(res, 0)
        self.assertIn("no <screenshots> declared", stderr.getvalue())

    def test_main_write_mode_and_check_failures(self):
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<components version="0.8" origin="flatpak">'
            '<component type="desktop-application">'
            '<id>org.tunaos.demo</id>'
            '<screenshots><screenshot><image>https://e/1.png</image></screenshot></screenshots>'
            '</component></components>'
        )
        index = {
            "Registry": "https://ghcr.io",
            "Results": [
                {
                    "Name": "tuna-os/demo",
                    "Images": [
                        {
                            "Architecture": "amd64",
                            "Digest": "sha256:" + "a" * 64,
                            "Labels": {},
                        }
                    ],
                }
            ],
        }

        with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
            json.dump(index, tmp)
            tmp_path = Path(tmp.name)

        try:
            with patch.object(enrich_index.Registry, "image_labels") as mock_labels:
                mock_labels.return_value = {
                    "org.freedesktop.appstream.appdata": catalogue,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
                with patch("sys.argv", ["enrich-index.py", str(tmp_path), "--check"]):
                    res = enrich_index.main()
                    self.assertEqual(res, 1)

                with patch("sys.argv", ["enrich-index.py", str(tmp_path)]):
                    res = enrich_index.main()
                    self.assertEqual(res, 0)

                with patch("sys.argv", ["enrich-index.py", str(tmp_path)]):
                    res = enrich_index.main()
                    self.assertEqual(res, 0)
        finally:
            tmp_path.unlink(missing_ok=True)



    def test_main_reports_unreadable_index_without_traceback(self):
        cases = {"malformed JSON": b"{broken\n", "not UTF-8": b"\xff\xfe{", "missing": None}
        for case, content in cases.items():
            for flags in ([], ["--check"]):
                with self.subTest(case, flags=flags), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "index.json"
                    if content is not None:
                        path.write_bytes(content)
                    err = io.StringIO()
                    with (
                        patch.object(sys, "argv", ["enrich-index.py", str(path), *flags]),
                        contextlib.redirect_stderr(err),
                    ):
                        self.assertEqual(enrich_index.main(), 1)
                    self.assertEqual(len(err.getvalue().splitlines()), 1)
                    self.assertIn(str(path), err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
                    if content is None:
                        self.assertFalse(path.exists())
                    else:
                        self.assertEqual(path.read_bytes(), content)

    def test_main_refuses_index_that_names_another_registry(self):
        # Flatpak pulls from the registry the index names, and the token is
        # sent to that host. A run on such an index must stop before a
        # registry client exists, in both modes, and leave the file alone.
        index = {"Registry": "https://registry.example", "Results": []}
        with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
            json.dump(index, tmp)
            tmp_path = Path(tmp.name)
        before = tmp_path.read_text()

        try:
            for mode in (["--check"], []):
                with self.subTest(mode=mode):
                    argv = ["enrich-index.py", str(tmp_path), "--token", "t", *mode]
                    with (
                        patch.object(enrich_index, "Registry") as registry_class,
                        patch("sys.argv", argv),
                    ):
                        res = enrich_index.main()
                    self.assertEqual(res, 1)
                    registry_class.assert_not_called()
                    self.assertEqual(tmp_path.read_text(), before)
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_main_refuses_index_without_a_registry(self):
        with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
            json.dump({"Results": []}, tmp)
            tmp_path = Path(tmp.name)

        try:
            with (
                patch.object(enrich_index, "Registry") as registry_class,
                patch("sys.argv", ["enrich-index.py", str(tmp_path), "--check"]),
            ):
                res = enrich_index.main()
            self.assertEqual(res, 1)
            registry_class.assert_not_called()
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_main_rejects_non_object_index_without_traceback(self):
        for text in ("[]", "null", '"x"', "1", "true"):
            for mode in (["--check"], []):
                with self.subTest(index=text, mode=mode):
                    with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
                        tmp.write(text + "\n")
                        tmp_path = Path(tmp.name)
                    try:
                        argv = ["enrich-index.py", str(tmp_path), *mode]
                        stderr = io.StringIO()
                        with (
                            patch.object(enrich_index, "Registry") as registry_class,
                            patch("sys.argv", argv),
                            contextlib.redirect_stderr(stderr),
                        ):
                            res = enrich_index.main()
                        self.assertEqual(res, 1)
                        registry_class.assert_not_called()
                        lines = stderr.getvalue().splitlines()
                        self.assertEqual(len(lines), 1)
                        self.assertIn("malformed index", lines[0])
                        self.assertEqual(tmp_path.read_text(), text + "\n")
                    finally:
                        tmp_path.unlink(missing_ok=True)

    def test_main_registry_option_names_the_expected_registry(self):
        index = {"Registry": "https://registry.example", "Results": []}
        with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
            json.dump(index, tmp)
            tmp_path = Path(tmp.name)

        try:
            argv = [
                "enrich-index.py", str(tmp_path), "--check", "--token", "t",
                "--registry", "https://registry.example",
            ]
            with (
                patch.object(enrich_index, "Registry") as registry_class,
                patch("sys.argv", argv),
            ):
                res = enrich_index.main()
            self.assertEqual(res, 0)
            registry_class.assert_called_once_with("https://registry.example", token="t")
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_main_skips_write_on_registry_error(self):
        # A registry read failure leaves reconciliation incomplete; main() must
        # refuse to write and report failure, leaving the index byte-for-byte
        # as it was.
        index = {
            "Registry": "https://ghcr.io",
            "Results": [
                {
                    "Name": "tuna-os/demo",
                    "Images": [
                        {
                            "Architecture": "amd64",
                            "Digest": "sha256:" + "a" * 64,
                            "Labels": {},
                        }
                    ],
                }
            ],
        }
        with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
            json.dump(index, tmp)
            tmp_path = Path(tmp.name)
        original = tmp_path.read_text()
        try:
            with (
                patch.object(
                    enrich_index.Registry, "image_labels",
                    side_effect=RegistryError("404 Not Found"),
                ),
                patch("sys.argv", ["enrich-index.py", str(tmp_path)]),
            ):
                res = enrich_index.main()
                self.assertEqual(res, 1)
            self.assertEqual(tmp_path.read_text(), original)
        finally:
            tmp_path.unlink(missing_ok=True)

    def run_repair(self, path, labels_by_repo, errors=None):
        """Run main() in repair mode against a fake registry."""
        registry = FakeRegistry(labels_by_repo, errors)
        with (
            patch.object(enrich_index, "Registry", return_value=registry),
            patch("sys.argv", ["enrich-index.py", str(path)]),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return enrich_index.main()

    def write_two_app_index(self, directory):
        index = {
            "Registry": "https://ghcr.io",
            "Results": [
                {"Name": name, "Images": [
                    {"Architecture": "amd64", "Digest": "sha256:" + char * 64, "Labels": {}}
                ]}
                for name, char in (("app/one", "a"), ("app/two", "b"))
            ],
        }
        path = Path(directory) / "index.json"
        path.write_text(json.dumps(index))
        return path

    def test_main_late_problem_leaves_index_unchanged(self):
        # The first image has a pending repair; a hard problem on a later image
        # must keep that repair from being written on its own.
        good = dict.fromkeys(enrich_index.APPSTREAM_LABELS, "icon")
        good[enrich_index.APPDATA_LABEL] = APPDATA_OK
        cases = {
            "registry error": ({"app/one": good}, {"app/two": "404 Not Found"}),
            "missing metadata": ({"app/one": good, "app/two": {}}, None),
            "unparseable catalogue": (
                {
                    "app/one": good,
                    "app/two": {**good, enrich_index.APPDATA_LABEL: APPDATA_BROKEN},
                },
                None,
            ),
        }
        for name, (labels, errors) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                path = self.write_two_app_index(tmp)
                before = path.read_bytes()
                self.assertEqual(self.run_repair(path, labels, errors), 1)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_main_reports_lone_surrogate_catalogue_without_traceback(self):
        good = dict.fromkeys(enrich_index.APPSTREAM_LABELS, "icon")
        good[enrich_index.APPDATA_LABEL] = APPDATA_OK
        bad = {**good, enrich_index.APPDATA_LABEL: "<components>\ud800</components>"}
        labels = {"app/one": good, "app/two": bad}
        for mode in (["--check"], []):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                path = self.write_two_app_index(tmp)
                before = path.read_bytes()
                stderr = io.StringIO()
                with (
                    patch.object(enrich_index, "Registry", return_value=FakeRegistry(labels)),
                    patch("sys.argv", ["enrich-index.py", str(path), *mode]),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(stderr),
                ):
                    res = enrich_index.main()
                self.assertEqual(res, 1)
                self.assertIn(
                    "! app/two (amd64): AppStream catalogue does not parse", stderr.getvalue()
                )
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_main_repair_applies_every_change_and_is_idempotent(self):
        # app/two has no screenshots: a warning, which must not block the write.
        one = dict.fromkeys(enrich_index.APPSTREAM_LABELS, "icon")
        one[enrich_index.APPDATA_LABEL] = APPDATA_OK
        two = {**one, enrich_index.APPDATA_LABEL: APPDATA_NO_SHOTS}
        labels = {"app/one": one, "app/two": two}
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_two_app_index(tmp)
            self.assertEqual(self.run_repair(path, labels), 0)
            repaired = path.read_bytes()
            written = {
                result["Name"]: result["Images"][0]["Labels"]
                for result in json.loads(repaired)["Results"]
            }
            self.assertEqual(written, labels)
            self.assertEqual(self.run_repair(path, labels), 0)
            self.assertEqual(path.read_bytes(), repaired)

    def test_main_write_is_atomic_no_temp_left_behind(self):
        catalogue = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<components version="0.8" origin="flatpak">'
            '<component type="desktop-application">'
            '<id>org.tunaos.demo</id>'
            '<screenshots><screenshot><image>https://e/1.png</image></screenshot></screenshots>'
            '</component></components>'
        )
        index = {
            "Registry": "https://ghcr.io",
            "Results": [
                {
                    "Name": "tuna-os/demo",
                    "Images": [
                        {
                            "Architecture": "amd64",
                            "Digest": "sha256:" + "a" * 64,
                            "Labels": {},
                        }
                    ],
                }
            ],
        }
        with tempfile.NamedTemporaryFile("w+", delete=False) as tmp:
            json.dump(index, tmp)
            tmp_path = Path(tmp.name)
        original = tmp_path.read_text()
        try:
            with patch.object(enrich_index.Registry, "image_labels") as mock_labels:
                mock_labels.return_value = {
                    "org.freedesktop.appstream.appdata": catalogue,
                    "org.freedesktop.appstream.icon-64": "icon64",
                    "org.freedesktop.appstream.icon-128": "icon128",
                }
                with patch("sys.argv", ["enrich-index.py", str(tmp_path)]):
                    res = enrich_index.main()
                    self.assertEqual(res, 0)
            new = json.loads(tmp_path.read_text())
            labels = new["Results"][0]["Images"][0]["Labels"]
            self.assertIn("org.freedesktop.appstream.appdata", labels)
            self.assertNotEqual(tmp_path.read_text(), original)
            self.assertEqual(list(tmp_path.parent.glob(f".{tmp_path.name}.*.tmp")), [])
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_write_index_atomic_cleans_up_on_failure(self):
        # If the write fails after the temp file exists, the temp file must be
        # removed and the original index left untouched.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "index.json"
            path.write_text("{}\n")
            before = sorted(p.name for p in Path(d).iterdir())
            with (
                patch.object(enrich_index.os, "replace", side_effect=OSError("boom")),
                self.assertRaises(OSError),
            ):
                enrich_index.write_index_atomic(path, {"a": 1})
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), before)
            self.assertEqual(path.read_text(), "{}\n")

    def test_write_index_atomic_preserves_mode(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "index.json"
            path.write_text("{}\n")
            path.chmod(0o640)
            enrich_index.write_index_atomic(path, {"a": 1})
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_write_index_atomic_creates_missing_destination(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "index.json"
            enrich_index.write_index_atomic(path, {"a": 1})
            self.assertEqual(json.loads(path.read_text()), {"a": 1})


if __name__ == "__main__":
    unittest.main()
