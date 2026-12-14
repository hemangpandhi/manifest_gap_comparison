import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import manifest_gap as mg  # noqa: E402

OLD = """<?xml version="1.0"?>
<manifest>
  <remote name="aosp" fetch=".." />
  <default revision="refs/tags/old" remote="aosp" />
  <project path="build/make" name="platform/build" groups="pdk">
    <linkfile src="envsetup.sh" dest="build/envsetup.sh" />
  </project>
  <project path="external/foo" name="platform/external/foo" />
  <project path="packages/old" name="platform/packages/old" />
  <project path="device/x" name="device/x-old" />
  <project path="prebuilts/a" name="platform/prebuilts/a" clone-depth="1" />
</manifest>
"""

NEW = """<?xml version="1.0"?>
<manifest>
  <remote name="aosp" fetch=".." />
  <default revision="refs/tags/new" remote="aosp" />
  <project path="build/make" name="platform/build" groups="pdk,sysui">
    <linkfile src="envsetup.sh" dest="build/envsetup.sh" />
    <copyfile src="core/root.mk" dest="Makefile" />
  </project>
  <project path="external/bar/foo" name="platform/external/foo" />
  <project path="packages/new" name="platform/packages/new" />
  <project path="device/x" name="device/x-new" />
  <project path="prebuilts/a" name="platform/prebuilts/a" clone-depth="2" />
  <project path="tmp" name="tmp" />
  <remove-project name="tmp" />
</manifest>
"""


class ParseTest(unittest.TestCase):
    def test_defaults_and_children(self):
        m = mg.parse_manifest(OLD, "old")
        self.assertEqual(m.default_revision, "refs/tags/old")
        b = m.projects["build/make"]
        self.assertEqual(b.revision, "refs/tags/old")
        self.assertEqual(b.remote, "aosp")
        self.assertEqual(b.linkfiles, ["envsetup.sh -> build/envsetup.sh"])

    def test_remove_project(self):
        self.assertNotIn("tmp", mg.parse_manifest(NEW).projects)

    def test_extend_project_and_include(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "inc.xml").write_text(OLD)
            Path(d, "top.xml").write_text(
                '<manifest><include name="inc.xml"/>'
                '<extend-project name="platform/build" groups="extra" revision="abc"/></manifest>')
            m = mg.load_manifest_file(Path(d, "top.xml"))
        self.assertIn("extra", m.projects["build/make"].groups)
        self.assertEqual(m.projects["build/make"].revision, "abc")

    def test_missing_default(self):
        with self.assertRaises(ValueError):
            mg.parse_manifest("<manifest/>")


class DiffTest(unittest.TestCase):
    def setUp(self):
        self.d = mg.diff_manifests(mg.parse_manifest(OLD, "old"), mg.parse_manifest(NEW, "new"))

    def test_added_removed(self):
        self.assertEqual([x["path"] for x in self.d["added"]], ["packages/new"])
        self.assertEqual([x["path"] for x in self.d["removed"]], ["packages/old"])

    def test_moved(self):
        self.assertEqual(self.d["moved"], [{"name": "platform/external/foo",
                                            "old_path": "external/foo",
                                            "new_path": "external/bar/foo"}])
        self.assertIn("external/bar/foo", self.d["common_paths"])

    def test_replaced(self):
        self.assertEqual(self.d["replaced"], [{"path": "device/x", "old_name": "device/x-old",
                                               "new_name": "device/x-new"}])

    def test_attribute_changes(self):
        ch = {x["path"]: x["changes"] for x in self.d["attribute_changes"]}
        self.assertEqual(ch["build/make"]["groups"], {"added": ["sysui"], "removed": []})
        self.assertEqual(ch["build/make"]["copyfiles"]["added"], ["core/root.mk -> Makefile"])
        self.assertEqual(ch["prebuilts/a"]["clone_depth"], {"old": "1", "new": "2"})

    def test_reports_written(self):
        with tempfile.TemporaryDirectory() as d:
            mg.write_reports(Path(d), self.d, None)
            report = Path(d, "report.md").read_text()
            self.assertIn("Added projects (1)", report)
            self.assertTrue(Path(d, "projects.csv").exists())


class FakeGitiles:
    """Old side has commits o1 (cherry-picked to new as n2) and o2 (a real gap)."""
    def log(self, project, rng, page=10000, cap=0):
        old, new = rng.split("..")
        if new == "refs/tags/new":
            return [{"commit": "n1", "subject": "new feature", "change_id": "I1", "author": "", "time": ""},
                    {"commit": "n2", "subject": "fix crash (cherry-pick)", "change_id": "Iaaa", "author": "", "time": ""}], False
        return [{"commit": "o1", "subject": "fix crash", "change_id": "Iaaa", "author": "", "time": ""},
                {"commit": "o2", "subject": "lts only fix", "change_id": "Ibbb", "author": "", "time": ""}], False


class CommitTest(unittest.TestCase):
    def test_gap_matching_by_change_id(self):
        r = mg._commit_job(FakeGitiles(), "p", "refs/tags/old", "refs/tags/new", 0, 0)
        self.assertEqual(r["new_commits"], 2)
        self.assertEqual(r["old_only_commits"], 2)
        self.assertEqual([c["commit"] for c in r["gap_commits"]], ["o2"])


if __name__ == "__main__":
    unittest.main()
