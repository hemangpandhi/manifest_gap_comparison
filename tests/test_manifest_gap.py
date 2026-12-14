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
            _, m = mg.load_manifest(str(Path(d, "top.xml")), mg.Hosts.from_file(None))
        self.assertIn("extra", m.projects["build/make"].groups)
        self.assertEqual(m.projects["build/make"].revision, "abc")

    def test_missing_default(self):
        with self.assertRaises(mg.GapError):
            mg.parse_manifest('<manifest><project name="x"/></manifest>')

    def test_bad_xml(self):
        with self.assertRaises(mg.GapError):
            mg.parse_manifest("<manifest>")
        with self.assertRaises(mg.GapError):
            mg.parse_manifest("<html/>")

    def test_remote_revision_fallback(self):
        m = mg.parse_manifest('<manifest><remote name="r" fetch="https://h" revision="main"/>'
                              '<default remote="r"/><project name="a"/></manifest>')
        self.assertEqual(m.projects["a"].revision, "main")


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
    base = "https://fake"
    cache_dir = None

    def log(self, project, rng, page=10000, cap=0):
        old, new = rng.split("..")
        if new == "refs/tags/new":
            return [{"commit": "n1", "subject": "new feature", "change_id": "I1", "author": "", "time": ""},
                    {"commit": "n2", "subject": "fix crash (cherry-pick)", "change_id": "Iaaa", "author": "", "time": ""}], False
        return [{"commit": "o1", "subject": "fix crash", "change_id": "Iaaa", "author": "", "time": ""},
                {"commit": "o2", "subject": "lts only fix", "change_id": "Ibbb", "author": "", "time": ""}], False


class CommitTest(unittest.TestCase):
    def test_gap_matching_by_change_id(self):
        r = mg.commit_job(FakeGitiles(), "p", "refs/tags/old", "refs/tags/new", 0, 0)
        self.assertEqual(r["new_commits"], 2)
        self.assertEqual(r["old_only_commits"], 2)
        self.assertEqual([c["commit"] for c in r["gap_commits"]], ["o2"])
        self.assertEqual(r["actionable_gaps"], 1)

    def test_noise(self):
        self.assertTrue(mg.is_noise({"author": "android-build-coastguard-worker@google.com",
                                     "subject": "x"}))
        self.assertTrue(mg.is_noise({"author": "a@b", "subject": "Version bump to CP2A.1"}))
        self.assertFalse(mg.is_noise({"author": "a@b", "subject": "Fix crash in CarService"}))


class HostTest(unittest.TestCase):
    def test_aosp_relative_fetch(self):
        m = mg.parse_manifest(OLD, "old",
                              source_url="https://android.googlesource.com/platform/manifest")
        url = m.project_url(m.projects["build/make"])
        self.assertEqual(url, "https://android.googlesource.com/platform/build")
        g, name = mg.Hosts.from_file(None).for_url(url)
        self.assertEqual((g.base, name), ("https://android.googlesource.com", "platform/build"))

    def test_private_host_match_and_auth(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d, "hosts.json")
            cfg.write_text('{"allow_unknown_hosts": false, "hosts": [{"name": "corp", '
                           '"gitiles": "https://gerrit.corp/plugins/gitiles", '
                           '"match": ["ssh://gerrit.corp:29418", "https://gerrit.corp"], '
                           '"user": "bot", "password": "pw"}]}')
            hosts = mg.Hosts.from_file(cfg)
        g, name = hosts.for_url("ssh://gerrit.corp:29418/vendor/foo.git")
        self.assertEqual(name, "vendor/foo")
        self.assertEqual(g.url(name, "+log/a..b"),
                         "https://gerrit.corp/plugins/gitiles/a/vendor/foo/+log/a..b")
        self.assertEqual(hosts.for_url("https://github.com/x/y"), (None, ""))

    def test_gitiles_file_url_regex(self):
        m = mg.GITILES_FILE_RE.match(
            "https://android.googlesource.com/platform/manifest/+/refs/tags/android-17.0.0_r1/default.xml")
        self.assertEqual(m.groups(), ("https://android.googlesource.com", "platform/manifest",
                                      "refs/tags/android-17.0.0_r1/default.xml"))


if __name__ == "__main__":
    unittest.main()


class DiffstatTest(unittest.TestCase):
    def test_parse(self):
        import manifest_gap as mg
        patch = "\n".join([
            "diff --git a/x.c b/x.c", "index 1..2 100644", "--- a/x.c", "+++ b/x.c",
            "@@ -1,4 +1,5 @@", " keep", "-old1", "-old2", "+new1", "+new2", "+new3", " keep",
            "--- not a header, a removed line starting with --",
            "diff --git a/img.png b/img.png", "Binary files a/img.png and b/img.png differ",
            "diff --git a/new.txt b/new.txt", "new file mode 100644", "--- /dev/null", "+++ b/new.txt",
            "@@ -0,0 +1,2 @@", "+a", "+b", ""])
        st = mg.parse_diffstat(patch)
        self.assertEqual((st["files"], st["add"], st["del"], st["mod"], st["binary"]), (3, 5, 3, 2, 1))
        self.assertEqual(st["top"][0][0], "x.c")
