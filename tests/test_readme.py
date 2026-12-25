"""The README's "Available apps" table is what people copy install commands from.

A typo there fails at `flatpak install` time with "Nothing matches", on the
user's machine, with nothing in CI to notice. These tests hold the table to
the shape Flatpak itself accepts.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ROW = re.compile(
    r"^\| (?P<app>[^|]+?) \| (?P<home>[^|]+?) \| `flatpak install tuna-os (?P<id>[^`]+)` \|$"
)

# flatpak's own rule (common/flatpak-utils-base.c, flatpak_is_valid_name):
# at least three dot-separated elements, each starting with a letter or
# underscore and made of [A-Za-z0-9_-], 255 characters at most.
ELEMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def available_apps():
    """Return one (app, app ID, current home) tuple for each table row."""
    text = (ROOT / "README.md").read_text()
    section = text.split("## Available apps", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        if not line.startswith("|") or line.startswith(("| App ", "|---")):
            continue
        match = ROW.match(line)
        if match is None:
            raise AssertionError(f"malformed Available apps row: {line!r}")
        rows.append((match["app"], match["id"], match["home"]))
    return rows


class AvailableAppsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = available_apps()

    def test_table_is_not_empty(self):
        self.assertTrue(self.rows)

    def test_every_app_id_is_a_valid_flatpak_name(self):
        for app, app_id, _ in self.rows:
            with self.subTest(app=app):
                self.assertLessEqual(len(app_id), 255)
                elements = app_id.split(".")
                self.assertGreaterEqual(len(elements), 3, app_id)
                for element in elements:
                    self.assertRegex(element, ELEMENT)

    def test_app_ids_are_unique(self):
        ids = [app_id for _, app_id, _ in self.rows]
        self.assertEqual(len(ids), len(set(ids)))

    def test_compass_uses_its_own_id(self):
        # Compass publishes under the ID its manifest declares
        # (packaging/flatpak/org.tunaos.compass.yaml in tuna-os/compass).
        # The old com.vicinae.Vicinae row would install nothing.
        self.assertIn(("Compass", "org.tunaos.compass"), [row[:2] for row in self.rows])
        self.assertNotIn("com.vicinae.Vicinae", [app_id for _, app_id, _ in self.rows])

    def test_every_app_gives_its_current_home_or_says_there_is_none(self):
        # The remote is frozen, so its own install command is not a home.
        for app, app_id, home in self.rows:
            with self.subTest(app=app):
                if home.startswith("None known"):
                    continue
                self.assertRegex(home, r"\]\(https://[^)]+\)")
                self.assertNotIn("tunaos.org/flatpak", home)
                if "flatpark.org" in home:
                    self.assertIn(f"(https://flatpark.org/apps/{app_id}/)", home)


def publish_template():
    text = (ROOT / "README.md").read_text()
    after = text.split("Create `.github/workflows/publish-flatpak.yml`:", 1)[1]
    return after.split("```yaml\n", 1)[1].split("\n```", 1)[0]


class PublishTemplateTests(unittest.TestCase):
    """New app repositories copy this workflow, and zizmor does not read Markdown.

    The build job runs the app's whole build in a privileged container, so it
    must not hold a token that can push to the registry.
    """

    @classmethod
    def setUpClass(cls):
        cls.template = publish_template()
        cls.build, cls.publish = cls.template.split("\n  publish:\n", 1)

    def test_only_the_publish_job_can_write_packages(self):
        self.assertNotIn("write", self.build)
        self.assertEqual(self.publish.count("packages: write"), 1)

    def test_checkouts_keep_no_token_unless_they_push(self):
        steps = re.split(r"\n      - ", self.template)
        checkouts = [step for step in steps if "uses: actions/checkout@" in step]
        self.assertTrue(checkouts)
        for step in checkouts:
            if "token:" not in step:
                self.assertIn("persist-credentials: false", step)

    def test_run_steps_expand_no_expressions(self):
        for step in re.split(r"\n      - ", self.template):
            if "run: |" in step:
                self.assertNotIn("${{", step.split("run: |", 1)[1])


class NoCatalogCopyTests(unittest.TestCase):
    """The README says this repository keeps no copy of the catalog.

    Flatpak reads an ``oci+https`` remote from ``index/static`` below the
    remote's URL. Until #224 the root ``tuna-os.flatpakrepo`` named this
    repository's own GitHub Pages site as that URL, and a Pages branch build
    publishes the committed tree as it is. A machine that added the remote
    from that file still asks the site for ``index/static``, so a file at that
    path is a second catalog for it: one that no production check reads.
    """

    def test_no_index_directory_is_in_the_tree(self):
        self.assertFalse(
            (ROOT / "index").exists(),
            "index/ is back in the tree. The catalog lives in tuna-os/docs "
            "(README, Catalog ownership); delete this copy. Pass --index-file "
            "to scripts/update-index.py to write a scratch index elsewhere.",
        )


class IndexFormatTests(unittest.TestCase):
    """scripts/update-index.py writes an object, not an array."""

    def test_index_format_describes_the_registry_and_results_object(self):
        text = (ROOT / "README.md").read_text()
        section = text.split("\n## Index format\n", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("JSON array", section)
        self.assertIn("JSON object", section)
        for key in ("Registry", "Results", "Name", "Images"):
            self.assertIn(f"`{key}`", section)


class RetiredRemoteNoticeTests(unittest.TestCase):
    """A machine that added the remote before it was retired still uses it.

    No new build reaches the index, so that machine gets no more updates for
    the apps it installed from here. The top of the README must say so, and
    say how to leave, before the first section.
    """

    @classmethod
    def setUpClass(cls):
        text = (ROOT / "README.md").read_text()
        cls.notice = text.split("\n## ", 1)[0]

    def test_notice_says_that_updates_and_security_fixes_stop(self):
        self.assertIn("gets no more updates", self.notice)
        self.assertIn("security fixes", self.notice)

    def test_notice_gives_the_command_that_removes_the_remote(self):
        self.assertIn("flatpak remote-delete tuna-os", self.notice)

    def test_docs_add_the_retired_remote_only_in_retired_sections(self):
        """A reader who lands on a section must not add the frozen remote."""
        docs = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]
        for path in sorted(docs):
            for section in re.split(r"^## ", path.read_text(), flags=re.MULTILINE):
                heading = section.split("\n", 1)[0]
                for line in section.splitlines():
                    if "remote-add" not in line or "tuna" not in line:
                        continue
                    with self.subTest(file=path.name, line=line.strip()):
                        self.assertIn("(retired", heading)
                        self.assertIn("\n> **Retired.**", section)


if __name__ == "__main__":
    unittest.main()
