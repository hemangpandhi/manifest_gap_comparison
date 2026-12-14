#!/usr/bin/env python3
"""Compare two repo manifests and find the gap between them.

Examples: android-17.0.0_r1 -> android-17.0.0_r2, or
android-automotiveos-14.0.0_lts7 -> android-17.0.0_r1, or your vendor manifest
against AOSP.

No local checkout is needed. Manifests come from a Gitiles host (AOSP by default),
any URL, or a local file; per-project commit deltas come from the Gitiles log API
of whichever host each project lives on (public or authenticated Gerrit/Gitiles).

Subcommands:
    fetch     Download a manifest and save it.
    diff      Project-level diff (added/removed/moved/replaced/attributes),
              written to reports/<old>-to-<new>/.
              With --commits: per-project commit delta between the two
              revisions, plus a "gap" list: commits on the OLD side that the
              NEW side lacks (not ancestors and no matching Change-Id/subject).

Manifest specs (OLD / NEW):
    android-17.0.0_r1                    tag or branch of --manifest-project
                                         on --gitiles (default AOSP platform/manifest)
    https://host/proj/+/refs/tags/x/default.xml   Gitiles file URL
    https://example.com/manifest.xml     any raw XML URL
    path/to/manifest.xml                 local file (<include> resolved next to it)

Stdlib only. Python 3.8+.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import csv
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

AOSP_GITILES = "https://android.googlesource.com"
AOSP_MANIFEST_PROJECT = "platform/manifest"
USER_AGENT = "manifest-gap-comparison/2.0"
CHANGE_ID_RE = re.compile(r"^Change-Id:\s*(I[0-9a-f]{40})\s*$", re.M)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DEFAULT_IGNORE = ["prebuilts/*", "*/prebuilts/*", "toolchain/*"]
# Release-automation commits (version bumps, merge bookkeeping): reported, but not
# counted as actionable gaps.
NOISE_AUTHORS = ("android-build-coastguard-worker@", "android-build-merge-worker",
                 "android-build-prod", "android-build-team-robot@", "treehugger-gerrit@")
NOISE_SUBJECT_RE = re.compile(
    r"^(Version bump to |\[coastguard skipped\]|\[automerger( skipped)?\]|Merge |Snap for |Automerger merge|"
    r"Revert \"Merge |Merge cherrypicks|Merge sparse cherrypicks|"
    r"(Update|Bump) (build|platform) (id|version))", re.I)


SQUASH_RE = re.compile(r"^Squash(ed)? history (as of|at|up to)\b", re.I)
BRANCH_ONLY_RE = re.compile(r"DO[ _-]NOT[ _-]MERGE|RESTRICT[ _-]AUTOMERGE", re.I)


def norm_subject(s: str) -> str:
    """Subject key for matching the same change across branches: drops the
    automerger 'am: <sha>' chain, cherry-pick notes and leading tags such as
    [automerger], [conflict], DO NOT MERGE:, RESTRICT AUTOMERGE:."""
    s = re.sub(r"(\s+am:\s+[0-9a-f]{7,40})+\s*$", "", s)
    s = re.sub(r"\s*\(cherry picked from.*\)$", "", s)
    for _ in range(3):
        s = re.sub(r"^\s*(\[[^\]]*\]|(DO NOT MERGE|RESTRICT AUTOMERGE|DNM)\s*[:\-]?)\s*", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip().lower()


def is_branch_only(c: dict) -> bool:
    return bool(BRANCH_ONLY_RE.search(c["subject"]))


def is_noise(c: dict) -> bool:
    return c["author"].startswith(NOISE_AUTHORS) or bool(NOISE_SUBJECT_RE.match(c["subject"]))


class GapError(Exception):
    """User-facing error (bad ref, unreachable host, bad XML...)."""


# When True (the web service sets it), never contact hosts that resolve to private,
# loopback, link-local or otherwise non-public addresses, except configured hosts.
BLOCK_PRIVATE = False


def check_public_url(url: str) -> None:
    import ipaddress
    import socket
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise GapError(f"unsupported URL {url!r}")
    if not BLOCK_PRIVATE:
        return
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except OSError as e:
        raise GapError(f"can't resolve {u.hostname}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise GapError(f"{u.hostname} resolves to a non-public address; not allowed on this server")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_safe_opener = urllib.request.build_opener(_SafeRedirect)


# --------------------------------------------------------------------------- #
# Manifest model
# --------------------------------------------------------------------------- #
@dataclass
class Project:
    name: str
    path: str
    remote: str
    revision: str
    upstream: str = ""
    groups: List[str] = field(default_factory=list)
    clone_depth: str = ""
    linkfiles: List[str] = field(default_factory=list)
    copyfiles: List[str] = field(default_factory=list)


@dataclass
class Manifest:
    label: str
    default_revision: str
    default_remote: str
    remotes: Dict[str, Dict[str, str]]  # name -> {fetch, revision}
    projects: Dict[str, Project]        # keyed by checkout path
    source_url: str = ""                # URL the manifest came from (for relative fetch)

    def project_url(self, p: Project) -> str:
        """Clone URL base for a project, as repo would compute it."""
        fetch = self.remotes.get(p.remote, {}).get("fetch", "")
        base = urllib.parse.urljoin(self.source_url, fetch) if self.source_url else fetch
        return base.rstrip("/") + "/" + p.name


def _split_groups(s: str) -> List[str]:
    return sorted(filter(None, re.split(r"[,\s]+", s or "")))


def parse_manifest(xml_text: str, label: str = "", include_loader=None,
                   source_url: str = "") -> Manifest:
    """Parse repo manifest XML. Supports <remote>, <default>, <project>,
    <remove-project>, <extend-project>, and <include> (via include_loader)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise GapError(f"{label or 'manifest'}: invalid XML: {e}") from e
    if root.tag != "manifest":
        raise GapError(f"{label or 'manifest'}: root element is <{root.tag}>, not <manifest>")
    remotes: Dict[str, Dict[str, str]] = {}
    default_rev = ""
    default_remote = ""
    by_path: Dict[str, Project] = {}

    def walk(el: ET.Element, depth: int = 0) -> None:
        nonlocal default_rev, default_remote
        if depth > 10:
            raise GapError("manifest <include> nesting too deep")
        for child in el:
            tag = child.tag
            if tag == "include":
                if include_loader is None:
                    raise GapError(f"manifest includes {child.get('name')!r}; "
                                   "it can't be resolved for this source")
                try:
                    walk(ET.fromstring(include_loader(child.get("name"))), depth + 1)
                except ET.ParseError as e:
                    raise GapError(f"include {child.get('name')}: invalid XML: {e}") from e
            elif tag == "remote":
                remotes[child.get("name")] = {"fetch": child.get("fetch", ""),
                                              "revision": child.get("revision", "")}
            elif tag == "default":
                default_rev = child.get("revision", default_rev)
                default_remote = child.get("remote", default_remote)
            elif tag == "project":
                name = child.get("name")
                path = child.get("path") or name
                remote = child.get("remote") or default_remote
                rev = (child.get("revision") or remotes.get(remote, {}).get("revision")
                       or default_rev)
                by_path[path] = Project(
                    name=name, path=path, remote=remote, revision=rev,
                    upstream=child.get("upstream", ""),
                    groups=_split_groups(child.get("groups", "")),
                    clone_depth=child.get("clone-depth", ""),
                    linkfiles=sorted(f"{c.get('src')} -> {c.get('dest')}" for c in child.iter("linkfile")),
                    copyfiles=sorted(f"{c.get('src')} -> {c.get('dest')}" for c in child.iter("copyfile")),
                )
            elif tag == "remove-project":
                name, path = child.get("name"), child.get("path")
                for k in [k for k, v in by_path.items()
                          if (name is None or v.name == name) and (path is None or v.path == path)]:
                    del by_path[k]
            elif tag == "extend-project":
                for v in by_path.values():
                    if v.name != child.get("name"):
                        continue
                    if child.get("path") and v.path != child.get("path"):
                        continue
                    if child.get("groups"):
                        v.groups = sorted(set(v.groups) | set(_split_groups(child.get("groups"))))
                    if child.get("revision"):
                        v.revision = child.get("revision")
                    if child.get("remote"):
                        v.remote = child.get("remote")

    walk(root)
    if not default_rev and any(not p.revision for p in by_path.values()):
        raise GapError(f"{label or 'manifest'}: no <default revision=...> and some projects "
                       "have no revision")
    return Manifest(label, default_rev, default_remote, remotes, by_path, source_url)


# --------------------------------------------------------------------------- #
# HTTP / Gitiles
# --------------------------------------------------------------------------- #
class RateLimiter:
    """Simple shared limiter: at most `rate` requests/second across threads,
    with a global pause when the server says 429."""

    def __init__(self, rate: float):
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        if not self.interval:
            return
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_at)
            self.next_at = at + self.interval
        if at > now:
            time.sleep(at - now)

    def pause(self, seconds: float) -> None:
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + seconds)


class Gitiles:
    """Client for one Gitiles host. If user/password are set, requests go to
    the authenticated '/a/' namespace with HTTP Basic auth (Gerrit style)."""

    def __init__(self, base: str, user: str = "", password: str = "",
                 rate: float = 8.0, retries: int = 8, cache_dir: Optional[Path] = None):
        self.base = base.rstrip("/")
        self.auth = None
        if user:
            self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.limiter = RateLimiter(rate)
        self.retries = retries
        self.cache_dir = cache_dir

    def url(self, project: str, rest: str) -> str:
        prefix = "/a" if self.auth else ""
        return f"{self.base}{prefix}/{project.strip('/')}/{rest}"

    def get(self, url: str, limit: int = 0) -> bytes:
        delay = 2.0
        for attempt in range(self.retries + 1):
            self.limiter.wait()
            try:
                headers = {"User-Agent": USER_AGENT}
                if self.auth:
                    headers["Authorization"] = self.auth
                req = urllib.request.Request(url, headers=headers)
                with _safe_opener.open(req, timeout=180) as r:
                    return r.read(limit) if limit else r.read()
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403, 404) or attempt == self.retries:
                    raise
                if e.code == 429:
                    ra = e.headers.get("Retry-After", "")
                    wait = float(ra) if ra.isdigit() else max(delay, 30.0)
                    self.limiter.pause(wait)
                    time.sleep(wait)
                    delay = min(delay * 2, 120)
                    continue
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                if attempt == self.retries:
                    raise
            time.sleep(delay)
            delay = min(delay * 2, 120)
        raise RuntimeError("unreachable")

    def file_text(self, project: str, ref: str, path: str) -> str:
        url = self.url(project, f"+/{urllib.parse.quote(ref, safe='/')}/{path}?format=TEXT")
        immutable = ref.startswith("refs/tags/") or bool(SHA_RE.match(ref))
        cpath = None
        if self.cache_dir and immutable:
            cpath = self.cache_dir / "files" / hashlib.sha256(url.encode()).hexdigest()
            if cpath.exists():
                return cpath.read_text()
        text = base64.b64decode(self.get(url)).decode()
        if cpath:
            _atomic_write(cpath, text)
        return text

    def json(self, url: str):
        raw = self.get(url).decode()
        if raw.startswith(")]}'"):
            raw = raw[4:]
        return json.loads(raw)

    def refs(self, project: str, prefix: str = "refs/") -> List[str]:
        d = self.json(self.url(project, f"+refs/{prefix[5:]}?format=JSON"))
        return sorted(prefix + k if not k.startswith("refs/") else k for k in d)

    def log(self, project: str, rng: str, page: int = 10000, cap: int = 0
            ) -> Tuple[List[dict], bool]:
        """Commits in `rng` ('A..B'), newest first. Returns (commits, truncated)."""
        out: List[dict] = []
        start = None
        while True:
            q = {"format": "JSON", "n": str(page if not cap else min(page, cap - len(out)))}
            if start:
                q["s"] = start
            d = self.json(self.url(project, f"+log/{urllib.parse.quote(rng, safe='/.')}?"
                                   f"{urllib.parse.urlencode(q)}"))
            for c in d.get("log", []):
                msg = c.get("message", "")
                out.append({
                    "commit": c["commit"],
                    "subject": msg.split("\n", 1)[0],
                    "change_id": (CHANGE_ID_RE.findall(msg) or [""])[-1],
                    "author": c.get("author", {}).get("email", ""),
                    "time": c.get("committer", {}).get("time", ""),
                })
            start = d.get("next")
            if cap and len(out) >= cap:
                return out[:cap], bool(start) or len(out) > cap
            if not start:
                return out, False


DIFF_CAP_BYTES = 48 << 20     # per-diff download cap (decoded size)
DIFF_TOP_FILES = 300


def parse_diffstat(text: str, top: int = DIFF_TOP_FILES) -> dict:
    """Line counts from a unified git diff. 'mod' estimates modified lines: in each
    block of removed lines followed by added lines, min(removed, added) are counted
    as modifications (git itself only knows additions and deletions)."""
    files: List[list] = []
    cur = None
    in_hunk = False
    add = dele = mod = binary = 0
    rd = ra = 0

    def flush():
        nonlocal rd, ra, mod
        if cur is not None:
            m = min(rd, ra)
            mod += m
            cur[3] += m
        rd = ra = 0

    for line in text.split("\n"):
        if line.startswith("diff --git "):
            flush()
            m = re.match(r'diff --git "?a/(.*?)"? "?b/(.*?)"?$', line)
            cur = [m.group(2) if m else line[11:], 0, 0, 0, 0]
            files.append(cur)
            in_hunk = False
            continue
        if cur is None:
            continue
        if not in_hunk:
            if line.startswith("@@"):
                in_hunk = True
            elif line.startswith("Binary files") or line.startswith("GIT binary patch"):
                cur[4] = 1
            continue
        c = line[:1]
        if c == "+":
            ra += 1; add += 1; cur[1] += 1
        elif c == "-":
            if ra:
                flush()
            rd += 1; dele += 1; cur[2] += 1
        elif c == "@":
            flush()
        else:
            flush()
    flush()
    binary = sum(f[4] for f in files)
    files.sort(key=lambda f: -(f[1] + f[2]))
    return {"files": len(files), "add": add, "del": dele, "mod": mod, "binary": binary,
            "top": [f[:4] for f in files[:top]]}


def diff_stat(g: "Gitiles", project: str, spec: str, cap: int = DIFF_CAP_BYTES) -> dict:
    """diffstat for 'A..B' or a single commit '<sha>^!' via Gitiles (cached when immutable)."""
    parts = spec[:-2].split("..") if spec.endswith("^!") else spec.split("..")
    cpath = None
    if g.cache_dir and all(_immutable(x) for x in parts):
        key = json.dumps([g.base, project, spec, cap, 2])
        cpath = g.cache_dir / "diffstat" / (hashlib.sha256(key.encode()).hexdigest() + ".json")
        if cpath.exists():
            return json.loads(cpath.read_text())
    url = g.url(project, f"+/{urllib.parse.quote(spec, safe='/.')}/?format=TEXT")
    raw = g.get(url, limit=cap * 4 // 3 + 8)
    truncated = len(raw) > cap * 4 // 3
    if truncated:
        raw = raw[: (cap * 4 // 3) // 4 * 4]
    text = base64.b64decode(raw).decode("utf-8", "replace")
    if truncated:   # drop the partial last file so counts stay consistent
        text = text[: text.rfind("\ndiff --git ")] if "\ndiff --git " in text else ""
    st = parse_diffstat(text)
    st["truncated"] = truncated
    if cpath:
        _atomic_write(cpath, json.dumps(st))
    return st


def add_diffstats(hosts: "Hosts", commits: dict, jobs: int = 8, progress=None,
                  per_commit: bool = True) -> dict:
    """Adds c['diffstat'] (old_rev..new_rev code difference) to every compared
    project and g['stat'] = [files, add, del] to each actionable missing commit."""
    items = [(p, c) for p, c in commits.get("projects", {}).items() if "error" not in c and c.get("host")]
    totals = {"files": 0, "add": 0, "del": 0, "mod": 0, "projects": 0, "truncated": 0, "failed": 0,
              "gap_add": 0, "gap_del": 0, "gap_files": 0}

    def one(item):
        path, c = item
        g, name = hosts.for_url(c["host"].rstrip("/") + "/" + c["name"])
        if g is None:
            return path, "no host"
        try:
            if c.get("new_commits", 1) == 0 and c.get("old_only_commits", 1) == 0:
                c["diffstat"] = {"files": 0, "add": 0, "del": 0, "mod": 0, "binary": 0, "top": [], "truncated": False}
            else:
                c["diffstat"] = diff_stat(g, name, f"{c['old_rev']}..{c['new_rev']}")
            if per_commit:
                for gc in c.get("gap_commits", []):
                    if gc.get("noise") or "stat" in gc:
                        continue
                    st = diff_stat(g, name, gc["commit"] + "^!")
                    gc["stat"] = [st["files"], st["add"], st["del"]]
            return path, ""
        except Exception as e:  # noqa: BLE001
            c["diffstat_error"] = f"{type(e).__name__}: {e}"[:200]
            return path, c["diffstat_error"]

    done = 0
    with cf.ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        for path, err in ex.map(one, items):
            done += 1
            if progress:
                progress(done, len(items), path)
    for p, c in items:
        d = c.get("diffstat")
        if not d:
            totals["failed"] += 1
            continue
        totals["projects"] += 1
        for k in ("files", "add", "del", "mod"):
            totals[k] += d[k]
        totals["truncated"] += bool(d.get("truncated"))
        for gc in c.get("gap_commits", []):
            if "stat" in gc and not gc.get("noise"):
                totals["gap_files"] += gc["stat"][0]; totals["gap_add"] += gc["stat"][1]; totals["gap_del"] += gc["stat"][2]
    commits["diffstat"] = totals
    return totals


def log_page(g: "Gitiles", project: str, rng: str, start: str = "", n: int = 500) -> dict:
    """One page of a Gitiles log range, compact: {'commits': [[sha, subject, author,
    date, change_id]], 'next': cursor}. Cached on disk for immutable ranges."""
    a, _, b = rng.partition("..")
    cpath = None
    if g.cache_dir and _immutable(a) and _immutable(b):
        key = json.dumps([g.base, project, rng, start, n])
        cpath = g.cache_dir / "pages" / (hashlib.sha256(key.encode()).hexdigest() + ".json")
        if cpath.exists():
            return json.loads(cpath.read_text())
    q = {"format": "JSON", "n": str(n)}
    if start:
        q["s"] = start
    d = g.json(g.url(project, f"+log/{urllib.parse.quote(rng, safe='/.')}?{urllib.parse.urlencode(q)}"))
    out = {"commits": [], "next": d.get("next", "")}
    for c in d.get("log", []):
        msg = c.get("message", "")
        out["commits"].append([c["commit"], msg.split("\n", 1)[0], c.get("author", {}).get("email", ""),
                               _iso_day(c.get("committer", {}).get("time", "")),
                               (CHANGE_ID_RE.findall(msg) or [""])[-1]])
    if cpath:
        _atomic_write(cpath, json.dumps(out))
    return out


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


@dataclass
class HostConfig:
    name: str
    gitiles: str                       # Gitiles base URL, e.g. https://gerrit.corp/plugins/gitiles
    match: List[str] = field(default_factory=list)  # project URL prefixes served by this host
    user: str = ""
    password: str = ""
    rate: float = 8.0


class Hosts:
    """Maps project clone URLs to Gitiles clients. Configured hosts first;
    unknown https hosts are tried anonymously as Gitiles (like googlesource)."""

    def __init__(self, configs: List[HostConfig], cache_dir: Optional[Path] = None,
                 allow_unknown: bool = True):
        self.configs = configs
        self.cache_dir = cache_dir
        self.allow_unknown = allow_unknown
        self._clients: Dict[str, Gitiles] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_file(cls, path: Optional[Path], cache_dir: Optional[Path] = None) -> "Hosts":
        configs = [HostConfig("aosp", AOSP_GITILES, [AOSP_GITILES, "https://android.googlesource.com"])]
        allow_unknown = True
        if path and path.is_file():
            data = json.loads(path.read_text())
            allow_unknown = data.get("allow_unknown_hosts", True)
            for h in data.get("hosts", []):
                pw = h.get("password", "")
                if h.get("password_env"):
                    pw = os.environ.get(h["password_env"], "")
                configs.insert(0, HostConfig(h["name"], h["gitiles"], h.get("match", [h["gitiles"]]),
                                             h.get("user", ""), pw, float(h.get("rate", 8.0))))
        return cls(configs, cache_dir, allow_unknown)

    def _client(self, cfg: HostConfig) -> Gitiles:
        with self._lock:
            if cfg.name not in self._clients:
                self._clients[cfg.name] = Gitiles(cfg.gitiles, cfg.user, cfg.password, cfg.rate,
                                                  cache_dir=self.cache_dir)
            return self._clients[cfg.name]

    def by_name(self, name: str) -> Gitiles:
        for c in self.configs:
            if c.name == name:
                return self._client(c)
        raise GapError(f"unknown host {name!r}; configured: {[c.name for c in self.configs]}")

    def names(self) -> List[str]:
        return [c.name for c in self.configs]

    def for_url(self, project_url: str) -> Tuple[Optional[Gitiles], str]:
        """Return (client, project_name_on_that_host) for a clone URL."""
        u = project_url.rstrip("/")
        if u.endswith(".git"):
            u = u[:-4]
        for cfg in self.configs:
            for pre in cfg.match:
                pre = pre.rstrip("/")
                if u.startswith(pre + "/"):
                    return self._client(cfg), u[len(pre) + 1:]
        parsed = urllib.parse.urlparse(u)
        if self.allow_unknown and parsed.scheme == "https":
            try:
                check_public_url(u)
            except GapError:
                return None, ""
            base = f"https://{parsed.netloc}"
            cfg = HostConfig(parsed.netloc, base, [base])
            with self._lock:
                self.configs.append(cfg)
            return self._client(cfg), parsed.path.strip("/")
        return None, ""


# --------------------------------------------------------------------------- #
# Manifest sources
# --------------------------------------------------------------------------- #
GITILES_FILE_RE = re.compile(r"^(https?://[^/]+(?:/plugins/gitiles)?)/(?:a/)?(.+?)/\+/(.+)$")


def resolve_manifest_ref(g: Gitiles, project: str, ref: str, manifest_file: str) -> str:
    if ref.startswith("refs/") or SHA_RE.match(ref):
        return ref
    for cand in (f"refs/tags/{ref}", f"refs/heads/{ref}"):
        try:
            g.file_text(project, cand, manifest_file)
            return cand
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise GapError(f"{g.base}/{project}: HTTP {e.code}") from e
    raise GapError(f"{ref!r} is neither a tag nor a branch of {project} on {g.base} "
                   f"(or it has no {manifest_file})")


def load_manifest(spec: str, hosts: Hosts, host: str = "aosp",
                  manifest_project: str = AOSP_MANIFEST_PROJECT,
                  manifest_file: str = "default.xml", xml_text: Optional[str] = None,
                  remote_base: str = "", label: str = "") -> Tuple[str, Manifest]:
    """Load a manifest from a spec (see module docstring) or from xml_text.
    Returns (raw xml, Manifest)."""
    def fetch_url(url: str) -> str:
        check_public_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with _safe_opener.open(req, timeout=60) as r:
                data = r.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise GapError(f"{url}: manifest larger than 16 MB")
                return data.decode()
        except GapError:
            raise
        except Exception as e:  # noqa: BLE001
            raise GapError(f"can't fetch {url}: {e}") from e

    default_base = f"{AOSP_GITILES}/{AOSP_MANIFEST_PROJECT}"
    if xml_text is not None:
        return xml_text, parse_manifest(xml_text, label or "uploaded", None,
                                        remote_base or default_base)

    p = Path(spec)
    if spec.endswith(".xml") and p.exists():
        base = p.parent
        text = p.read_text()
        return text, parse_manifest(text, label or p.stem,
                                    lambda n: (base / n).read_text(), remote_base or default_base)

    m = GITILES_FILE_RE.match(spec) if spec.startswith("http") else None
    if m:
        base, project, rest = m.groups()
        ref, _, fpath = rest.partition("/")
        if ref == "refs":  # refs/tags/x/file or refs/heads/x/file
            kind, name_file = fpath.split("/", 1)
            name, _, fpath = name_file.partition("/")
            ref = f"refs/{kind}/{name}"
        g, _ = hosts.for_url(f"{base}/{project}")
        if g is None:
            raise GapError(f"no configured Gitiles host for {spec}")
        try:
            text = g.file_text(project, ref, fpath)
        except urllib.error.HTTPError as e:
            raise GapError(f"{spec}: HTTP {e.code}") from e
        d = fpath.rsplit("/", 1)[0] if "/" in fpath else ""
        loader = lambda n: g.file_text(project, ref, f"{d}/{n}" if d else n)  # noqa: E731
        return text, parse_manifest(text, label or ref.split("/")[-1], loader,
                                    remote_base or f"{base}/{project}")

    if spec.startswith(("http://", "https://")):
        text = fetch_url(spec)
        loader = lambda n: fetch_url(urllib.parse.urljoin(spec, n))  # noqa: E731
        return text, parse_manifest(text, label or Path(urllib.parse.urlparse(spec).path).stem,
                                    loader, remote_base or default_base)

    g = hosts.by_name(host)
    full = resolve_manifest_ref(g, manifest_project, spec, manifest_file)
    try:
        text = g.file_text(manifest_project, full, manifest_file)
    except urllib.error.HTTPError as e:
        raise GapError(f"{manifest_project}@{full}: HTTP {e.code}") from e
    loader = lambda n: g.file_text(manifest_project, full, n)  # noqa: E731
    return text, parse_manifest(text, label or spec, loader,
                                remote_base or f"{g.base}/{manifest_project}")


# --------------------------------------------------------------------------- #
# Project-level diff
# --------------------------------------------------------------------------- #
def diff_manifests(a: Manifest, b: Manifest) -> dict:
    added, removed, moved, replaced, changed, common = [], [], [], [], [], []
    a_paths, b_paths = set(a.projects), set(b.projects)

    for path in sorted(a_paths & b_paths):
        pa, pb = a.projects[path], b.projects[path]
        if pa.name != pb.name:
            replaced.append({"path": path, "old_name": pa.name, "new_name": pb.name})
            continue
        common.append(path)
        deltas = {}
        for attr in ("groups", "clone_depth", "remote", "upstream", "linkfiles", "copyfiles"):
            va, vb = getattr(pa, attr), getattr(pb, attr)
            if va != vb:
                if isinstance(va, list):
                    deltas[attr] = {"added": sorted(set(vb) - set(va)),
                                    "removed": sorted(set(va) - set(vb))}
                else:
                    deltas[attr] = {"old": va, "new": vb}
        if deltas:
            changed.append({"path": path, "name": pa.name, "changes": deltas})

    only_a = {p: a.projects[p] for p in a_paths - b_paths}
    only_b = {p: b.projects[p] for p in b_paths - a_paths}
    for path, pa in sorted(only_a.items()):
        cands = [pb for pb in only_b.values() if pb.name == pa.name]
        if len(cands) == 1:
            pb = cands[0]
            moved.append({"name": pa.name, "old_path": path, "new_path": pb.path})
            common.append(pb.path)
            del only_b[pb.path]
        else:
            removed.append({"name": pa.name, "path": path, "groups": pa.groups})
    for path, pb in sorted(only_b.items()):
        added.append({"name": pb.name, "path": path, "groups": pb.groups})

    return {
        "old": {"label": a.label, "default_revision": a.default_revision,
                "project_count": len(a.projects)},
        "new": {"label": b.label, "default_revision": b.default_revision,
                "project_count": len(b.projects)},
        "summary": {"added": len(added), "removed": len(removed), "moved": len(moved),
                    "replaced": len(replaced), "attribute_changes": len(changed),
                    "common": len(common)},
        "added": added, "removed": removed, "moved": moved,
        "replaced": replaced, "attribute_changes": changed,
        "common_paths": sorted(common),
    }


def area_of(path: str) -> str:
    parts = path.split("/")
    if parts[0] in ("device", "hardware", "vendor", "packages", "frameworks", "system") and len(parts) > 1:
        return "/".join(parts[:2])
    return parts[0]


# --------------------------------------------------------------------------- #
# Commit-level delta
# --------------------------------------------------------------------------- #
def _immutable(rev: str) -> bool:
    return rev.startswith("refs/tags/") or bool(SHA_RE.match(rev))


def commit_job(g: Gitiles, name: str, old_rev: str, new_rev: str, cap: int,
               match_cap: int) -> dict:
    """Commit delta for one project. Never raises; errors go in res['error']."""
    res = {"name": name, "host": g.base, "old_rev": old_rev, "new_rev": new_rev}
    cpath = None
    if g.cache_dir and _immutable(old_rev) and _immutable(new_rev):
        key = json.dumps([g.base, name, old_rev, new_rev, cap, match_cap, 4])
        cpath = g.cache_dir / "commits" / (hashlib.sha256(key.encode()).hexdigest() + ".json")
        if cpath.exists():
            return json.loads(cpath.read_text())
    try:
        # Old-only side first: usually small, and decides how much of the new side
        # we need (enough to match gap Change-Ids).
        old_only, old_trunc = g.log(name, f"{new_rev}..{old_rev}", cap=cap)
        want = max(cap, match_cap) if old_only and cap else (0 if old_only else cap)
        pool, pool_trunc = g.log(name, f"{old_rev}..{new_rev}", cap=want)
        res["history_squashed"] = any(SQUASH_RE.match(c["subject"]) for c in pool)
    except urllib.error.HTTPError as e:
        res["error"] = f"HTTP {e.code}" + (" (no access?)" if e.code in (401, 403) else "")
        return res
    except Exception as e:  # noqa: BLE001  network etc.
        res["error"] = f"{type(e).__name__}: {e}"
        return res
    new_only = pool[:cap] if cap else pool
    res["new_commits"] = len(new_only)
    res["new_truncated"] = pool_trunc or (bool(cap) and len(pool) > cap)
    res["old_only_commits"] = len(old_only)
    res["old_only_truncated"] = old_trunc
    ids = {c["change_id"] for c in pool if c["change_id"]}
    subjects = {norm_subject(c["subject"]) for c in pool}
    res["gap_commits"] = [c for c in old_only
                          if not (c["change_id"] and c["change_id"] in ids)
                          and norm_subject(c["subject"]) not in subjects]
    for c in res["gap_commits"]:
        c["noise"] = is_noise(c)
    res["actionable_gaps"] = sum(1 for c in res["gap_commits"] if not c["noise"])
    res["gap_match_pool_truncated"] = bool(old_only) and pool_trunc
    res["new_commit_sample"] = [{"commit": c["commit"], "subject": c["subject"], "author": c.get("author", ""),
                                 "date": _iso_day(c.get("time", "")), "change_id": c.get("change_id", "")}
                                for c in new_only[:20]]
    if cpath:
        _atomic_write(cpath, json.dumps(res))
    return res


def commit_delta(hosts: Hosts, a: Manifest, b: Manifest, diff: dict, jobs: int = 8,
                 cap: int = 20000, match_cap: int = 60000,
                 ignore: Optional[List[str]] = None, only: Optional[List[str]] = None,
                 progress: Optional[Callable[[int, int], None]] = None) -> dict:
    ignore = DEFAULT_IGNORE if ignore is None else ignore
    moved = {m["new_path"]: m["old_path"] for m in diff["moved"]}
    tasks, skipped, results = [], [], {}
    for new_path in diff["common_paths"]:
        old_path = moved.get(new_path, new_path)
        if only and not any(fnmatch.fnmatch(new_path, pat) for pat in only):
            continue
        if any(fnmatch.fnmatch(new_path, pat) for pat in ignore):
            skipped.append({"path": new_path, "reason": "ignored"})
            continue
        pa, pb = a.projects[old_path], b.projects[new_path]
        ga, na = hosts.for_url(a.project_url(pa))
        gb, nb = hosts.for_url(b.project_url(pb))
        if gb is None:
            results[new_path] = {"name": pb.name, "error": f"no Gitiles host for {b.project_url(pb)}"}
        elif ga is not gb or na != nb:
            results[new_path] = {"name": pb.name, "error": "old and new are on different hosts/repos"}
        else:
            tasks.append((new_path, gb, nb, pa.revision, pb.revision))

    total = len(tasks)
    if progress:
        progress(0, total)
    with cf.ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        futs = {ex.submit(commit_job, g, n, ro, rn, cap, match_cap): p
                for p, g, n, ro, rn in tasks}
        for i, fut in enumerate(cf.as_completed(futs), 1):
            results[futs[fut]] = fut.result()
            if progress:
                progress(i, total)
    return {"cap_per_direction": cap, "match_cap": match_cap,
            "projects": dict(sorted(results.items())), "skipped": skipped}


def _split_patch(patch: bytes) -> list:
    files, cur = [], None
    for line in patch.split(b"\n"):
        if line.startswith(b"diff --git "):
            cur = {"head": [line], "hunks": [], "bin": False}
            files.append(cur)
        elif cur is None:
            continue
        elif line.startswith(b"@@"):
            cur["hunks"].append([line])
        elif cur["hunks"]:
            cur["hunks"][-1].append(line)
        else:
            cur["head"].append(line)
            if line.startswith((b"GIT binary patch", b"Binary files")):
                cur["bin"] = True
    return files


def content_verdict(gd: str, new_rev: str, sha: str, index_file: str) -> str:
    """Is the code of commit `sha` in `new_rev`? Each hunk is applied in reverse
    (present) or forward (absent) to new_rev's tree, with relaxed context.
    Returns present | mostly_present | partial | mostly_absent | absent |
    rewritten (no hunk applies either way) | merge | unknown."""
    import subprocess
    env = dict(os.environ, GIT_INDEX_FILE=index_file)
    run = lambda *a, inp=None: subprocess.run(["git", "-C", gd, *a], input=inp, capture_output=True, env=env)
    par = run("rev-list", "--parents", "-n1", sha).stdout.decode().split()[1:]
    if len(par) != 1:
        return "merge" if par else "unknown"
    patch = run("diff-tree", "-p", "--binary", "--no-commit-id", "-r", par[0], sha).stdout
    pres = absn = unk = 0
    for f in _split_patch(patch):
        if f["bin"] or not f["hunks"]:
            unk += 1
            continue
        for h in f["hunks"]:
            t = b"\n".join(f["head"] + h) + b"\n"
            if run("apply", "--cached", "--check", "--recount", "-C1", "-R", "-", inp=t).returncode == 0:
                pres += 1
            elif run("apply", "--cached", "--check", "--recount", "-C1", "-", inp=t).returncode == 0:
                absn += 1
            else:
                unk += 1
    tot = pres + absn + unk
    if not tot:
        return "unknown"
    if pres == tot:
        return "present"
    if absn == tot:
        return "absent"
    if pres and not absn:
        return "mostly_present"
    if absn and not pres:
        return "mostly_absent"
    return "partial" if pres else "rewritten"


def verify_local(commits: dict, new_tree: Path,
                 progress: Optional[Callable[[str], None]] = None, content: bool = False) -> dict:
    """Re-check gap commits against the FULL history of the new revision in a
    local repo checkout or mirror (no scan cap). Gaps whose Change-Id or
    normalized subject appear there are dropped. Returns stats."""
    import subprocess
    import tempfile
    stats = {"checked": 0, "removed": 0, "projects": 0, "no_local_repo": 0}
    cstats: Dict[str, int] = {}
    for path, c in commits.get("projects", {}).items():
        gaps = c.get("gap_commits") or []
        if not gaps:
            continue
        gd = None
        for cand in (new_tree / ".repo" / "projects" / (path + ".git"),
                     new_tree / ".repo" / "project-objects" / (c["name"] + ".git"),
                     new_tree / (path + ".git"),
                     new_tree / (c["name"] + ".git")):
            if cand.is_dir():
                gd = cand
                break
        if gd is None:
            stats["no_local_repo"] += 1
            continue
        r = subprocess.run(["git", "-C", str(gd), "log", "--format=%s%x01%b%x02", c["new_rev"]],
                           capture_output=True, text=True, errors="replace")
        if r.returncode:
            stats["no_local_repo"] += 1
            continue
        ids, subs = set(), set()
        for rec in r.stdout.split("\x02"):
            subj, _, body = rec.strip("\n").partition("\x01")
            if subj:
                subs.add(norm_subject(subj))
                ids.update(CHANGE_ID_RE.findall(body))
        keep = [g for g in gaps if not ((g["change_id"] and g["change_id"] in ids)
                                        or norm_subject(g["subject"]) in subs)]
        stats["checked"] += len(gaps)
        stats["removed"] += len(gaps) - len(keep)
        stats["projects"] += 1
        c["history_squashed"] = any(SQUASH_RE.match(x.split("\x01", 1)[0].strip("\n"))
                                    for x in r.stdout.split("\x02"))
        if content:
            idx = tempfile.mktemp(prefix="mg-idx-")
            subprocess.run(["git", "-C", str(gd), "read-tree", c["new_rev"]], env=dict(os.environ, GIT_INDEX_FILE=idx),
                           capture_output=True)
            for gc in keep:
                if gc.get("noise"):
                    continue
                v = content_verdict(str(gd), c["new_rev"], gc["commit"], idx)
                gc["content"] = v
                cstats[v] = cstats.get(v, 0) + 1
            try:
                os.unlink(idx)
            except OSError:
                pass
        c["gap_commits"] = keep
        c["verified_local"] = True
        c["gap_match_pool_truncated"] = False
        if progress:
            progress(path)
    prev = commits.get("verified_local")
    if isinstance(prev, dict):   # re-verify: keep what earlier runs removed
        stats["removed"] += prev.get("removed", 0)
    stats["projects"] = sum(1 for c in commits.get("projects", {}).values() if c.get("verified_local"))
    if content:
        stats["content"] = cstats
    elif isinstance(prev, dict) and prev.get("content"):
        stats["content"] = prev["content"]
    commits["verified_local"] = stats
    return stats


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def md_escape(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def _fmt_changes(ch: dict) -> str:
    parts = []
    for k, v in ch.items():
        if "old" in v:
            parts.append(f"{k}: {v['old'] or '∅'} → {v['new'] or '∅'}")
        else:
            bits = [f"+{x}" for x in v["added"]] + [f"-{x}" for x in v["removed"]]
            parts.append(f"{k}: " + ", ".join(bits))
    return "; ".join(parts)


def _actionable(c: dict) -> int:
    return c.get("actionable_gaps", len(c.get("gap_commits", [])))


def classify_noise(commits: Optional[dict]) -> None:
    """(Re)classify gap commits with the current noise rules, so cached results
    pick up rule changes."""
    for c in (commits or {}).get("projects", {}).values():
        if "gap_commits" in c:
            for g in c["gap_commits"]:
                g["noise"] = is_noise(g)
                g["branch_only"] = (not g["noise"]) and is_branch_only(g)
            c["actionable_gaps"] = sum(1 for g in c["gap_commits"] if not g["noise"])


def summarize(diff: dict, commits: Optional[dict]) -> List[Tuple[str, str]]:
    s = diff["summary"]
    rows = [("Added projects", f"{s['added']:,}"), ("Removed projects", f"{s['removed']:,}"),
            ("Moved (same name, new path)", f"{s['moved']:,}"),
            ("Replaced (same path, new name)", f"{s['replaced']:,}"),
            ("Attribute changes (groups, clone-depth, linkfile, ...)", f"{s['attribute_changes']:,}"),
            ("Common projects", f"{s['common']:,}")]
    if commits:
        projs = list(commits["projects"].values())
        ok = [c for c in projs if "error" not in c]
        rows += [
            ("Common projects with new commits", f"{sum(1 for c in ok if c['new_commits']):,}"),
            (f"New commits (sum, capped at {commits['cap_per_direction']:,}/project)",
             f"{sum(c['new_commits'] for c in ok):,}"),
            ("Old-only commits (not ancestors of new)", f"{sum(c['old_only_commits'] for c in ok):,}"),
            ("Gap commits (old-only, no matching Change-Id/subject in new)",
             f"{sum(len(c['gap_commits']) for c in ok):,} in "
             f"{sum(1 for c in ok if c['gap_commits']):,} projects"),
            ("Actionable gap commits (excluding release automation)",
             f"{sum(_actionable(c) for c in ok):,} in "
             f"{sum(1 for c in ok if _actionable(c)):,} projects"),
            ("Branch-only gap commits (DO NOT MERGE / RESTRICT AUTOMERGE)",
             f"{sum(1 for c in ok for g in c.get('gap_commits', []) if g.get('branch_only')):,}"),
            ("Projects with errors", f"{len(projs) - len(ok):,}"),
            ("Skipped (ignore globs)", f"{len(commits['skipped']):,}"),
        ]
        ds = commits.get("diffstat")
        if ds:
            rows.append(("Code difference old → new (compared projects)",
                         f"{ds['files']:,} files, +{ds['add']:,} / −{ds['del']:,} lines "
                         f"(~{ds['mod']:,} modified){' (some diffs capped)' if ds['truncated'] else ''}"))
            rows.append(("Size of actionable missing changes",
                         f"{ds['gap_files']:,} file changes, +{ds['gap_add']:,} / −{ds['gap_del']:,} lines"))
        if commits.get("verified_local"):
            v = commits["verified_local"]
            rows.append(("Verified against full local history",
                         f"{v['projects']:,} projects; {v['removed']:,} false gaps removed"))
    return rows


UI_TEMPLATE = Path(__file__).resolve().parent / "ui" / "report.html"


def _iso_day(t: str) -> str:
    try:
        return dt.datetime.strptime(t, "%a %b %d %H:%M:%S %Y %z").strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return ""


def build_view(diff: dict, commits: Optional[dict], meta: Optional[dict] = None,
               samples: bool = True) -> dict:
    """Compact data model for the interactive report UI (ui/report.html)."""
    classify_noise(commits)
    cp = (commits or {}).get("projects", {})
    moved = {m["new_path"]: m["old_path"] for m in diff["moved"]}
    projects, gaps = [], {}
    for p in diff["common_paths"]:
        c = cp.get(p)
        row = {"p": p, "a": area_of(p), "mv": moved.get(p, "")}
        if c:
            row.update({"n": c.get("name", ""), "h": c.get("host", ""),
                        "or": c.get("old_rev", ""), "nr": c.get("new_rev", "")})
            if "error" in c:
                row["e"] = c["error"]
            else:
                row.update({"nc": c["new_commits"], "nt": int(bool(c["new_truncated"])),
                            "oo": c["old_only_commits"], "ga": _actionable(c),
                            "gn": len(c["gap_commits"]) - _actionable(c),
                            "mt": int(bool(c.get("gap_match_pool_truncated"))),
                            "sq": int(bool(c.get("history_squashed")))})
                ds = c.get("diffstat")
                if ds:
                    row["ds"] = [ds["files"], ds["add"], ds["del"], ds["mod"], int(bool(ds.get("truncated")))]
                    row["df"] = ds.get("top", [])[:100 if samples else 25]
                if samples and c.get("new_commit_sample"):
                    row["ns"] = [[x.get("commit", ""), x.get("subject", ""), x.get("author", ""), x.get("date", ""),
                                  x.get("change_id", "")] for x in c["new_commit_sample"][:20]]
                if c["gap_commits"]:
                    gaps[p] = [[g["commit"], g["subject"], g["author"], _iso_day(g["time"]),
                                g["change_id"], int(bool(g.get("noise"))), int(bool(g.get("branch_only"))),
                                g.get("stat") or 0, g.get("content", "")]
                               for g in c["gap_commits"]]
        projects.append(row)
    s = diff["summary"]
    return {
        "meta": dict({"old": diff["old"]["label"], "new": diff["new"]["label"],
                      "old_rev": diff["old"]["default_revision"],
                      "new_rev": diff["new"]["default_revision"],
                      "old_count": diff["old"]["project_count"],
                      "new_count": diff["new"]["project_count"],
                      "commits": commits is not None,
                      "cap": (commits or {}).get("cap_per_direction", 0),
                      "verified": (commits or {}).get("verified_local"),
                      "diffstat": (commits or {}).get("diffstat"),
                      "noise": {"authors": list(NOISE_AUTHORS), "subject": NOISE_SUBJECT_RE.pattern},
                      "generated": time.strftime("%Y-%m-%d %H:%M")}, **(meta or {})),
        "summary": s,
        "projects": projects,
        "gaps": gaps,
        "added": [[x["path"], x["name"], " ".join(x["groups"])] for x in diff["added"]],
        "removed": [[x["path"], x["name"], " ".join(x["groups"])] for x in diff["removed"]],
        "moved": [[x["name"], x["old_path"], x["new_path"]] for x in diff["moved"]],
        "replaced": [[x["path"], x["old_name"], x["new_name"]] for x in diff["replaced"]],
        "attrs": [[x["path"], _fmt_changes(x["changes"])] for x in diff["attribute_changes"]],
        "skipped": len((commits or {}).get("skipped", [])),
    }


def render_html(view: dict, downloads: Optional[List[str]] = None, base: str = "",
                server: bool = False, api: str = "") -> str:
    """Self-contained interactive report (data inlined)."""
    tpl = UI_TEMPLATE.read_text()
    data = json.dumps({"view": view, "downloads": downloads or [], "base": base, "server": server, "api": api},
                      separators=(",", ":")).replace("</", "<\\/")
    title = f"{view['meta']['old']} → {view['meta']['new']} · Manifest gap"
    return (tpl.replace("__TITLE__", title.replace("&", "&amp;").replace("<", "&lt;"))
               .replace("/*__DATA__*/null", data))


def write_reports(out: Path, diff: dict, commits: Optional[dict]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    classify_noise(commits)
    (out / "diff.json").write_text(json.dumps(diff, indent=1) + "\n")
    if commits:
        (out / "commits.json").write_text(json.dumps(commits, indent=1) + "\n")
    cp = (commits or {}).get("projects", {})

    with open(out / "projects.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["status", "name", "old_path", "new_path", "area", "groups",
                    "new_commits", "old_only_commits", "gap_commits", "files_changed",
                    "lines_added", "lines_removed", "lines_modified_est", "note"])
        for x in diff["added"]:
            w.writerow(["added", x["name"], "", x["path"], area_of(x["path"]), " ".join(x["groups"]), "", "", "", "", "", "", "", ""])
        for x in diff["removed"]:
            w.writerow(["removed", x["name"], x["path"], "", area_of(x["path"]), " ".join(x["groups"]), "", "", "", "", "", "", "", ""])
        for x in diff["replaced"]:
            w.writerow(["replaced", f'{x["old_name"]} -> {x["new_name"]}', x["path"], x["path"],
                        area_of(x["path"]), "", "", "", "", "", "", "", "", ""])
        moved = {m["new_path"]: m for m in diff["moved"]}
        for p in diff["common_paths"]:
            c = cp.get(p, {})
            m = moved.get(p)
            note = c.get("error", "")
            if c.get("new_truncated") or c.get("old_only_truncated"):
                note = (note + " truncated").strip()
            ds = c.get("diffstat") or {}
            if ds.get("truncated"):
                note = (note + " diff capped").strip()
            w.writerow(["moved" if m else "common", c.get("name", ""), m["old_path"] if m else p, p,
                        area_of(p), "", c.get("new_commits", ""), c.get("old_only_commits", ""),
                        len(c["gap_commits"]) if "gap_commits" in c else "",
                        ds.get("files", ""), ds.get("add", ""), ds.get("del", ""), ds.get("mod", ""), note])

    gaps = sorted(((p, c) for p, c in cp.items() if c.get("gap_commits")),
                  key=lambda kv: (-_actionable(kv[1]), -len(kv[1]["gap_commits"]), kv[0]))
    if commits:
        with open(out / "gaps.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["path", "project", "commit", "change_id", "author", "time",
                        "automation", "files", "lines_added", "lines_removed", "code_in_new", "subject"])
            for p, c in gaps:
                for g in c["gap_commits"]:
                    w.writerow([p, c["name"], g["commit"], g["change_id"], g["author"],
                                g["time"], "yes" if g.get("noise") else "",
                                *(g.get("stat") or ["", "", ""]), g.get("content", ""), g["subject"]])

    o, n = diff["old"], diff["new"]
    L = [f"# Manifest gap report: `{o['label']}` → `{n['label']}`\n",
         "Generated by [`manifest_gap.py`](https://github.com/hemangpandhi/manifest_gap_comparison).\n",
         "| | Old | New |\n|---|---|---|",
         f"| Label | `{o['label']}` | `{n['label']}` |",
         f"| Default revision | `{o['default_revision']}` | `{n['default_revision']}` |",
         f"| Projects | {o['project_count']:,} | {n['project_count']:,} |\n",
         "## Summary\n", "| Category | Count |\n|---|---|"]
    L += [f"| {k} | {v} |" for k, v in summarize(diff, commits)]
    L.append("")

    areas: Dict[str, List[int]] = {}
    for x in diff["added"]:
        areas.setdefault(area_of(x["path"]), [0, 0])[0] += 1
    for x in diff["removed"]:
        areas.setdefault(area_of(x["path"]), [0, 0])[1] += 1
    if areas:
        L += ["## Added / removed by area\n", "| Area | Added | Removed |\n|---|---|---|"]
        L += [f"| `{k}` | {ad} | {rm} |" for k, (ad, rm) in
              sorted(areas.items(), key=lambda kv: (-(kv[1][0] + kv[1][1]), kv[0]))]
        L.append("")

    def table(title, rows, cols, fmt):
        if not rows:
            return
        L.append(f"## {title} ({len(rows)})\n")
        L.append("| " + " | ".join(cols) + " |\n|" + "---|" * len(cols))
        L.extend("| " + " | ".join(fmt(r)) + " |" for r in rows)
        L.append("")

    table("Added projects", diff["added"], ["Path", "Name", "Groups"],
          lambda x: [f"`{x['path']}`", f"`{x['name']}`", md_escape(", ".join(x["groups"]))])
    table("Removed projects", diff["removed"], ["Path", "Name", "Groups"],
          lambda x: [f"`{x['path']}`", f"`{x['name']}`", md_escape(", ".join(x["groups"]))])
    table("Moved projects", diff["moved"], ["Name", "Old path", "New path"],
          lambda x: [f"`{x['name']}`", f"`{x['old_path']}`", f"`{x['new_path']}`"])
    table("Replaced projects", diff["replaced"], ["Path", "Old name", "New name"],
          lambda x: [f"`{x['path']}`", f"`{x['old_name']}`", f"`{x['new_name']}`"])
    table("Attribute changes", diff["attribute_changes"], ["Path", "Changes"],
          lambda x: [f"`{x['path']}`", md_escape(_fmt_changes(x["changes"]))])

    if commits:
        ok = {p: c for p, c in cp.items() if "error" not in c}
        top = [(p, c) for p, c in sorted(ok.items(), key=lambda kv: -kv[1]["new_commits"])[:50]
               if c["new_commits"]]
        table("Top 50 projects by new commits", top,
              ["Path", "New commits", "Old-only", "Gap", "Actionable gap"],
              lambda pc: [f"`{pc[0]}`",
                          f"{pc[1]['new_commits']:,}{'+' if pc[1]['new_truncated'] else ''}",
                          f"{pc[1]['old_only_commits']:,}", f"{len(pc[1]['gap_commits']):,}",
                          f"{_actionable(pc[1]):,}"])
        if gaps:
            L.append(f"## Gap commits by project ({len(gaps)} projects)\n")
            L.append("Commits reachable from the OLD revision but not the NEW one, with no commit "
                     "in the new range carrying the same `Change-Id` or subject. They are "
                     "candidates to port forward, or to confirm as intentionally dropped. "
                     "*Actionable* excludes release-automation commits (version bumps, "
                     "merge bookkeeping). The full list is in `gaps.csv`.\n")
            L.append("| Path | Actionable | All gap commits | Match pool truncated |\n|---|---|---|---|")
            L.extend(f"| `{p}` | {_actionable(c):,} | {len(c['gap_commits']):,} | "
                     f"{'yes' if c['gap_match_pool_truncated'] else ''} |" for p, c in gaps)
            L.append("")
        errs = sorted((p, c["error"]) for p, c in cp.items() if "error" in c)
        table("Projects with errors", errs, ["Path", "Error"],
              lambda pe: [f"`{pe[0]}`", md_escape(pe[1])])
    (out / "report.md").write_text("\n".join(L) + "\n")
    if UI_TEMPLATE.exists():
        files = [f for f in ("report.md", "projects.csv", "gaps.csv", "diff.json", "commits.json")
                 if (out / f).exists()]
        (out / "report.html").write_text(render_html(build_view(diff, commits), files))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def safe_name(ref: str) -> str:
    for pre in ("refs/tags/", "refs/heads/"):
        if ref.startswith(pre):
            ref = ref[len(pre):]
    return re.sub(r"[^A-Za-z0-9._-]+", "_", ref).strip("_") or "manifest"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("GAP_CONFIG", "hosts.json"),
                    help="JSON host config for private Gerrit/Gitiles (see hosts.example.json)")
    ap.add_argument("--cache-dir", default=".cache")
    ap.add_argument("--host", default="aosp", help="configured host holding the manifest project")
    ap.add_argument("--manifest-project", default=AOSP_MANIFEST_PROJECT)
    ap.add_argument("--manifest-file", default="default.xml")
    ap.add_argument("--remote-base", default="",
                    help="URL relative <remote fetch> values resolve against (for raw/local XML)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", help="download a manifest")
    f.add_argument("ref")
    f.add_argument("--out-dir", default="manifests")

    s = sub.add_parser("diff", help="compare two manifests")
    s.add_argument("old")
    s.add_argument("new")
    s.add_argument("--out", help="output dir (default reports/<old>-to-<new>)")
    s.add_argument("--manifest-dir", default="manifests", help="where fetched manifests are saved")
    s.add_argument("--commits", action="store_true", help="also compute per-project commit delta")
    s.add_argument("--jobs", type=int, default=8)
    s.add_argument("--cap", type=int, default=20000,
                   help="max commits counted per project per direction (0 = unlimited)")
    s.add_argument("--match-cap", type=int, default=60000,
                   help="max new-side commits fetched to match gap Change-Ids")
    s.add_argument("--ignore-glob", action="append", default=None,
                   help=f"skip paths for commit delta (default: {DEFAULT_IGNORE})")
    s.add_argument("--only", action="append", help="restrict commit delta to path globs")

    s.add_argument("--diffstat", action="store_true",
                   help="also count lines added/removed per project and per missing change (with --commits)")
    ds_ = sub.add_parser("diffstat", help="add line counts (files, +/- lines) to an existing report")
    ds_.add_argument("report_dir")
    ds_.add_argument("--jobs", type=int, default=6)

    v = sub.add_parser("verify", help="re-check a report's gap commits against full local git history")
    v.add_argument("report_dir")
    v.add_argument("--content", action="store_true",
                   help="also test each missing change's code against the new tree (hunk by hunk)")
    v.add_argument("--new-tree", required=True,
                   help="repo checkout or mirror containing the NEW revision with full history")

    args = ap.parse_args(argv)
    cache = Path(args.cache_dir) if args.cache_dir else None
    hosts = Hosts.from_file(Path(args.config), cache)
    common = dict(hosts=hosts, host=args.host, manifest_project=args.manifest_project,
                  manifest_file=args.manifest_file, remote_base=args.remote_base)
    def ds_progress(i: int, total: int, path: str) -> None:
        if i == total or i % 50 == 0:
            print(f"  diffstat: {i}/{total} projects", file=sys.stderr, flush=True)

    if args.cmd == "diffstat":
        d = Path(args.report_dir)
        diff = json.loads((d / "diff.json").read_text())
        commits = json.loads((d / "commits.json").read_text())
        t = add_diffstats(hosts, commits, args.jobs, ds_progress)
        write_reports(d, diff, commits)
        print(f"{t['projects']:,} projects: {t['files']:,} files, +{t['add']:,} / -{t['del']:,} lines; "
              f"missing changes +{t['gap_add']:,} / -{t['gap_del']:,}; {t['truncated']} capped, {t['failed']} failed")
        return 0
    if args.cmd == "verify":
        d = Path(args.report_dir)
        diff = json.loads((d / "diff.json").read_text())
        commits = json.loads((d / "commits.json").read_text())
        st = verify_local(commits, Path(args.new_tree), content=args.content)
        write_reports(d, diff, commits)
        print(f"verified {st['checked']} gap commits in {st['projects']} projects against "
              f"{args.new_tree}: {st['removed']} found in the new release and removed; "
              f"{st['no_local_repo']} projects had no local history")
        return 0
    try:
        if args.cmd == "fetch":
            text, m = load_manifest(args.ref, **common)
            out = Path(args.out_dir) / f"{safe_name(m.label)}.xml"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text)
            print(f"{out}: {len(m.projects)} projects, default revision {m.default_revision}")
            return 0

        ta, a = load_manifest(args.old, **common)
        tb, b = load_manifest(args.new, **common)
        a.label, b.label = safe_name(a.label), safe_name(b.label)
        if args.manifest_dir:
            md = Path(args.manifest_dir)
            md.mkdir(parents=True, exist_ok=True)
            (md / f"{a.label}.xml").write_text(ta)
            (md / f"{b.label}.xml").write_text(tb)
    except GapError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    d = diff_manifests(a, b)
    commits = None
    if args.commits:
        t0 = time.time()

        def progress(i: int, total: int) -> None:
            if i == total or i % 50 == 0:
                print(f"  commits: {i}/{total} projects ({time.time() - t0:.0f}s)",
                      file=sys.stderr, flush=True)
        commits = commit_delta(hosts, a, b, d, args.jobs, args.cap, args.match_cap,
                               args.ignore_glob, args.only, progress)
        if args.diffstat:
            add_diffstats(hosts, commits, args.jobs, ds_progress)
    out = Path(args.out or f"reports/{a.label}-to-{b.label}")
    write_reports(out, d, commits)
    s = d["summary"]
    print(f"{a.label} ({len(a.projects)}) -> {b.label} ({len(b.projects)}): "
          f"+{s['added']} -{s['removed']} moved {s['moved']} replaced {s['replaced']} "
          f"attr-changed {s['attribute_changes']} -> {out}/report.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
