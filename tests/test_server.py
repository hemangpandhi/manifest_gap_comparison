import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("GAP_DATA", tempfile.mkdtemp())
os.environ["GAP_CONFIG"] = "/nonexistent.json"
import server  # noqa: E402


class NormalizeTest(unittest.TestCase):
    def test_defaults(self):
        n = server.normalize({"old": {"ref": "a"}, "new": {"type": "ref", "ref": "b"}})
        self.assertEqual(n["old"], {"type": "ref", "host": "aosp", "ref": "a",
                                    "project": "platform/manifest", "file": "default.xml"})
        self.assertTrue(n["commits"])
        self.assertIsNone(n["ignore"])

    def test_rejects(self):
        bad = [{"old": {"ref": ""}, "new": {"ref": "b"}},
               {"old": {"type": "url", "url": "file:///etc/passwd"}, "new": {"ref": "b"}},
               {"old": {"type": "xml", "xml": " "}, "new": {"ref": "b"}},
               {"old": {"ref": "a", "host": "nope"}, "new": {"ref": "b"}},
               {"old": {"ref": "a"}}]
        for b in bad:
            with self.assertRaises(server.BadRequest, msg=b):
                server.normalize(b)

    def test_job_id_stable(self):
        r = {"old": {"ref": "a"}, "new": {"ref": "b"}}
        self.assertEqual(server.job_id(server.normalize(r)), server.job_id(server.normalize(r)))
        self.assertRegex(server.job_id(server.normalize(r)), server.JOB_ID_RE)


if __name__ == "__main__":
    unittest.main()


class JobLogTest(unittest.TestCase):
    def test_log_validation(self):
        import tempfile, json as _j
        from pathlib import Path
        import server as srv
        with tempfile.TemporaryDirectory() as d:
            old = srv.DATA
            srv.DATA = Path(d)
            try:
                jid = "0123456789abcdef-20261215"
                jd = srv.job_dir(jid); jd.mkdir(parents=True)
                (jd / "commits.json").write_text(_j.dumps({"projects": {
                    "a": {"name": "platform/a", "host": "https://android.googlesource.com",
                          "old_rev": "refs/tags/x", "new_rev": "refs/tags/y"},
                    "b": {"error": "HTTP 404"}}}))
                self.assertEqual(srv.job_log(jid, {"path": ["zz"]})[0], 404)
                self.assertEqual(srv.job_log(jid, {"path": ["a"], "s": ["../x"]})[0], 400)
                self.assertEqual(srv.job_log(jid, {"path": ["a"], "dir": ["sideways"]})[0], 400)
                self.assertEqual(srv.job_log(jid, {"path": ["b"]})[0], 409)
            finally:
                srv.DATA = old
