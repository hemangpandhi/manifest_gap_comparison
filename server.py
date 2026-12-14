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


def submit(req: dict, refresh: bool = False) -> str:
    norm = normalize(req)
    jid = job_id(norm)
    job = read_job(jid)
    if job and not refresh and job.get("status") in ("queued", "running", "done"):
        return jid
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
        write_job(jid, progress={"phase": "Writing report", "done": 0, "total": 0})
        mg.write_reports(d, diff, commits)
        write_job(jid, status="done", finished=time.time(), elapsed=round(time.time() - t0, 1),
                  summary=mg.summarize(diff, commits),
                  progress={"phase": "done", "done": 1, "total": 1})
    except mg.GapError as e:
        write_job(jid, status="failed", error=str(e), finished=time.time())
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        write_job(jid, status="failed", error=f"{type(e).__name__}: {e}", finished=time.time())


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
:root{--bg:#f7f7f5;--fg:#1d1d1b;--muted:#6b6b66;--card:#fff;--line:#e3e2dc;--accent:#2f6f4f;
--accent-fg:#fff;--add:#2f7d4a;--rm:#b3412f;--warn:#9a6a00;--code:#f0efe9;--bar:#dfe9e3}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--fg:#ecebe6;--muted:#a3a29b;--card:#1d1d1b;
--line:#33322e;--accent:#6fbf93;--accent-fg:#0f1f17;--add:#7cc997;--rm:#e8907e;--warn:#e0b55a;
--code:#262623;--bar:#24382d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:var(--accent)}code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.88em}
code{background:var(--code);padding:1px 5px;border-radius:4px}
header{border-bottom:1px solid var(--line);background:var(--card)}
.wrap{max-width:1180px;margin:0 auto;padding:0 16px}
header .wrap{display:flex;align-items:center;gap:16px;height:56px}
header a.brand{font-weight:650;text-decoration:none;color:var(--fg);font-size:17px}
header nav a{color:var(--muted);text-decoration:none;margin-left:14px;font-size:14px}
main{padding:24px 0 64px}h1{font-size:24px;margin:0 0 6px}h2{font-size:18px;margin:28px 0 10px}
.sub{color:var(--muted);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media (max-width:760px){.grid2{grid-template-columns:1fr}}
label{display:block;font-size:13px;color:var(--muted);margin:10px 0 4px}
input[type=text],input[type=url],input[type=number],select,textarea{width:100%;padding:8px 10px;
border:1px solid var(--line);border-radius:7px;background:var(--bg);color:var(--fg);font:inherit}
textarea{min-height:120px;font-family:ui-monospace,monospace;font-size:12px}
.tabs{display:flex;gap:4px;margin:6px 0 4px}.tabs button{flex:1;padding:6px;border:1px solid var(--line);
background:transparent;color:var(--muted);border-radius:7px;cursor:pointer;font:inherit;font-size:13px}
.tabs button.on{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
.btn{display:inline-block;padding:9px 18px;border-radius:8px;border:1px solid var(--accent);
background:var(--accent);color:var(--accent-fg);font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
.btn.ghost{background:transparent;color:var(--accent)}.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
details summary{cursor:pointer;color:var(--muted);font-size:14px}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600;
position:sticky;top:0;background:var(--card);cursor:pointer;user-select:none}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}.scroll{max-height:520px;overflow:auto}
.stats{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.stat b{display:block;font-size:22px;font-variant-numeric:tabular-nums}.stat span{color:var(--muted);font-size:12.5px}
.add{color:var(--add)}.rm{color:var(--rm)}.warn{color:var(--warn)}.muted{color:var(--muted)}
.bar{height:10px;background:var(--bar);border-radius:5px;overflow:hidden}.bar i{display:block;height:100%;
background:var(--accent);transition:width .4s}
.pill{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;border:1px solid var(--line)}
.filter{max-width:320px;margin:0 0 8px}.err{border-color:var(--rm);color:var(--rm)}
.toc a{margin-right:12px;font-size:14px}
"""

SORT_JS = """
document.querySelectorAll('table.sortable th').forEach((th,i)=>th.addEventListener('click',()=>{
 const t=th.closest('table'),tb=t.tBodies[0],rows=[...tb.rows],asc=th.dataset.asc!=='1';
 t.querySelectorAll('th').forEach(x=>delete x.dataset.asc);th.dataset.asc=asc?'1':'0';
 const v=r=>{const s=r.cells[i]?r.cells[i].innerText.replace(/[,+]/g,''):'';const n=parseFloat(s);
  return isNaN(n)?s.toLowerCase():n};
 rows.sort((a,b)=>{const x=v(a),y=v(b);return (x>y?1:x<y?-1:0)*(asc?1:-1)});rows.forEach(r=>tb.appendChild(r))}));
document.querySelectorAll('input.filter').forEach(inp=>inp.addEventListener('input',()=>{
 const q=inp.value.toLowerCase(),t=document.getElementById(inp.dataset.for);
 [...t.tBodies[0].rows].forEach(r=>r.style.display=r.innerText.toLowerCase().includes(q)?'':'none')}));
"""


def page(title: str, body: str, extra_head: str = "") -> bytes:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{E(title)}</title><style>{CSS}</style>{extra_head}</head><body>
<header><div class="wrap"><a class="brand" href="/">Manifest gap</a>
<nav><a href="/">New comparison</a><a href="/jobs">Recent</a><a href="/api">API</a>
<a href="https://github.com/hemangpandhi/manifest_gap_comparison">Source</a></nav></div></header>
<main><div class="wrap">{body}</div></main><script>{SORT_JS}</script></body></html>""".encode()


def side_form(which: str, title: str) -> str:
    host_opts = "".join(f'<option value="{E(h)}">{E(h)}</option>' for h in HOSTS.names())
    url_tab = '<button type="button" data-t="url">URL</button>' if ALLOW_URLS else \
        '<button type="button" data-t="url">Gitiles URL</button>'
    return f"""
<div class="card side" data-side="{which}">
 <b>{title}</b>
 <div class="tabs"><button type="button" class="on" data-t="ref">Tag / branch</button>{url_tab}
 <button type="button" data-t="xml">Upload / paste XML</button></div>
 <div class="pane" data-t="ref">
  <label>Tag or branch</label>
  <input type="text" name="ref" list="refs-{which}" placeholder="android-17.0.0_r1" autocomplete="off">
  <datalist id="refs-{which}"></datalist>
  <details><summary>Manifest repository</summary>
   <label>Host</label><select name="host">{host_opts}</select>
   <label>Manifest project</label><input type="text" name="project" value="platform/manifest">
   <label>Manifest file</label><input type="text" name="file" value="default.xml">
  </details>
 </div>
 <div class="pane" data-t="url" hidden>
  <label>Manifest URL (Gitiles file URL{', or any raw XML URL' if ALLOW_URLS else ''})</label>
  <input type="url" name="url" placeholder="https://android.googlesource.com/platform/manifest/+/refs/tags/android-17.0.0_r2/default.xml">
  <label>Base for relative &lt;remote fetch&gt; (optional)</label>
  <input type="text" name="remote_base" placeholder="https://android.googlesource.com/platform/manifest">
 </div>
 <div class="pane" data-t="xml" hidden>
  <label>Name</label><input type="text" name="name" placeholder="vendor-bsp">
  <label>Manifest file (or paste below; use a fully flattened manifest, e.g. <code>repo manifest -r</code>)</label>
  <input type="file" accept=".xml,text/xml">
  <textarea name="xml" placeholder="&lt;manifest&gt;…"></textarea>
  <label>Base for relative &lt;remote fetch&gt; (optional)</label>
  <input type="text" name="remote_base_xml" placeholder="https://android.googlesource.com/platform/manifest">
 </div>
</div>"""


FORM_JS = """
const refsLoaded={};
function sideEl(w){return document.querySelector('.side[data-side="'+w+'"]')}
document.querySelectorAll('.side').forEach(s=>{
 s.dataset.type='ref';
 s.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>{
  s.querySelectorAll('.tabs button').forEach(x=>x.classList.toggle('on',x===b));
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
 s.querySelector('[name=host]').onchange=load;s.querySelector('[name=project]').onchange=load;
});
function fill(s,refs){const dl=s.querySelector('datalist');if(dl.dataset.n==refs.length)return;
 dl.innerHTML=refs.slice(0,3000).map(r=>'<option value="'+r.replace(/"/g,'&quot;')+'">').join('');dl.dataset.n=refs.length}
function sideVal(w){const s=sideEl(w),q=n=>s.querySelector('[name='+n+']').value.trim(),t=s.dataset.type;
 if(t==='ref')return{type:'ref',ref:q('ref'),host:q('host'),project:q('project'),file:q('file')};
 if(t==='url')return{type:'url',url:q('url'),remote_base:q('remote_base')};
 return{type:'xml',xml:s.querySelector('[name=xml]').value,name:q('name'),remote_base:q('remote_base_xml')}}
function preset(a,b){[['old',a],['new',b]].forEach(([w,v])=>{const s=sideEl(w);
 s.querySelector('.tabs button[data-t=ref]').click();s.querySelector('[name=ref]').value=v;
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
 catch(e){msg.textContent=e.message;msg.className='rm'}};
"""


def index_page() -> bytes:
    body = f"""
<h1>Compare two Android manifests</h1>
<p class="sub">Find which projects were added, removed or moved between two <code>repo</code> manifests,
how many commits each project gained, and which commits on the old side never reached the new side.</p>
<div class="row" style="margin-bottom:14px">
 <span class="muted" style="font-size:14px">Presets:</span>
 <button class="btn ghost" type="button" onclick="preset('android-17.0.0_r1','android-17.0.0_r2')">17 r1 → 17 r2</button>
 <button class="btn ghost" type="button" onclick="preset('android-automotiveos-14.0.0_lts7','android-17.0.0_r1')">14 AAOS LTS 7 → 17 r1</button>
 <button class="btn ghost" type="button" onclick="preset('android-automotiveos-15.0.0_lts5','android-17.0.0_r2')">15 AAOS LTS 5 → 17 r2</button>
</div>
<div class="grid2">{side_form('old', 'Old (baseline)')}{side_form('new', 'New (target)')}</div>
<div class="card" style="margin-top:16px">
 <label style="display:flex;gap:8px;align-items:center;color:var(--fg);font-size:15px;margin:0">
  <input type="checkbox" id="commits" checked> Compare commits and find gap commits
  <span class="muted" style="font-size:13px">(minutes on first run, cached afterwards)</span></label>
 <details style="margin-top:10px"><summary>Options</summary>
  <div class="grid2">
   <div><label>Only these paths (globs, one per line)</label><textarea id="only" style="min-height:70px"
     placeholder="packages/services/Car*&#10;hardware/interfaces"></textarea></div>
   <div><label>Skip paths (default: prebuilts/*, */prebuilts/*, toolchain/*)</label><textarea id="ignore"
     style="min-height:70px"></textarea></div>
  </div>
  <label>Max commits counted per project and direction</label><input type="number" id="cap" value="20000" min="100" max="200000" style="max-width:200px">
  <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" id="refresh"> Re-run even if today's result exists</label>
 </details>
 <div class="row" style="margin-top:14px"><button class="btn" id="go" type="button">Compare</button><span id="msg"></span></div>
</div>
<h2>Recent comparisons</h2>{jobs_table(recent_jobs(10))}
<script>{FORM_JS}</script>"""
    return page("Manifest gap comparison", body)


def jobs_table(jobs: list) -> str:
    if not jobs:
        return '<p class="muted">None yet.</p>'
    rows = []
    for j in jobs:
        st = j.get("status", "")
        cls = {"done": "add", "failed": "rm"}.get(st, "warn")
        rows.append(f"<tr><td><a href='/r/{E(j['id'])}'>{E(j.get('old_label', ''))} → "
                    f"{E(j.get('new_label', ''))}</a></td><td class='{cls}'>{E(st)}</td>"
                    f"<td class='muted'>{time.strftime('%Y-%m-%d %H:%M', time.localtime(j.get('created', 0)))}</td></tr>")
    return ("<div class='card scroll'><table><thead><tr><th>Comparison</th><th>Status</th><th>Created</th>"
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>")


def _table(tid: str, cols: list, rows: list, numeric: set = frozenset(), filt: bool = True) -> str:
    if not rows:
        return '<p class="muted">None.</p>'
    head = "".join(f"<th class='{'n' if i in numeric else ''}'>{E(c)}</th>" for i, c in enumerate(cols))
    body = "".join("<tr>" + "".join(f"<td class='{'n' if i in numeric else ''}'>{c}</td>"
                                    for i, c in enumerate(r)) + "</tr>" for r in rows)
    f = f"<input class='filter' type='text' placeholder='Filter…' data-for='{tid}'>" if filt and len(rows) > 8 else ""
    return (f"{f}<div class='card scroll' style='padding:0'><table id='{tid}' class='sortable'>"
            f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>")


def commit_link(c: dict, proj: dict) -> str:
    host = proj.get("host", "")
    sha = c["commit"]
    if host:
        return f"<a class='mono' href='{E(host)}/{E(proj['name'])}/+/{E(sha)}'>{E(sha[:10])}</a>"
    return f"<span class='mono'>{E(sha[:10])}</span>"


def job_page(jid: str) -> bytes:
    job = read_job(jid)
    if not job:
        return page("Not found", "<h1>Comparison not found</h1><p><a href='/'>Start a new one</a></p>")
    title = f"{job.get('old_label')} → {job.get('new_label')}"
    head = f"<h1>{E(title)}</h1>"
    st = job.get("status")
    if st in ("queued", "running"):
        pr = job.get("progress", {})
        pct = int(100 * pr.get("done", 0) / pr["total"]) if pr.get("total") else (3 if st == "running" else 0)
        body = f"""{head}<p class="sub">Running. This page updates by itself; you can also bookmark it and come back.</p>
<div class="card"><div class="row" style="justify-content:space-between"><b id="phase">{E(pr.get('phase', st))}</b>
<span id="cnt" class="muted">{pr.get('done', 0)} / {pr.get('total', 0)} projects</span></div>
<div class="bar" style="margin-top:10px"><i id="fill" style="width:{pct}%"></i></div></div>
<script>setInterval(async()=>{{const j=await (await fetch('/api/jobs/{jid}')).json();
if(j.status==='done'||j.status==='failed'){{location.reload();return}}
const p=j.progress||{{}};document.getElementById('phase').textContent=p.phase||j.status;
document.getElementById('cnt').textContent=(p.done||0)+' / '+(p.total||0)+' projects';
document.getElementById('fill').style.width=(p.total?Math.round(100*p.done/p.total):3)+'%'}},2000)</script>"""
        return page(title, body)
    if st == "failed":
        return page(title, f"{head}<div class='card err'><b>Failed:</b> {E(job.get('error') or '')}</div>"
                           f"<p><a href='/'>Try another comparison</a></p>")

    d = job_dir(jid)
    diff = json.loads((d / "diff.json").read_text())
    commits = json.loads((d / "commits.json").read_text()) if (d / "commits.json").exists() else None
    cp = (commits or {}).get("projects", {})
    o, n, s = diff["old"], diff["new"], diff["summary"]

    stats = [("Projects", f"{o['project_count']:,} → {n['project_count']:,}", ""),
             ("Added", f"+{s['added']:,}", "add"), ("Removed", f"−{s['removed']:,}", "rm"),
             ("Moved / replaced", f"{s['moved']:,} / {s['replaced']:,}", ""),
             ("Attribute changes", f"{s['attribute_changes']:,}", "")]
    if commits:
        ok = [c for c in cp.values() if "error" not in c]
        stats += [("New commits", f"{sum(c['new_commits'] for c in ok):,}", ""),
                  ("Actionable gap commits", f"{sum(mg._actionable(c) for c in ok):,}", "warn"),
                  ("Projects with errors", f"{len(cp) - len(ok):,}", "rm" if len(cp) != len(ok) else "")]
    stat_html = "".join(f"<div class='stat'><b class='{c}'>{E(v)}</b><span>{E(k)}</span></div>" for k, v, c in stats)
    dl = " ".join(f"<a class='pill' href='/r/{jid}/{f}'>{f}</a>" for f in DOWNLOADS if (d / f).exists())

    secs = []
    toc = []

    def sec(anchor, title, html_):
        toc.append(f"<a href='#{anchor}'>{E(title)}</a>")
        secs.append(f"<h2 id='{anchor}'>{E(title)}</h2>{html_}")

    if commits:
        gaps = sorted(((p, c) for p, c in cp.items() if c.get("gap_commits")),
                      key=lambda kv: (-mg._actionable(kv[1]), -len(kv[1]["gap_commits"]), kv[0]))
        blocks = []
        for p, c in gaps:
            act = [g for g in c["gap_commits"] if not g.get("noise")]
            noise = len(c["gap_commits"]) - len(act)
            if not act:
                continue
            items = "".join(f"<tr><td>{commit_link(g, c)}</td><td>{E(g['subject'])}</td>"
                            f"<td class='muted'>{E(g['author'])}</td><td class='muted'>{E(g['time'][4:16])}</td></tr>"
                            for g in act[:300])
            more = f"<p class='muted'>…and {len(act) - 300} more in gaps.csv</p>" if len(act) > 300 else ""
            trunc = " <span class='pill warn'>match pool truncated</span>" if c.get("gap_match_pool_truncated") else ""
            blocks.append(f"<details class='card' style='margin-bottom:8px'><summary><code>{E(p)}</code> — "
                          f"<b>{len(act):,}</b> actionable"
                          f"{f', {noise:,} release-automation' if noise else ''}{trunc}</summary>"
                          f"<div class='scroll' style='margin-top:8px'><table>{items}</table></div>{more}</details>")
        sec("gaps", "Gap commits (old side only)",
            "<p class='muted'>Commits reachable from the old revision but not the new one, with no new-side commit "
            "carrying the same Change-Id or subject. These are candidates to port forward, or to confirm as "
            "intentionally dropped. Release-automation commits (version bumps, merge bookkeeping) are hidden "
            "here and included in <code>gaps.csv</code>.</p>" + ("".join(blocks) or "<p class='muted'>None.</p>"))
        ok = {p: c for p, c in cp.items() if "error" not in c}
        rows = [[f"<code>{E(p)}</code>", f"{c['new_commits']:,}{'+' if c['new_truncated'] else ''}",
                 f"{c['old_only_commits']:,}", f"{mg._actionable(c):,}"]
                for p, c in sorted(ok.items(), key=lambda kv: -kv[1]["new_commits"]) if c["new_commits"] or c["old_only_commits"]]
        sec("commits", "Commit delta per project",
            _table("t-commits", ["Path", "New commits", "Old-only", "Actionable gap"], rows, {1, 2, 3}))
    sec("added", f"Added projects ({s['added']})",
        _table("t-added", ["Path", "Name", "Groups"],
               [[f"<code>{E(x['path'])}</code>", E(x["name"]), E(", ".join(x["groups"]))] for x in diff["added"]]))
    sec("removed", f"Removed projects ({s['removed']})",
        _table("t-removed", ["Path", "Name", "Groups"],
               [[f"<code>{E(x['path'])}</code>", E(x["name"]), E(", ".join(x["groups"]))] for x in diff["removed"]]))
    if diff["moved"] or diff["replaced"]:
        sec("moved", "Moved and replaced projects",
            _table("t-moved", ["Kind", "Name(s)", "Old path", "New path"],
                   [["moved", E(x["name"]), f"<code>{E(x['old_path'])}</code>", f"<code>{E(x['new_path'])}</code>"]
                    for x in diff["moved"]] +
                   [["replaced", E(f"{x['old_name']} → {x['new_name']}"), f"<code>{E(x['path'])}</code>",
                     f"<code>{E(x['path'])}</code>"] for x in diff["replaced"]]))
    sec("attrs", f"Attribute changes ({s['attribute_changes']})",
        _table("t-attrs", ["Path", "Changes"],
               [[f"<code>{E(x['path'])}</code>", E(mg._fmt_changes(x["changes"]))] for x in diff["attribute_changes"]]))
    if commits:
        errs = [[f"<code>{E(p)}</code>", E(c["error"])] for p, c in sorted(cp.items()) if "error" in c]
        if errs:
            sec("errors", f"Projects with errors ({len(errs)})", _table("t-errs", ["Path", "Error"], errs))

    meta = (f"<code>{E(o['default_revision'])}</code> → <code>{E(n['default_revision'])}</code>"
            f" · finished {time.strftime('%Y-%m-%d %H:%M', time.localtime(job.get('finished', 0)))}"
            f" in {job.get('elapsed', 0):.0f}s")
    body = (f"{head}<p class='sub'>{meta}</p><div class='stats'>{stat_html}</div>"
            f"<p style='margin-top:14px'>Download: {dl}</p><p class='toc'>{' '.join(toc)}</p>{''.join(secs)}")
    return page(title, body)


API_DOC = """
<h1>API</h1>
<p class="sub">JSON over HTTP. No authentication.</p>
<h2>Start a comparison</h2>
<pre class="card mono" style="overflow:auto">curl -s -X POST http://HOST/api/compare -H 'Content-Type: application/json' -d '{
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
<pre class="card mono">GET /api/jobs/&lt;id&gt;            status, progress, summary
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
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8",
             headers: Optional[dict] = None) -> None:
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
                return self.send(200, page("Recent comparisons", "<h1>Recent comparisons</h1>" + jobs_table(recent_jobs(200))))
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
            jid = submit(req, refresh=bool(req.get("refresh")))
            job = read_job(jid) or {}
            self.send_json(202, {"id": jid, "url": f"/r/{jid}", "status": job.get("status")})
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
