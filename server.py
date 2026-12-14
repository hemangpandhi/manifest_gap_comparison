#!/usr/bin/env python3
"""Web service for manifest_gap.py (gap.aospstack.com / compare.aospstack.com).

    python3 server.py            # http://0.0.0.0:8000

Environment:
    GAP_PORT            listen port (8000)
    GAP_DATA            data dir for jobs and cache (./data)
    GAP_CONFIG          host config JSON (./hosts.json, optional)
    GAP_WORKERS         comparisons run at the same time (2)
    GAP_THREADS         Gitiles request threads per comparison (8)
    GAP_ALLOW_URLS      allow manifests fetched from arbitrary URLs (1)
    GAP_MAX_UPLOAD_MB   max request body (8)

Stdlib only. Python 3.8+.
"""
from __future__ import annotations

import concurrent.futures as cf
import gzip
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import manifest_gap as mg  # noqa: E402

PORT = int(os.environ.get("GAP_PORT", "8000"))
DATA = Path(os.environ.get("GAP_DATA", "data")).resolve()
CONFIG = Path(os.environ.get("GAP_CONFIG", "hosts.json"))
WORKERS = int(os.environ.get("GAP_WORKERS", "2"))
THREADS = int(os.environ.get("GAP_THREADS", "8"))
ALLOW_URLS = os.environ.get("GAP_ALLOW_URLS", "1") == "1"
MAX_BODY = int(float(os.environ.get("GAP_MAX_UPLOAD_MB", "8")) * 1024 * 1024)
mg.BLOCK_PRIVATE = os.environ.get("GAP_BLOCK_PRIVATE", "1") == "1"
RATE_PER_HOUR = int(os.environ.get("GAP_RATE_PER_HOUR", "10"))   # new comparisons per client IP
MAX_QUEUED = int(os.environ.get("GAP_MAX_QUEUED", "20"))
_submits: Dict[str, list] = {}
JOBS_DIR = DATA / "jobs"
CACHE_DIR = DATA / "cache"
JOB_ID_RE = re.compile(r"^[0-9a-f]{16}-\d{8}$")
DOWNLOADS = ("report.md", "projects.csv", "gaps.csv", "diff.json", "commits.json",
             "old.xml", "new.xml")

HOSTS = mg.Hosts.from_file(CONFIG, CACHE_DIR)
EXECUTOR = cf.ThreadPoolExecutor(max_workers=WORKERS)
_job_locks: Dict[str, threading.Lock] = {}
_refs_cache: Dict[str, tuple] = {}
_glock = threading.Lock()


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
class BadRequest(Exception):
    pass


def normalize_side(d: dict, which: str) -> dict:
    if not isinstance(d, dict):
        raise BadRequest(f"{which}: missing")
    t = d.get("type", "ref")
    if t == "ref":
        ref = str(d.get("ref", "")).strip()
        if not ref:
            raise BadRequest(f"{which}: tag or branch is required")
        host = str(d.get("host") or "aosp")
        if host not in HOSTS.names():
            raise BadRequest(f"{which}: unknown host {host!r}")
        return {"type": "ref", "host": host, "ref": ref,
                "project": str(d.get("project") or mg.AOSP_MANIFEST_PROJECT).strip("/"),
                "file": str(d.get("file") or "default.xml")}
    if t == "url":
        url = str(d.get("url", "")).strip()
        if not re.match(r"^https?://", url):
            raise BadRequest(f"{which}: URL must start with http:// or https://")
        if not ALLOW_URLS and not mg.GITILES_FILE_RE.match(url):
            raise BadRequest(f"{which}: arbitrary manifest URLs are disabled on this server")
        return {"type": "url", "url": url, "remote_base": str(d.get("remote_base", "")).strip()}
    if t == "xml":
        xml = d.get("xml") or ""
        if not xml.strip():
            raise BadRequest(f"{which}: manifest XML is empty")
        name = mg.safe_name(str(d.get("name") or f"{which}-uploaded"))
        return {"type": "xml", "xml": xml, "name": name,
                "remote_base": str(d.get("remote_base", "")).strip()}
    raise BadRequest(f"{which}: unknown type {t!r}")


def normalize(req: dict) -> dict:
    globs = lambda v: [g.strip() for g in (v or []) if isinstance(g, str) and g.strip()][:50]  # noqa: E731
    cap = int(req.get("cap") or 20000)
    return {
        "old": normalize_side(req.get("old"), "old"),
        "new": normalize_side(req.get("new"), "new"),
        "commits": bool(req.get("commits", True)),
        "only": globs(req.get("only")),
        "ignore": globs(req.get("ignore")) if req.get("ignore") is not None else None,
        "cap": max(100, min(cap, 200000)),
    }


def job_id(norm: dict) -> str:
    h = hashlib.sha256(json.dumps(norm, sort_keys=True).encode()).hexdigest()[:16]
    return f"{h}-{time.strftime('%Y%m%d')}"


def job_dir(jid: str) -> Path:
    return JOBS_DIR / jid


def read_job(jid: str) -> Optional[dict]:
    p = job_dir(jid) / "job.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def write_job(jid: str, **updates) -> dict:
    with _glock:
        lock = _job_locks.setdefault(jid, threading.Lock())
    with lock:
        job = read_job(jid) or {}
        job.update(updates)
        mg._atomic_write(job_dir(jid) / "job.json", json.dumps(job, indent=1))
        return job


def side_label(s: dict) -> str:
    if s["type"] == "ref":
        extra = "" if (s["host"], s["project"], s["file"]) == ("aosp", mg.AOSP_MANIFEST_PROJECT, "default.xml") \
            else f" ({s['host']}:{s['project']}/{s['file']})"
        return s["ref"] + extra
    if s["type"] == "url":
        return s["url"]
    return f"{s['name']} (uploaded)"


class TooMany(Exception):
    pass


def _admit(client: str) -> None:
    """Per-client hourly limit and a global queue cap for *new* comparisons."""
    now = time.time()
    with _glock:
        hits = [t for t in _submits.get(client, []) if now - t < 3600]
        if RATE_PER_HOUR and len(hits) >= RATE_PER_HOUR:
            raise TooMany(f"limit of {RATE_PER_HOUR} new comparisons per hour reached; try again later "
                          "(existing results stay available)")
        queued = sum(1 for j in recent_jobs(500) if j.get("status") in ("queued", "running"))
        if queued >= MAX_QUEUED:
            raise TooMany("the server is busy; try again in a few minutes")
        hits.append(now)
        _submits[client] = hits


def submit(req: dict, refresh: bool = False, client: str = "") -> str:
    norm = normalize(req)
    jid = job_id(norm)
    job = read_job(jid)
    if job and (not refresh or job.get("status") in ("queued", "running")) and \
            job.get("status") in ("queued", "running", "done"):
        return jid
    _admit(client)
    d = job_dir(jid)
    d.mkdir(parents=True, exist_ok=True)
    stored = json.loads(json.dumps(norm))
    for side in ("old", "new"):
        if stored[side]["type"] == "xml":
            (d / f"{side}.upload.xml").write_text(stored[side].pop("xml"))
    write_job(jid, id=jid, request=stored, status="queued", created=time.time(),
              old_label=side_label(norm["old"]), new_label=side_label(norm["new"]),
              progress={"phase": "queued", "done": 0, "total": 0}, error=None)
    EXECUTOR.submit(run_job, jid)
    return jid


def _load_side(jid: str, side: str, s: dict):
    if s["type"] == "ref":
        return mg.load_manifest(s["ref"], HOSTS, host=s["host"], manifest_project=s["project"],
                                manifest_file=s["file"])
    if s["type"] == "url":
        return mg.load_manifest(s["url"], HOSTS, remote_base=s.get("remote_base", ""))
    xml = (job_dir(jid) / f"{side}.upload.xml").read_text()
    return mg.load_manifest("", HOSTS, xml_text=xml, label=s["name"],
                            remote_base=s.get("remote_base", ""))


def run_job(jid: str) -> None:
    job = read_job(jid)
    if not job:
        return
    req = job["request"]
    d = job_dir(jid)
    t0 = time.time()
    try:
        write_job(jid, status="running", started=t0,
                  progress={"phase": "Fetching manifests", "done": 0, "total": 0})
        ta, a = _load_side(jid, "old", req["old"])
        tb, b = _load_side(jid, "new", req["new"])
        (d / "old.xml").write_text(ta)
        (d / "new.xml").write_text(tb)
        a.label, b.label = mg.safe_name(a.label), mg.safe_name(b.label)
        diff = mg.diff_manifests(a, b)
        commits = None
        if req["commits"]:
            last = [0.0]

            def progress(i: int, total: int) -> None:
                now = time.time()
                if i == total or now - last[0] > 1.0:
                    last[0] = now
                    write_job(jid, progress={"phase": "Comparing commits", "done": i, "total": total})
            commits = mg.commit_delta(HOSTS, a, b, diff, THREADS, req["cap"], max(req["cap"], 60000),
                                      req["ignore"], req["only"] or None, progress)
        if commits:
            def ds_progress(i: int, total: int, path: str) -> None:
                if i == total or i % 10 == 0:
                    write_job(jid, progress={"phase": "Counting changed lines", "done": i, "total": total})
            try:
                mg.add_diffstats(HOSTS, commits, THREADS, ds_progress)
            except Exception as e:  # noqa: BLE001  line counts are optional
                commits["diffstat_error"] = str(e)[:200]
        write_job(jid, progress={"phase": "Writing report", "done": 0, "total": 0})
        mg.write_reports(d, diff, commits)
        write_job(jid, status="done", finished=time.time(), elapsed=round(time.time() - t0, 1), headline=None,
                  summary=mg.summarize(diff, commits),
                  progress={"phase": "done", "done": 1, "total": 1})
    except mg.GapError as e:
        write_job(jid, status="failed", error=str(e), finished=time.time())
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        write_job(jid, status="failed", error=f"{type(e).__name__}: {e}", finished=time.time())


_commits_cache: Dict[str, tuple] = {}


def _job_commits(jid: str) -> Optional[dict]:
    f = job_dir(jid) / "commits.json"
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return None
    hit = _commits_cache.get(jid)
    if hit and hit[0] == mtime:
        return hit[1]
    data = json.loads(f.read_text())
    with _glock:
        if len(_commits_cache) > 8:
            _commits_cache.pop(next(iter(_commits_cache)))
        _commits_cache[jid] = (mtime, data)
    return data


def job_log(jid: str, q: dict) -> tuple:
    """Commits of one project of a finished job, a page at a time (from Gitiles).
    dir=new: old..new (what the target adds); dir=old: new..old (all old-only)."""
    commits = _job_commits(jid)
    path = (q.get("path") or [""])[0]
    direction = (q.get("dir") or ["new"])[0]
    start = (q.get("s") or [""])[0]
    try:
        n = max(50, min(int((q.get("n") or ["500"])[0]), 1000))
    except ValueError:
        n = 500
    if not commits or path not in commits.get("projects", {}):
        return 404, {"error": "unknown job or project"}
    if direction not in ("new", "old") or not re.match(r"^[0-9a-f]{0,40}$", start):
        return 400, {"error": "bad parameters"}
    c = commits["projects"][path]
    if "error" in c or not c.get("host"):
        return 409, {"error": c.get("error") or "no commit data for this project"}
    g, name = HOSTS.for_url(c["host"].rstrip("/") + "/" + c["name"])
    if g is None:
        return 409, {"error": "project host is not reachable from this server"}
    rng = f"{c['old_rev']}..{c['new_rev']}" if direction == "new" else f"{c['new_rev']}..{c['old_rev']}"
    try:
        return 200, mg.log_page(g, name, rng, start, n)
    except Exception as e:  # noqa: BLE001
        return 502, {"error": f"Gitiles: {type(e).__name__}: {e}"}


def recover_jobs() -> None:
    """Re-queue jobs interrupted by a restart (results are cached, so it's cheap)."""
    if not JOBS_DIR.exists():
        return
    for d in JOBS_DIR.iterdir():
        job = read_job(d.name)
        if job and job.get("status") in ("queued", "running"):
            write_job(d.name, status="queued")
            EXECUTOR.submit(run_job, d.name)


def recent_jobs(limit: int = 25) -> list:
    if not JOBS_DIR.exists():
        return []
    jobs = [j for j in (read_job(d.name) for d in JOBS_DIR.iterdir()) if j]
    return sorted(jobs, key=lambda j: -j.get("created", 0))[:limit]


def list_refs(host: str, project: str) -> list:
    key = f"{host}|{project}"
    hit = _refs_cache.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    g = HOSTS.by_name(host)
    refs = []
    for prefix in ("refs/tags/", "refs/heads/"):
        try:
            refs += [r[len(prefix):] for r in g.refs(project, prefix)]
        except Exception:  # noqa: BLE001
            pass
    # Release tags first (newest first), then everything else.
    refs = sorted(set(refs), key=lambda r: (not r.startswith("android-"), [-x if isinstance(x, int) else x for x in _ref_sort_key(r)]))
    _refs_cache[key] = (time.time(), refs)
    return refs


def _ref_sort_key(r: str):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", r) if x]


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #
E = html.escape

CSS = """
:root{color-scheme:light dark;--bg:#f6f6f3;--panel:#fff;--panel-2:#fbfbf9;--fg:#1c1c1a;--fg-2:#4a4a45;--muted:#77776f;
--line:#e4e3dd;--line-2:#efeee9;--hover:#f2f1ec;--sel-line:#b9d3c3;--accent:#2c6e4f;--accent-soft:#e3efe8;--accent-fg:#fff;
--gap:#b45309;--gap-soft:#fdf0e1;--add:#2f7d4a;--rm:#b3412f;--rm-soft:#f8e6e2;--code:#f0efea;
--shadow:0 1px 2px rgba(20,20,10,.05),0 2px 8px rgba(20,20,10,.04);--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#121211;--panel:#1b1b19;--panel-2:#191917;--fg:#ecebe5;--fg-2:#c9c8c1;
--muted:#9a9990;--line:#2e2d29;--line-2:#262522;--hover:#23231f;--sel-line:#3c6b52;--accent:#74c69b;--accent-soft:#1e3127;
--accent-fg:#0e1a13;--gap:#f0a65a;--gap-soft:#33251a;--add:#7fcf9b;--rm:#ee9583;--rm-soft:#35201c;--code:#262522;--shadow:none}}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--fg)}
body{font:14.5px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
code,.mono{font-family:var(--mono);font-size:.9em}code{background:var(--code);padding:1px 5px;border-radius:4px}
.muted{color:var(--muted)}
.wrap{max-width:1120px;margin:0 auto;padding:0 20px}@media (max-width:640px){.wrap{padding:0 14px}}
.top{background:var(--panel);border-bottom:1px solid var(--line)}
.top .wrap{display:flex;align-items:center;gap:20px;height:54px}
.brand{display:flex;align-items:center;gap:9px;font-weight:650;color:var(--fg);font-size:16px;white-space:nowrap}
.brand:hover{text-decoration:none}.logo{width:22px;height:22px;border-radius:6px;background:var(--accent);display:grid;place-items:center}
.logo svg{width:14px;height:14px}
.top nav{display:flex;gap:16px;margin-left:auto}.top nav a{color:var(--muted);font-size:13.5px;white-space:nowrap}
@media (max-width:640px){.top nav a:not(:first-child){display:none}}
main{padding:30px 0 70px}
h1{font-size:26px;margin:0 0 6px;letter-spacing:-.01em}h2{font-size:16px;margin:34px 0 12px}
.sub{color:var(--fg-2);margin:0 0 22px;max-width:760px;font-size:15.5px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow)}
.pad{padding:18px}
.pair{display:grid;grid-template-columns:minmax(0,1fr) 44px minmax(0,1fr);gap:0;align-items:stretch}
.pair .mid{display:grid;place-items:center;color:var(--muted);font-size:22px}
@media (max-width:820px){.pair{grid-template-columns:1fr}.pair .mid{transform:rotate(90deg);padding:6px}}
.side-h{display:flex;align-items:baseline;gap:8px;margin-bottom:10px}
.side-h small{font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);font-weight:650}
.side-h b{font-size:15px}
label{display:block;font-size:12.5px;color:var(--muted);margin:12px 0 5px;font-weight:550}
input[type=text],input[type=url],input[type=number],select,textarea{width:100%;padding:9px 11px;border:1px solid var(--line);
border-radius:8px;background:var(--panel-2);color:var(--fg);font:inherit}
input:focus,select:focus,textarea:focus{outline:2px solid var(--sel-line);outline-offset:-1px}
input.big{font-family:var(--mono);font-size:15px;padding:11px 12px}
textarea{min-height:120px;font-family:var(--mono);font-size:12px}
.seg{display:inline-flex;background:var(--line-2);border-radius:9px;padding:3px;gap:2px}
.seg button{border:0;background:transparent;color:var(--fg-2);padding:5px 11px;border-radius:7px;cursor:pointer;font:inherit;font-size:13px}
.seg button.on{background:var(--panel);color:var(--fg);box-shadow:0 1px 2px rgba(0,0,0,.08);font-weight:600}
details summary{cursor:pointer;color:var(--muted);font-size:13px;margin-top:12px}
.btn{display:inline-flex;align-items:center;gap:8px;padding:10px 20px;border-radius:9px;border:1px solid var(--accent);
background:var(--accent);color:var(--accent-fg);font:inherit;font-weight:650;cursor:pointer;text-decoration:none}
.btn:hover{text-decoration:none;filter:brightness(1.05)}
.chipbtn{border:1px solid var(--line);background:var(--panel);border-radius:99px;padding:5px 12px;font:inherit;font-size:13px;
cursor:pointer;color:var(--fg-2)}
.chipbtn:hover{border-color:var(--sel-line);color:var(--fg)}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.opts{display:grid;grid-template-columns:1fr 1fr;gap:14px}@media (max-width:820px){.opts{grid-template-columns:1fr}}
.switch{display:flex;gap:10px;align-items:flex-start;cursor:pointer}
.switch input{margin-top:4px;accent-color:var(--accent);width:16px;height:16px}
.switch b{display:block;color:var(--fg);font-weight:600}.switch span{color:var(--muted);font-size:13px;font-weight:400}
.runbar{display:flex;gap:14px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-top:14px}
.jobs{display:grid;gap:8px}
.job{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 14px;padding:12px 16px;align-items:center}
.job:hover{border-color:var(--sel-line);text-decoration:none}
.job .t{font-family:var(--mono);font-size:13.5px;color:var(--fg);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.job .m{font-size:12.5px;color:var(--muted)}
.job .nums{display:flex;gap:14px;font-size:13px;font-variant-numeric:tabular-nums;justify-content:flex-end;grid-row:span 2}
.job .nums b{display:block;font-size:16px}.job .nums span{color:var(--muted);font-size:11.5px}
.gap{color:var(--gap)}.add{color:var(--add)}.rm{color:var(--rm)}
.status{font-size:11.5px;font-weight:650;padding:1px 8px;border-radius:99px;background:var(--line-2);color:var(--fg-2);margin-left:6px}
.status.failed{background:var(--rm-soft);color:var(--rm)}.status.running,.status.queued{background:var(--gap-soft);color:var(--gap)}
.progress{height:8px;border-radius:4px;background:var(--line-2);overflow:hidden;margin:14px 0 8px}
.progress i{display:block;height:100%;background:var(--accent);transition:width .5s}
.progress.ind i{width:30%;animation:slide 1.4s ease-in-out infinite}
@keyframes slide{0%{margin-left:-30%}100%{margin-left:100%}}
.steps{display:flex;gap:18px;flex-wrap:wrap;font-size:13px;color:var(--muted);margin-top:6px}
.steps .on{color:var(--fg);font-weight:600}.steps .ok{color:var(--add)}
.err{border-color:var(--rm);background:var(--rm-soft);color:var(--rm)}
pre{white-space:pre-wrap}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line-2)}
th{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
"""

LOGO = ('<span class="logo"><svg viewBox="0 0 16 16" fill="none" stroke="#fff" stroke-width="2">'
        '<path d="M2 5h8M6 1l4 4-4 4M14 11H6M10 7l-4 4 4 4"/></svg></span>')


def page(title: str, body: str, extra_head: str = "") -> bytes:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{E(title)}</title><style>{CSS}</style>{extra_head}</head><body>
<header class="top"><div class="wrap"><a class="brand" href="/">{LOGO}Manifest gap</a>
<nav><a href="/">New comparison</a><a href="/jobs">Recent</a><a href="/api">API</a>
<a href="https://github.com/hemangpandhi/manifest_gap_comparison">Source</a></nav></div></header>
<main><div class="wrap">{body}</div></main></body></html>""".encode()


def side_form(which: str, title: str, kicker: str) -> str:
    host_opts = "".join(f'<option value="{E(h)}">{E(h)}</option>' for h in HOSTS.names())
    url_label = "Gitiles file URL" + (" or any raw XML URL" if ALLOW_URLS else "")
    return f"""
<div class="card pad side" data-side="{which}">
 <div class="side-h"><small>{kicker}</small><b>{title}</b></div>
 <div class="seg"><button type="button" class="on" data-t="ref">Tag / branch</button><button type="button" data-t="url">URL</button>
 <button type="button" data-t="xml">Upload XML</button></div>
 <div class="pane" data-t="ref">
  <label>Release tag or branch</label>
  <input class="big" type="text" name="ref" list="refs-{which}" placeholder="{'android-17.0.0_r1' if which == 'old' else 'android-17.0.0_r2'}" autocomplete="off" spellcheck="false">
  <datalist id="refs-{which}"></datalist>
  <details><summary>Manifest repository: <span class="mono" data-repo>aosp · platform/manifest · default.xml</span></summary>
   <label>Host</label><select name="host">{host_opts}</select>
   <label>Manifest project</label><input type="text" name="project" value="platform/manifest">
   <label>Manifest file</label><input type="text" name="file" value="default.xml">
  </details>
 </div>
 <div class="pane" data-t="url" hidden>
  <label>{url_label}</label>
  <input type="url" name="url" placeholder="https://android.googlesource.com/platform/manifest/+/refs/tags/android-17.0.0_r2/default.xml">
  <label>Base for relative &lt;remote fetch&gt; (optional)</label>
  <input type="text" name="remote_base" placeholder="https://android.googlesource.com/platform/manifest">
 </div>
 <div class="pane" data-t="xml" hidden>
  <label>Name</label><input type="text" name="name" placeholder="vendor-bsp">
  <label>Flattened manifest (<code>repo manifest -r</code>): choose a file or paste</label>
  <input type="file" accept=".xml,text/xml">
  <textarea name="xml" placeholder="&lt;manifest&gt;…" style="margin-top:8px"></textarea>
  <label>Base for relative &lt;remote fetch&gt; (optional)</label>
  <input type="text" name="remote_base_xml" placeholder="https://android.googlesource.com/platform/manifest">
 </div>
</div>"""


FORM_JS = """
const refsLoaded={};
function sideEl(w){return document.querySelector('.side[data-side="'+w+'"]')}
document.querySelectorAll('.side').forEach(s=>{
 s.dataset.type='ref';
 s.querySelectorAll('.seg button').forEach(b=>b.onclick=()=>{
  s.querySelectorAll('.seg button').forEach(x=>x.classList.toggle('on',x===b));
  s.querySelectorAll('.pane').forEach(p=>p.hidden=p.dataset.t!==b.dataset.t);s.dataset.type=b.dataset.t});
 const f=s.querySelector('input[type=file]');f.onchange=()=>{const r=new FileReader();
  r.onload=()=>{s.querySelector('[name=xml]').value=r.result;
   if(!s.querySelector('[name=name]').value)s.querySelector('[name=name]').value=f.files[0].name.replace(/\\.xml$/,'')};
  r.readAsText(f.files[0])};
 const load=()=>{const h=s.querySelector('[name=host]').value,p=s.querySelector('[name=project]').value,k=h+'|'+p;
  if(refsLoaded[k]){fill(s,refsLoaded[k]);return}
  fetch('/api/refs?host='+encodeURIComponent(h)+'&project='+encodeURIComponent(p)).then(r=>r.json())
  .then(j=>{refsLoaded[k]=j.refs||[];fill(s,refsLoaded[k])}).catch(()=>{})};
 s.querySelector('[name=ref]').addEventListener('focus',load,{once:false});
 const repo=()=>{s.querySelector('[data-repo]').textContent=[s.querySelector('[name=host]').value,s.querySelector('[name=project]').value,s.querySelector('[name=file]').value].join(' · ')};
 ['host','project','file'].forEach(n=>s.querySelector('[name='+n+']').addEventListener('change',()=>{repo();load()}));
});
function fill(s,refs){const dl=s.querySelector('datalist');if(dl.dataset.n==refs.length)return;
 dl.innerHTML=refs.slice(0,3000).map(r=>'<option value="'+r.replace(/"/g,'&quot;')+'">').join('');dl.dataset.n=refs.length}
function sideVal(w){const s=sideEl(w),q=n=>s.querySelector('[name='+n+']').value.trim(),t=s.dataset.type;
 if(t==='ref')return{type:'ref',ref:q('ref'),host:q('host'),project:q('project'),file:q('file')};
 if(t==='url')return{type:'url',url:q('url'),remote_base:q('remote_base')};
 return{type:'xml',xml:s.querySelector('[name=xml]').value,name:q('name'),remote_base:q('remote_base_xml')}}
function preset(a,b){[['old',a],['new',b]].forEach(([w,v])=>{const s=sideEl(w);
 s.querySelector('.seg button[data-t=ref]').click();s.querySelector('[name=ref]').value=v;
 s.querySelector('[name=host]').value='aosp';s.querySelector('[name=project]').value='platform/manifest';
 s.querySelector('[name=file]').value='default.xml'})}
document.getElementById('go').onclick=async()=>{
 const msg=document.getElementById('msg');msg.textContent='Submitting…';msg.className='muted';
 const lines=id=>document.getElementById(id).value.split(/[\\n,]+/).map(x=>x.trim()).filter(Boolean);
 const ign=lines('ignore');
 const body={old:sideVal('old'),new:sideVal('new'),commits:document.getElementById('commits').checked,
  only:lines('only'),ignore:document.getElementById('ignore').value.trim()?ign:null,
  cap:+document.getElementById('cap').value||20000,refresh:document.getElementById('refresh').checked};
 try{const r=await fetch('/api/compare',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.statusText);location.href=j.url}
 catch(e){msg.textContent=e.message;msg.className='rm';document.getElementById('go').disabled=false}};
document.querySelectorAll('[data-preset]').forEach(b=>b.onclick=()=>{const [a,c]=b.dataset.preset.split('|');preset(a,c)});
"""


PRESETS = [("17 r1 → 17 r2", "android-17.0.0_r1", "android-17.0.0_r2"),
           ("AAOS 14 LTS 7 → 17 r1", "android-automotiveos-14.0.0_lts7", "android-17.0.0_r1"),
           ("AAOS 15 LTS 5 → 17 r2", "android-automotiveos-15.0.0_lts5", "android-17.0.0_r2"),
           ("AAOS 14 LTS 7 → 15 LTS 5", "android-automotiveos-14.0.0_lts7", "android-automotiveos-15.0.0_lts5")]


def index_page() -> bytes:
    presets = "".join(f'<button class="chipbtn" type="button" title="{E(a)} → {E(b)}" data-preset="{E(a)}|{E(b)}">{E(n)}</button>'
                      for n, a, b in PRESETS)
    body = f"""
<h1>What changed between two Android releases?</h1>
<p class="sub">Compare any two <code>repo</code> manifests: projects added and removed, commits gained, and the
<b>changes in the old release that never made it into the new one</b>.</p>
<div class="row" style="margin-bottom:16px"><span class="muted" style="font-size:13px">Try:</span>{presets}</div>
<div class="pair">{side_form('old', 'Old release', 'Baseline')}<div class="mid">→</div>{side_form('new', 'New release', 'Target')}</div>
<div class="card pad" style="margin-top:14px">
 <label class="switch" style="margin:0"><input type="checkbox" id="commits" checked>
  <div><b>Find missing changes</b><span>Compare commit history project by project. Takes minutes on a first run; repeat runs use the cache.</span></div></label>
 <details><summary>Advanced options</summary>
  <div class="opts">
   <div><label>Only these paths (globs, one per line)</label><textarea id="only" style="min-height:70px" placeholder="packages/services/Car*&#10;hardware/interfaces"></textarea></div>
   <div><label>Skip these paths (default: prebuilts, toolchain)</label><textarea id="ignore" style="min-height:70px"></textarea></div>
  </div>
  <div class="opts">
   <div><label>Max commits counted per project and direction</label><input type="number" id="cap" value="20000" min="100" max="200000"></div>
   <div><label>&nbsp;</label><label class="switch" style="margin:0"><input type="checkbox" id="refresh"><div><b style="font-weight:500">Re-run even if today's result exists</b></div></label></div>
  </div>
 </details>
 <div class="runbar"><span id="msg" class="muted"></span><button class="btn" id="go" type="button">Compare releases →</button></div>
</div>
<h2>Recent comparisons</h2>{jobs_list(recent_jobs(8))}
<p style="margin-top:10px"><a href="/jobs">All comparisons →</a></p>
<script>{FORM_JS}</script>"""
    return page("Manifest gap comparison", body)


def headline(job: dict) -> dict:
    """Key numbers for job lists, computed once and stored on the job."""
    if job.get("headline") or job.get("status") != "done":
        return job.get("headline") or {}
    d = job_dir(job["id"])
    try:
        diff = json.loads((d / "diff.json").read_text())
        commits = json.loads((d / "commits.json").read_text()) if (d / "commits.json").exists() else None
    except (OSError, ValueError):
        return {}
    mg.classify_noise(commits)
    ok = [c for c in (commits or {}).get("projects", {}).values() if "error" not in c]
    h = {"added": diff["summary"]["added"], "removed": diff["summary"]["removed"],
         "missing": sum(mg._actionable(c) for c in ok) if commits else None,
         "projects": sum(1 for c in ok if mg._actionable(c)) if commits else None}
    write_job(job["id"], headline=h)
    return h


def jobs_list(jobs: list) -> str:
    if not jobs:
        return '<p class="muted">None yet. Pick a preset above to start.</p>'
    out = []
    for j in jobs:
        st = j.get("status", "")
        h = headline(j)
        nums = ""
        if st == "done":
            if h.get("missing") is not None:
                nums += f"<div><b class='gap'>{h['missing']:,}</b><span>missing</span></div>"
            nums += (f"<div><b><span class='add'>+{h.get('added', 0)}</span> <span class='rm'>−{h.get('removed', 0)}</span></b>"
                     f"<span>projects</span></div>")
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(j.get("created", 0)))
        badge = "" if st == "done" else f"<span class='status {E(st)}'>{E(st)}</span>"
        out.append(f"<a class='card job' href='/r/{E(j['id'])}'><div class='t'>{E(j.get('old_label', ''))} → "
                   f"{E(j.get('new_label', ''))}{badge}</div><div class='nums'>{nums}</div>"
                   f"<div class='m'>{when}{' · project diff only' if not j.get('request', {}).get('commits', True) else ''}"
                   f"{(' · ' + E(j.get('error') or '')[:120]) if st == 'failed' else ''}</div></a>")
    return "<div class='jobs'>" + "".join(out) + "</div>"


def job_page(jid: str) -> bytes:
    job = read_job(jid)
    if not job:
        return page("Not found", "<h1>Comparison not found</h1><p><a href='/'>Start a new one</a></p>")
    title = f"{job.get('old_label')} → {job.get('new_label')}"
    head = f"<h1>{E(title)}</h1>"
    st = job.get("status")
    if st in ("queued", "running"):
        body = f"""<div class="card pad" style="max-width:760px;margin:30px auto 0">
<div class="side-h"><small>Comparing</small></div>
<h1 style="font-family:var(--mono);font-size:20px;word-break:break-all">{E(job.get('old_label'))} <span class="muted">→</span> {E(job.get('new_label'))}</h1>
<div class="progress ind" id="bar"><i id="fill"></i></div>
<div class="row" style="justify-content:space-between"><b id="phase">Starting…</b><span id="cnt" class="muted"></span></div>
<div class="steps" id="steps"><span data-s="Fetching manifests">1 · Fetch manifests</span><span data-s="Comparing commits">2 · Compare commits</span><span data-s="Counting changed lines">3 · Count lines</span><span data-s="Writing report">4 · Build report</span></div>
<p class="muted" style="font-size:13px;margin:16px 0 0">This page updates by itself. You can close it and come back to this link later; the comparison keeps running on the server.</p>
</div>
<script>
const order=['Fetching manifests','Comparing commits','Counting changed lines','Writing report'];let first=null;
async function tick(){{
 const j=await (await fetch('/api/jobs/{jid}')).json();
 if(j.status==='done'||j.status==='failed'){{location.reload();return}}
 const p=j.progress||{{}},ph=p.phase||j.status;
 document.getElementById('phase').textContent=j.status==='queued'?'Waiting for a free worker…':ph;
 const idx=order.indexOf(ph);
 document.querySelectorAll('#steps span').forEach((e,i)=>{{e.className=i<idx?'ok':i===idx?'on':''}});
 const bar=document.getElementById('bar'),fill=document.getElementById('fill');
 if(p.total){{bar.classList.remove('ind');fill.style.width=Math.max(2,Math.round(100*p.done/p.total))+'%';
  const now=Date.now()/1000;if(!first||p.done<first.d)first={{t:now,d:p.done}};
  let eta='';const rate=(p.done-first.d)/(now-first.t);
  if(rate>0&&p.done<p.total){{const s=(p.total-p.done)/rate;eta=s>90?` · about ${{Math.round(s/60)}} min left`:` · under 2 min left`}}
  document.getElementById('cnt').textContent=`${{p.done.toLocaleString()}} of ${{p.total.toLocaleString()}} projects${{eta}}`;
 }}else{{bar.classList.add('ind');document.getElementById('cnt').textContent=''}}
}}
tick();setInterval(tick,2000);
</script>"""
        return page(f"Comparing {job.get('old_label')} → {job.get('new_label')}", body)
    if st == "failed":
        return page("Comparison failed", f"""<div class="card pad err" style="max-width:760px;margin:30px auto 0">
<b>Comparison failed</b><p style="margin:6px 0 0">{E(job.get('error') or 'Unknown error')}</p></div>
<p style="text-align:center"><a href="/">← Try another comparison</a></p>""")

    d = job_dir(jid)
    diff = json.loads((d / "diff.json").read_text())
    commits = json.loads((d / "commits.json").read_text()) if (d / "commits.json").exists() else None
    view = mg.build_view(diff, commits, samples=False, meta={
        "old": job.get("old_label") or diff["old"]["label"],
        "new": job.get("new_label") or diff["new"]["label"],
        "elapsed": job.get("elapsed", 0),
        "generated": time.strftime("%Y-%m-%d %H:%M", time.localtime(job.get("finished", 0)))})
    files = [f for f in DOWNLOADS if (d / f).exists()]
    return mg.render_html(view, files, base=f"/r/{jid}/", server=True,
                          api=f"/api/jobs/{jid}/log").encode()


API_DOC = """
<h1>API</h1>
<p class="sub">JSON over HTTP. No authentication.</p>
<h2>Start a comparison</h2>
<pre class="card pad mono" style="overflow:auto">curl -s -X POST http://HOST/api/compare -H 'Content-Type: application/json' -d '{
  "old": {"type": "ref", "ref": "android-automotiveos-14.0.0_lts7"},
  "new": {"type": "ref", "ref": "android-17.0.0_r1"},
  "commits": true,
  "only": ["packages/services/Car*"]
}'
# -> {"id": "...", "url": "/r/...", "status": "queued"}</pre>
<p>Side types: <code>{"type":"ref","ref":"…","host":"aosp","project":"platform/manifest","file":"default.xml"}</code>,
<code>{"type":"url","url":"…","remote_base":""}</code>, <code>{"type":"xml","xml":"&lt;manifest…","name":"vendor"}</code>.
Other fields: <code>ignore</code> (globs), <code>cap</code>, <code>refresh</code>.</p>
<h2>Poll and download</h2>
<pre class="card pad mono">GET /api/jobs/&lt;id&gt;            status, progress, summary
GET /r/&lt;id&gt;/report.md | projects.csv | gaps.csv | diff.json | commits.json | old.xml | new.xml
GET /api/refs?host=aosp&amp;project=platform/manifest   tags and branches
GET /api/hosts                  configured hosts</pre>
"""


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "manifest-gap/2.0"

    def log_message(self, fmt, *args):  # quieter, one line
        sys.stderr.write("%s %s\n" % (self.headers.get("CF-Connecting-IP") if getattr(self, "headers", None) else self.address_string(), fmt % args))

    def send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8",
             headers: Optional[dict] = None) -> None:
        if len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 6)
            headers = dict(headers or {}, **{"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, code: int, obj) -> None:
        self.send(code, json.dumps(obj).encode(), "application/json")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, q = u.path, urllib.parse.parse_qs(u.query)
        try:
            if path == "/":
                return self.send(200, index_page())
            if path == "/healthz":
                return self.send(200, b"ok", "text/plain")
            if path == "/jobs":
                return self.send(200, page("Recent comparisons", "<h1>Recent comparisons</h1><p class='sub'>Results are kept on the server; each link is permanent.</p>" + jobs_list(recent_jobs(200))))
            if path == "/api":
                return self.send(200, page("API", API_DOC))
            if path == "/api/hosts":
                return self.send_json(200, {"hosts": HOSTS.names()})
            if path == "/api/refs":
                host = q.get("host", ["aosp"])[0]
                project = q.get("project", [mg.AOSP_MANIFEST_PROJECT])[0]
                if host not in HOSTS.names():
                    return self.send_json(400, {"error": "unknown host"})
                return self.send_json(200, {"refs": list_refs(host, project)})
            m = re.match(r"^/api/jobs/([^/]+)/log$", path)
            if m and JOB_ID_RE.match(m.group(1)):
                return self.send_json(*job_log(m.group(1), q))
            m = re.match(r"^/api/jobs/([^/]+)$", path)
            if m and JOB_ID_RE.match(m.group(1)):
                job = read_job(m.group(1))
                return self.send_json(200, job) if job else self.send_json(404, {"error": "not found"})
            m = re.match(r"^/r/([^/]+)/?$", path)
            if m and JOB_ID_RE.match(m.group(1)):
                return self.send(200, job_page(m.group(1)))
            m = re.match(r"^/r/([^/]+)/([^/]+)$", path)
            if m and JOB_ID_RE.match(m.group(1)) and m.group(2) in DOWNLOADS:
                f = job_dir(m.group(1)) / m.group(2)
                if f.exists():
                    ctype = {"md": "text/markdown", "csv": "text/csv", "json": "application/json",
                             "xml": "application/xml"}[f.suffix[1:]]
                    job = read_job(m.group(1)) or {}
                    fname = mg.safe_name(f"{job.get('old_label', 'old')}-to-{job.get('new_label', 'new')}")
                    return self.send(200, f.read_bytes(), ctype + "; charset=utf-8",
                                     {"Content-Disposition": f'inline; filename="{fname}-{f.name}"'})
            self.send(404, page("Not found", "<h1>Not found</h1>"))
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self.send_json(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/compare":
            return self.send_json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n <= 0 or n > MAX_BODY:
            return self.send_json(413 if n > MAX_BODY else 400, {"error": "missing or oversized body"})
        try:
            req = json.loads(self.rfile.read(n))
            client = self.headers.get("CF-Connecting-IP") or self.client_address[0]
            jid = submit(req, refresh=bool(req.get("refresh")), client=client)
            job = read_job(jid) or {}
            self.send_json(202, {"id": jid, "url": f"/r/{jid}", "status": job.get("status")})
        except TooMany as e:
            self.send_json(429, {"error": str(e)})
        except (BadRequest, ValueError, TypeError) as e:
            self.send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self.send_json(500, {"error": f"{type(e).__name__}: {e}"})


def main() -> None:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    recover_jobs()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print(f"manifest-gap listening on :{PORT}, data {DATA}, hosts {HOSTS.names()}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
