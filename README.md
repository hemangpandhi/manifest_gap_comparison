# manifest_gap_comparison

Compare any two Android `repo` manifests and find the gap between them:

* which projects were added, removed, moved, replaced or re-grouped;
* how many commits each common project gained;
* which commits on the **old** side never reached the **new** side. These are the *gap
  commits*: the fixes you lose by moving, for example, from Android 14 Automotive LTS 7
  to Android 17.

It runs as a **web service** (UI and JSON API, planned for `gap.aospstack.com` /
`compare.aospstack.com`, see [DEPLOY.md](DEPLOY.md)) and as a **command-line tool**. Neither
needs a local AOSP checkout. Manifests come from Gitiles, from a URL or from an upload, and
commit data comes from each project's Gitiles host. That can be AOSP's
`android.googlesource.com` or your own private Gerrit/Gitiles. The tool uses only the
Python 3.8+ standard library.

## Included reports

| Comparison | Report |
|---|---|
| Android 17 r1 → r2 (`android-17.0.0_r1` → `android-17.0.0_r2`) | [`reports/android-17.0.0_r1-to-android-17.0.0_r2/report.md`](reports/android-17.0.0_r1-to-android-17.0.0_r2/report.md) |
| Android 14 Automotive LTS 7 → Android 17 r1 (`android-automotiveos-14.0.0_lts7` → `android-17.0.0_r1`) | [`reports/android-automotiveos-14.0.0_lts7-to-android-17.0.0_r1/report.md`](reports/android-automotiveos-14.0.0_lts7-to-android-17.0.0_r1/report.md) |

Each report directory contains:

| File | Contents |
|---|---|
| `report.html` | **Interactive report** (open it in a browser, works offline): plain-language summary, "where the missing changes are" chart by area, a project-by-project explorer of missing commits with search, Gitiles links, copy-SHAs for cherry-picking and per-project CSV, plus project and manifest tabs. The web service shows the same page. |
| `report.md` | The same content as Markdown, for GitHub and code review |
| `projects.csv` | One row per project: status, paths, area, new / old-only / gap commit counts |
| `gaps.csv` | Every gap commit (project, SHA, Change-Id, author, time, automation flag, subject) |
| `diff.json` / `commits.json` | Machine-readable output |

The exact manifests used are saved in `manifests/`.

## Web service

```bash
python3 server.py                       # http://localhost:8000
# or
docker compose up -d --build            # http://<server>/
```

On the page you pick an old and a new manifest. Each can be:

* a **tag or branch** of a manifest repository, with autocomplete. The default is AOSP's
  `platform/manifest`; any configured host, project and manifest file also works;
* a **URL**: a Gitiles file URL or any raw XML URL;
* an **uploaded or pasted XML** file, such as your vendor/BSP manifest. Use a flattened
  manifest, for example from `repo manifest -r`.

Comparisons run in a background queue with a live progress bar and time estimate. Each
result has a stable link at `/r/<id>`. The report opens with a plain-language verdict and a
chart showing which source areas the missing changes are in, followed by a two-pane explorer:
projects on the left, that project's missing commits on the right. Each commit links to
Gitiles, and you can search, include release automation, copy SHAs (oldest first, ready for
`git cherry-pick`) and export CSV. Deep links such as `/r/<id>#gaps=frameworks/base` open
straight to one project. Identical
requests on the same day reuse the earlier result.

The API is documented at `/api`. A minimal request:

```bash
curl -s -X POST http://gap.aospstack.com/api/compare -H 'Content-Type: application/json' -d '{
  "old": {"type": "ref", "ref": "android-automotiveos-14.0.0_lts7"},
  "new": {"type": "ref", "ref": "android-17.0.0_r1"},
  "commits": true
}'
```

Deployment, DNS, HTTPS and private Gerrit credentials are covered in [DEPLOY.md](DEPLOY.md).

## Command line

```bash
# Project-level diff only (seconds)
python3 manifest_gap.py diff android-17.0.0_r1 android-17.0.0_r2

# Add commit deltas and gap analysis (minutes; cached in .cache/)
python3 manifest_gap.py diff android-automotiveos-14.0.0_lts7 android-17.0.0_r1 --commits

# Only some paths
python3 manifest_gap.py diff android-automotiveos-14.0.0_lts7 android-17.0.0_r1 --commits \
    --only 'packages/services/Car*' --only 'hardware/interfaces'

# Gitiles file URL, raw URL or local file on either side
python3 manifest_gap.py diff vendor/default.xml \
    https://android.googlesource.com/platform/manifest/+/refs/tags/android-17.0.0_r2/default.xml

# A manifest repository on a private host configured in hosts.json
python3 manifest_gap.py --config hosts.json --host corp --manifest-project vendor/manifest \
    --manifest-file aaos.xml diff release-1.0 release-2.0 --commits
```

| Option | Default | Meaning |
|---|---|---|
| `--config FILE` | `hosts.json` | Private Gerrit/Gitiles hosts (see `hosts.example.json` and [DEPLOY.md](DEPLOY.md#4-private-gerrit--gitiles)) |
| `--host NAME` / `--manifest-project` / `--manifest-file` | `aosp` / `platform/manifest` / `default.xml` | Where tag and branch specs are looked up |
| `--remote-base URL` | — | URL that relative `<remote fetch="..">` values resolve against, for raw or local XML. Defaults to AOSP's manifest URL. |
| `--commits` | off | Compute commit deltas and gaps |
| `--jobs N` | 8 | Concurrent projects |
| `--cap N` | 20000 | Maximum commits counted per project per direction (`0` = unlimited); a `+` in the report marks a capped count |
| `--match-cap N` | 60000 | Maximum new-side commits fetched when matching gap Change-Ids |
| `--ignore-glob G` | `prebuilts/*`, `*/prebuilts/*`, `toolchain/*` | Paths skipped in the commit delta |
| `--only G` | — | Restrict the commit delta to these path globs |

## How the diff works

**Project level.** Projects are keyed by checkout path, after `include`, `remove-project`
and `extend-project` have been applied.

* **Added** / **removed**: the path exists on only one side.
* **Moved**: the project name is the same but the path changed.
* **Replaced**: the path is the same but the project name changed.
* **Attribute changes**: differences in `groups`, `clone-depth`, `remote`, `upstream`, `linkfile` or `copyfile`.

**Commit level.** Each project's clone URL is resolved from its `<remote fetch>` and mapped
to a Gitiles host. The tool then reads two ranges:

* `old..new`: **new commits**, the commits that are in the new release and not in the old one.
* `new..old`: **old-only commits**, the commits that are reachable from the old release but not from the new one.

Most old-only commits are cherry-picks: the same change landed on both lines with
different SHAs. An old-only commit counts as a **gap commit** only when no new-side commit
has the same `Change-Id` or subject.

Gap commits are then split into **release automation** and **actionable**. Release
automation means version bumps, `[coastguard skipped]` and `Merge …` bookkeeping, and
commits authored by Google's build bots. Everything else is actionable. Reports and the UI
lead with actionable gaps; `gaps.csv` lists all of them with an `automation` column.

### Caveats

* Matching by Change-Id or subject is a heuristic. A change that was squashed, reworded, or
  reimplemented upstream still shows up as a gap. A **Match pool truncated** mark means the
  project had more new commits than `--match-cap`, so some reported gaps may be false positives.
* googlesource rate-limits large runs. The client caps its request rate, honours
  `Retry-After` on HTTP 429, and retries with backoff. Any project that still fails is
  listed under **Projects with errors**, and re-running fills the gaps from cache.
* Removed projects in a cross-version comparison are often merged into another repository
  or delivered as prebuilts rather than deleted outright. Check before treating one as a gap.
* The `manifest-snapshots/` tooling in
  [aosp-internal-book](https://github.com/aospbooks/aosp-internal-book) diffs
  `repo manifest -r` branch-head snapshots (`android17-release` → `android17-qpr2-release`)
  from a synced tree. This tool diffs exact release tags directly from the server, which is
  why the project counts match while commit counts differ slightly.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
