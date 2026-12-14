#!/usr/bin/env python3
"""Compare two AOSP repo manifests (e.g. android-17.0.0_r1 -> android-17.0.0_r2,
or android-automotiveos-14.0.0_lts7 -> android-17.0.0_r1).

No local AOSP checkout is needed: manifests are fetched from the platform/manifest
repo on Gitiles, and (optionally) per-project commit deltas come from the Gitiles
log API.

Subcommands:
    fetch     Download a manifest at a tag/branch and save it.
    diff      Project-level diff (added/removed/moved/replaced/groups/...),
              written to reports/<old>-to-<new>/.
              With --commits: per-project commit delta between the two
              revisions, plus a "gap" list: commits on the OLD side that the
              NEW side lacks (not ancestors and no matching Change-Id/subject).

Stdlib only. Python 3.8+.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import csv
import fnmatch
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_GITILES = "https://android.googlesource.com"
MANIFEST_PROJECT = "platform/manifest"
USER_AGENT = "manifest-gap-comparison/1.0"
CHANGE_ID_RE = re.compile(r"^Change-Id:\s*(I[0-9a-f]{40})\s*$", re.M)
DEFAULT_IGNORE = ["prebuilts/*", "*/prebuilts/*", "toolchain/*"]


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
    groups: list[str] = field(default_factory=list)
    clone_depth: str = ""
    linkfiles: list[str] = field(default_factory=list)
    copyfiles: list[str] = field(default_factory=list)


@dataclass
class Manifest:
    label: str
    default_revision: str
    default_remote: str
    remotes: dict[str, str]
    projects: dict[str, Project]  # keyed by project path (unique in a checkout)


def parse_manifest(xml_text: str, label: str = "",
                   include_loader=None) -> Manifest:
    """Parse repo manifest XML. Supports <remote>, <default>, <project>,
    <remove-project>, <extend-project>, and <include> (via include_loader)."""
    root = ET.fromstring(xml_text)
    remotes: dict[str, str] = {}
    default_rev = ""
    default_remote = ""
    by_path: dict[str, Project] = {}

    def walk(el: ET.Element) -> None:
        nonlocal default_rev, default_remote
        for child in el:
            tag = child.tag
            if tag == "include":
                if include_loader is None:
                    raise ValueError(f"manifest includes {child.get('name')!r} "
                                     "but no include loader was given")
                walk(ET.fromstring(include_loader(child.get("name"))))
            elif tag == "remote":
                remotes[child.get("name")] = child.get("fetch", "")
            elif tag == "default":
                default_rev = child.get("revision", default_rev)
                default_remote = child.get("remote", default_remote)
            elif tag == "project":
                name = child.get("name")
                path = child.get("path") or name
                p = Project(
                    name=name,
                    path=path,
                    remote=child.get("remote") or default_remote,
                    revision=child.get("revision") or default_rev,
                    upstream=child.get("upstream", ""),
                    groups=sorted(filter(None, re.split(r"[,\s]+", child.get("groups", "")))),
                    clone_depth=child.get("clone-depth", ""),
                    linkfiles=sorted(f"{c.get('src')} -> {c.get('dest')}" for c in child.iter("linkfile")),
                    copyfiles=sorted(f"{c.get('src')} -> {c.get('dest')}" for c in child.iter("copyfile")),
                )
                by_path[path] = p
            elif tag == "remove-project":
                name = child.get("name")
                path = child.get("path")
                for k in [k for k, v in by_path.items()
                          if v.name == name and (path is None or v.path == path)]:
                    del by_path[k]
            elif tag == "extend-project":
                name = child.get("name")
                for v in by_path.values():
                    if v.name != name:
                        continue
                    if child.get("path") and v.path != child.get("path"):
                        continue
                    if child.get("groups"):
                        v.groups = sorted(set(v.groups) | set(
                            filter(None, re.split(r"[,\s]+", child.get("groups")))))
                    if child.get("revision"):
                        v.revision = child.get("revision")
                    if child.get("remote"):
                        v.remote = child.get("remote")

    walk(root)
    if not default_rev:
        raise ValueError("manifest has no <default revision=...>")
    return Manifest(label, default_rev, default_remote, remotes, by_path)


# --------------------------------------------------------------------------- #
# Gitiles access
# --------------------------------------------------------------------------- #
class Gitiles:
    def __init__(self, base: str = DEFAULT_GITILES, cache_dir: Path | None = None,
                 retries: int = 4):
        self.base = base.rstrip("/")
        self.cache_dir = cache_dir
        self.retries = retries
        if cache_dir:
            cache_dir.mkdir(parents=True, exist_ok=True)

    def _get(self, url: str, cacheable: bool = True) -> bytes:
        cpath = None
        if self.cache_dir and cacheable:
            cpath = self.cache_dir / hashlib.sha256(url.encode()).hexdigest()
            if cpath.exists():
                return cpath.read_bytes()
        delay = 2.0
        for attempt in range(self.retries + 1):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = r.read()
                break
            except urllib.error.HTTPError as e:
                if e.code in (404, 400):
                    raise
                if attempt == self.retries:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == self.retries:
                    raise
            time.sleep(delay)
            delay *= 2
        if cpath:
            tmp = cpath.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(cpath)
        return data

    def file_text(self, project: str, ref: str, path: str) -> str:
        url = f"{self.base}/{project}/+/{urllib.parse.quote(ref, safe='/')}/{path}?format=TEXT"
        return base64.b64decode(self._get(url, cacheable=not ref.startswith("refs/heads/"))).decode()

    def json(self, url: str, cacheable: bool = True):
        raw = self._get(url, cacheable).decode()
        if raw.startswith(")]}'"):
            raw = raw[4:]
        return json.loads(raw)

    def log(self, project: str, rng: str, page: int = 10000, cap: int = 0):
        """Yield commits in `rng` (e.g. 'A..B'). Stops after `cap` (0 = no cap).
        Returns (commits, truncated)."""
        out: list[dict] = []
        start = None
        while True:
            q = {"format": "JSON", "n": str(page)}
            if start:
                q["s"] = start
            url = (f"{self.base}/{project}/+log/{urllib.parse.quote(rng, safe='/.')}"
                   f"?{urllib.parse.urlencode(q)}")
            d = self.json(url)
            for c in d.get("log", []):
                out.append({
                    "commit": c["commit"],
                    "subject": c.get("message", "").split("\n", 1)[0],
                    "change_id": (CHANGE_ID_RE.findall(c.get("message", "")) or [""])[-1],
                    "author": c.get("author", {}).get("email", ""),
                    "time": c.get("committer", {}).get("time", ""),
                })
                if cap and len(out) >= cap:
                    return out, True
            start = d.get("next")
            if not start:
                return out, False


def resolve_manifest_ref(g: Gitiles, ref: str) -> str:
    """Accept 'android-17.0.0_r1', 'refs/tags/...', 'refs/heads/...'."""
    if ref.startswith("refs/"):
        return ref
    for cand in (f"refs/tags/{ref}", f"refs/heads/{ref}"):
        try:
            g.file_text(MANIFEST_PROJECT, cand, "default.xml")
            return cand
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    raise SystemExit(f"error: {ref!r} is neither a tag nor a branch of {MANIFEST_PROJECT}")


def fetch_manifest(g: Gitiles, ref: str, manifest_file: str = "default.xml") -> tuple[str, Manifest]:
    full = resolve_manifest_ref(g, ref)
    text = g.file_text(MANIFEST_PROJECT, full, manifest_file)
    loader = lambda name: g.file_text(MANIFEST_PROJECT, full, name)  # noqa: E731
    return text, parse_manifest(text, label=ref, include_loader=loader)


def load_manifest_file(path: Path, label: str | None = None) -> Manifest:
    base = path.parent
    return parse_manifest(path.read_text(), label=label or path.stem,
                          include_loader=lambda n: (base / n).read_text())


# --------------------------------------------------------------------------- #
# Project-level diff
# --------------------------------------------------------------------------- #
def diff_manifests(a: Manifest, b: Manifest) -> dict:
    a_by_name = {}
    b_by_name = {}
    for p in a.projects.values():
        a_by_name.setdefault(p.name, []).append(p)
    for p in b.projects.values():
        b_by_name.setdefault(p.name, []).append(p)

    added, removed, moved, replaced, changed, common = [], [], [], [], [], []
    a_paths, b_paths = set(a.projects), set(b.projects)

    # Same path, possibly different name.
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

    # Paths only on one side: detect moves (same name, different path).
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
def project_rev(m: Manifest, path: str) -> str:
    return m.projects[path].revision


def _commit_job(g: Gitiles, name: str, old_rev: str, new_rev: str, cap: int,
                match_cap: int) -> dict:
    res = {"name": name, "old_rev": old_rev, "new_rev": new_rev}
    try:
        new_only, new_trunc = g.log(name, f"{old_rev}..{new_rev}", cap=cap)
        old_only, old_trunc = g.log(name, f"{new_rev}..{old_rev}", cap=cap)
    except urllib.error.HTTPError as e:
        res["error"] = f"HTTP {e.code}"
        return res
    except Exception as e:  # network etc.
        res["error"] = f"{type(e).__name__}: {e}"
        return res
    res["new_commits"] = len(new_only)
    res["new_truncated"] = new_trunc
    res["old_only_commits"] = len(old_only)
    res["old_only_truncated"] = old_trunc
    # Gap analysis: old-only commits whose Change-Id / subject is not present in
    # the new side's new commits are real gaps. Cherry-picks carry the same
    # Change-Id, so they match.
    if old_only:
        pool = new_only
        if new_trunc and match_cap > len(new_only):
            pool, _ = g.log(name, f"{old_rev}..{new_rev}", cap=match_cap)
        ids = {c["change_id"] for c in pool if c["change_id"]}
        subjects = {c["subject"] for c in pool}
        gaps = [c for c in old_only
                if not (c["change_id"] and c["change_id"] in ids) and c["subject"] not in subjects]
        res["gap_commits"] = gaps
        res["gap_match_pool_truncated"] = new_trunc and len(pool) >= match_cap
    else:
        res["gap_commits"] = []
        res["gap_match_pool_truncated"] = False
    res["new_commit_sample"] = [{"commit": c["commit"], "subject": c["subject"]} for c in new_only[:20]]
    return res


def commit_delta(g: Gitiles, a: Manifest, b: Manifest, diff: dict, jobs: int,
                 cap: int, match_cap: int, ignore: list[str],
                 only: list[str] | None = None) -> dict:
    pairs = []  # (name, old_path, new_path)
    moved = {m["new_path"]: m["old_path"] for m in diff["moved"]}
    skipped = []
    for new_path in diff["common_paths"]:
        old_path = moved.get(new_path, new_path)
        name = b.projects[new_path].name
        if only and not any(fnmatch.fnmatch(new_path, pat) for pat in only):
            continue
        if any(fnmatch.fnmatch(new_path, pat) for pat in ignore):
            skipped.append({"path": new_path, "reason": "ignored"})
            continue
        pairs.append((name, old_path, new_path))

    results = {}
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
        futs = {ex.submit(_commit_job, g, name, project_rev(a, op), project_rev(b, np),
                          cap, match_cap): np for name, op, np in pairs}
        for i, fut in enumerate(cf.as_completed(futs), 1):
            np = futs[fut]
            results[np] = fut.result()
            if i % 50 == 0 or i == len(futs):
                print(f"  commits: {i}/{len(futs)} projects ({time.time() - t0:.0f}s)",
                      file=sys.stderr)
    return {"cap_per_direction": cap, "match_cap": match_cap,
            "projects": dict(sorted(results.items())), "skipped": skipped}


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def md_escape(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def write_reports(out: Path, diff: dict, commits: dict | None) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "diff.json").write_text(json.dumps(diff, indent=1) + "\n")
    if commits:
        (out / "commits.json").write_text(json.dumps(commits, indent=1) + "\n")

    with open(out / "projects.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["status", "name", "old_path", "new_path", "area", "groups",
                    "new_commits", "old_only_commits", "gap_commits", "note"])
        for x in diff["added"]:
            w.writerow(["added", x["name"], "", x["path"], area_of(x["path"]), " ".join(x["groups"]), "", "", "", ""])
        for x in diff["removed"]:
            w.writerow(["removed", x["name"], x["path"], "", area_of(x["path"]), " ".join(x["groups"]), "", "", "", ""])
        for x in diff["replaced"]:
            w.writerow(["replaced", f'{x["old_name"]} -> {x["new_name"]}', x["path"], x["path"], area_of(x["path"]), "", "", "", "", ""])
        moved = {m["new_path"]: m for m in diff["moved"]}
        for p in diff["common_paths"]:
            c = (commits or {}).get("projects", {}).get(p, {})
            m = moved.get(p)
            status = "moved" if m else "common"
            note = c.get("error", "")
            if c.get("new_truncated") or c.get("old_only_truncated"):
                note = (note + " truncated").strip()
            w.writerow([status, (commits or {}).get("projects", {}).get(p, {}).get("name", ""),
                        m["old_path"] if m else p, p, area_of(p), "",
                        c.get("new_commits", ""), c.get("old_only_commits", ""),
                        len(c["gap_commits"]) if "gap_commits" in c else "", note])

    o, n, s = diff["old"], diff["new"], diff["summary"]
    L = []
    L.append(f"# Manifest gap report: `{o['label']}` → `{n['label']}`\n")
    L.append("Generated by `manifest_gap.py`. Source: `platform/manifest` `default.xml` on "
             "android.googlesource.com.\n")
    L.append("| | Old | New |\n|---|---|---|")
    L.append(f"| Label | `{o['label']}` | `{n['label']}` |")
    L.append(f"| Default revision | `{o['default_revision']}` | `{n['default_revision']}` |")
    L.append(f"| Projects | {o['project_count']:,} | {n['project_count']:,} |\n")
    L.append("## Summary\n")
    L.append("| Category | Count |\n|---|---|")
    for k, label in (("added", "Added projects"), ("removed", "Removed projects"),
                     ("moved", "Moved (same name, new path)"),
                     ("replaced", "Replaced (same path, new name)"),
                     ("attribute_changes", "Attribute changes (groups, clone-depth, linkfile, ...)"),
                     ("common", "Common projects")):
        L.append(f"| {label} | {s[k]:,} |")
    if commits:
        projs = commits["projects"].values()
        ok = [c for c in projs if "error" not in c]
        L.append(f"| Common projects with new commits | {sum(1 for c in ok if c['new_commits']):,} |")
        L.append(f"| New commits (sum, capped at {commits['cap_per_direction']:,}/project) | "
                 f"{sum(c['new_commits'] for c in ok):,} |")
        L.append(f"| Old-only commits (not ancestors of new) | {sum(c['old_only_commits'] for c in ok):,} |")
        L.append(f"| **Gap commits** (old-only, no matching Change-Id/subject in new) | "
                 f"**{sum(len(c['gap_commits']) for c in ok):,}** in "
                 f"{sum(1 for c in ok if c['gap_commits']):,} projects |")
        L.append(f"| Projects with errors | {len(projs) - len(ok):,} |")
        L.append(f"| Skipped (ignore globs) | {len(commits['skipped']):,} |")
    L.append("")

    # Area rollup
    areas: dict[str, list[int]] = {}
    for x in diff["added"]:
        areas.setdefault(area_of(x["path"]), [0, 0])[0] += 1
    for x in diff["removed"]:
        areas.setdefault(area_of(x["path"]), [0, 0])[1] += 1
    if areas:
        L.append("## Added / removed by area\n")
        L.append("| Area | Added | Removed |\n|---|---|---|")
        for k, (ad, rm) in sorted(areas.items(), key=lambda kv: -(kv[1][0] + kv[1][1])):
            L.append(f"| `{k}` | {ad} | {rm} |")
        L.append("")

    def table(title, rows, cols, fmt):
        if not rows:
            return
        L.append(f"## {title} ({len(rows)})\n")
        L.append("| " + " | ".join(cols) + " |\n|" + "---|" * len(cols))
        for r in rows:
            L.append("| " + " | ".join(fmt(r)) + " |")
        L.append("")

    table("Added projects", diff["added"], ["Path", "Name", "Groups"],
          lambda x: [f"`{x['path']}`", f"`{x['name']}`", md_escape(", ".join(x["groups"]))])
    table("Removed projects", diff["removed"], ["Path", "Name", "Groups"],
          lambda x: [f"`{x['path']}`", f"`{x['name']}`", md_escape(", ".join(x["groups"]))])
    table("Moved projects", diff["moved"], ["Name", "Old path", "New path"],
          lambda x: [f"`{x['name']}`", f"`{x['old_path']}`", f"`{x['new_path']}`"])
    table("Replaced projects", diff["replaced"], ["Path", "Old name", "New name"],
          lambda x: [f"`{x['path']}`", f"`{x['old_name']}`", f"`{x['new_name']}`"])

    def fmt_changes(ch):
        parts = []
        for k, v in ch.items():
            if "old" in v:
                parts.append(f"{k}: `{v['old'] or '∅'}` → `{v['new'] or '∅'}`")
            else:
                bits = [f"+{x}" for x in v["added"]] + [f"-{x}" for x in v["removed"]]
                parts.append(f"{k}: " + ", ".join(f"`{b}`" for b in bits))
        return md_escape("; ".join(parts))
    table("Attribute changes", diff["attribute_changes"], ["Path", "Changes"],
          lambda x: [f"`{x['path']}`", fmt_changes(x["changes"])])

    if commits:
        ok = {p: c for p, c in commits["projects"].items() if "error" not in c}
        top = sorted(ok.items(), key=lambda kv: -kv[1]["new_commits"])[:50]
        top = [(p, c) for p, c in top if c["new_commits"]]
        table("Top 50 projects by new commits", top, ["Path", "New commits", "Old-only", "Gap"],
              lambda pc: [f"`{pc[0]}`",
                          f"{pc[1]['new_commits']:,}{'+' if pc[1]['new_truncated'] else ''}",
                          f"{pc[1]['old_only_commits']:,}", f"{len(pc[1]['gap_commits']):,}"])
        gaps = sorted(((p, c) for p, c in ok.items() if c["gap_commits"]),
                      key=lambda kv: -len(kv[1]["gap_commits"]))
        if gaps:
            L.append(f"## Gap commits by project ({len(gaps)} projects)\n")
            L.append("Commits reachable from the OLD revision but not the NEW one, with no commit "
                     "in the new range carrying the same `Change-Id` or subject. These are "
                     "candidates to port forward (or confirm intentionally dropped). Full list "
                     "in `commits.json` / `gaps.csv`.\n")
            L.append("| Path | Gap commits | Match pool truncated |\n|---|---|---|")
            for p, c in gaps:
                L.append(f"| `{p}` | {len(c['gap_commits']):,} | "
                         f"{'yes' if c['gap_match_pool_truncated'] else ''} |")
            L.append("")
        errs = {p: c["error"] for p, c in commits["projects"].items() if "error" in c}
        table("Projects with errors", list(errs.items()), ["Path", "Error"],
              lambda pe: [f"`{pe[0]}`", md_escape(pe[1])])
        with open(out / "gaps.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["path", "project", "commit", "change_id", "author", "time", "subject"])
            for p, c in gaps:
                for g in c["gap_commits"]:
                    w.writerow([p, c["name"], g["commit"], g["change_id"], g["author"],
                                g["time"], g["subject"]])
    (out / "report.md").write_text("\n".join(L) + "\n")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def safe_name(ref: str) -> str:
    return ref.replace("refs/tags/", "").replace("refs/heads/", "").replace("/", "_")


def get_manifest(g: Gitiles, spec: str, save_dir: Path | None) -> Manifest:
    """spec is a local XML path or a platform/manifest tag/branch."""
    p = Path(spec)
    if p.suffix == ".xml" and p.exists():
        return load_manifest_file(p)
    text, m = fetch_manifest(g, spec)
    if save_dir:
        save_dir.mkdir(parents=True, exist_ok=True)
        (save_dir / f"{safe_name(spec)}.xml").write_text(text)
    return m


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gitiles", default=DEFAULT_GITILES)
    ap.add_argument("--cache-dir", default=".cache", help="HTTP cache for immutable (tag) URLs")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("fetch", help="download a manifest")
    f.add_argument("ref")
    f.add_argument("--out-dir", default="manifests")

    for name in ("diff",):
        s = sub.add_parser(name, help="compare two manifests")
        s.add_argument("old", help="tag/branch of platform/manifest, or path to a .xml")
        s.add_argument("new")
        s.add_argument("--out", help="output dir (default reports/<old>-to-<new>)")
        s.add_argument("--manifest-dir", default="manifests")
        s.add_argument("--commits", action="store_true", help="also compute per-project commit delta")
        s.add_argument("--jobs", type=int, default=8)
        s.add_argument("--cap", type=int, default=20000,
                       help="max commits fetched per project per direction (0 = unlimited)")
        s.add_argument("--match-cap", type=int, default=60000,
                       help="max new-side commits fetched to match gap Change-Ids")
        s.add_argument("--ignore-glob", action="append", default=None,
                       help=f"skip paths for commit delta (default: {DEFAULT_IGNORE})")
        s.add_argument("--only", action="append", help="restrict commit delta to path globs")

    args = ap.parse_args(argv)
    g = Gitiles(args.gitiles, Path(args.cache_dir) if args.cache_dir else None)

    if args.cmd == "fetch":
        text, m = fetch_manifest(g, args.ref)
        out = Path(args.out_dir) / f"{safe_name(args.ref)}.xml"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        print(f"{out}: {len(m.projects)} projects, default revision {m.default_revision}")
        return 0

    a = get_manifest(g, args.old, Path(args.manifest_dir))
    b = get_manifest(g, args.new, Path(args.manifest_dir))
    a.label, b.label = safe_name(Path(args.old).stem if args.old.endswith(".xml") else args.old), \
        safe_name(Path(args.new).stem if args.new.endswith(".xml") else args.new)
    d = diff_manifests(a, b)
    commits = None
    if args.commits:
        commits = commit_delta(g, a, b, d, args.jobs, args.cap, args.match_cap,
                               args.ignore_glob if args.ignore_glob is not None else DEFAULT_IGNORE,
                               args.only)
    out = Path(args.out or f"reports/{a.label}-to-{b.label}")
    write_reports(out, d, commits)
    s = d["summary"]
    print(f"{a.label} ({len(a.projects)}) -> {b.label} ({len(b.projects)}): "
          f"+{s['added']} -{s['removed']} moved {s['moved']} replaced {s['replaced']} "
          f"attr-changed {s['attribute_changes']} -> {out}/report.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
