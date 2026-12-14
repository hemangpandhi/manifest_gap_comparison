# manifest_gap_comparison

Compare two AOSP `repo` manifests and find the gap between releases: which projects were
added, removed, moved or re-grouped, how many commits each common project gained, and
which commits on the **old** side never made it into the **new** side.

The comparison needs no local AOSP checkout. Manifests come from `platform/manifest` on
[android.googlesource.com](https://android.googlesource.com/platform/manifest), and commit
deltas come from the Gitiles log API. The tool uses only the Python 3.8+ standard library.

It complements the `manifest-snapshots/` tooling in
[aosp-internal-book](https://github.com/aospbooks/aosp-internal-book). That tooling diffs
`repo manifest -r` snapshots of branch heads (`android17-release` → `android17-qpr2-release`)
and needs a synced tree. This tool diffs exact release tags straight from the server, so it
also works across branches that you don't have synced, such as the Automotive LTS line.

## Included reports

| Comparison | Report |
|---|---|
| Android 17 r1 → r2 (`android-17.0.0_r1` → `android-17.0.0_r2`) | [`reports/android-17.0.0_r1-to-android-17.0.0_r2/report.md`](reports/android-17.0.0_r1-to-android-17.0.0_r2/report.md) |
| Android 14 Automotive LTS 7 → Android 17 r1 (`android-automotiveos-14.0.0_lts7` → `android-17.0.0_r1`) | [`reports/android-automotiveos-14.0.0_lts7-to-android-17.0.0_r1/report.md`](reports/android-automotiveos-14.0.0_lts7-to-android-17.0.0_r1/report.md) |

Each report directory contains:

| File | Contents |
|---|---|
| `report.md` | Summary, added/removed projects by area, moved/replaced projects, attribute changes, top projects by new commits, gap commits by project |
| `projects.csv` | One row per project: status, paths, area, new / old-only / gap commit counts |
| `gaps.csv` | Every gap commit (project, SHA, Change-Id, author, time, subject) |
| `diff.json` / `commits.json` | Machine-readable output |

The exact manifests used are saved in `manifests/`.

## Usage

```bash
# Project-level diff only (a few seconds)
python3 manifest_gap.py diff android-17.0.0_r1 android-17.0.0_r2

# Add per-project commit deltas and the gap analysis (minutes; results cached in .cache/)
python3 manifest_gap.py diff android-automotiveos-14.0.0_lts7 android-17.0.0_r1 --commits

# Only some paths
python3 manifest_gap.py diff android-automotiveos-14.0.0_lts7 android-17.0.0_r1 --commits \
    --only 'packages/services/Car*' --only 'hardware/interfaces'

# Compare local manifest files (e.g. your vendor manifest), with <include> support
python3 manifest_gap.py diff old/default.xml new/default.xml

# Just download a manifest
python3 manifest_gap.py fetch android-automotiveos-14.0.0_lts7
```

`old` / `new` accept a `platform/manifest` tag (`android-17.0.0_r1`), a branch
(`android-automotiveos-14.0.0_lts7`, which exists only as a branch upstream), a full
`refs/...` name, or a path to a local `.xml` file.

| Option | Default | Meaning |
|---|---|---|
| `--commits` | off | Compute commit deltas and gaps |
| `--jobs N` | 8 | Concurrent Gitiles requests |
| `--cap N` | 20000 | Maximum commits fetched per project per direction (`0` = unlimited); a `+` in the report marks a capped count |
| `--match-cap N` | 60000 | Maximum new-side commits fetched when matching gap Change-Ids |
| `--ignore-glob G` | `prebuilts/*`, `*/prebuilts/*`, `toolchain/*` | Paths skipped in the commit delta |
| `--only G` | — | Restrict the commit delta to these path globs |
| `--gitiles URL` | `https://android.googlesource.com` | Use a different Gitiles host, such as an internal mirror |

## How the diff works

**Project level.** Projects are keyed by checkout path.

* **Added** / **removed**: the path exists on only one side, and no project with the same name exists elsewhere.
* **Moved**: the project name is the same but the path changed.
* **Replaced**: the path is the same but the project name changed.
* **Attribute changes**: differences in `groups`, `clone-depth`, `remote`, `upstream`, `linkfile` or `copyfile`.
* `remove-project`, `extend-project` and `include` are applied before the diff.

**Commit level.** For each common project, the tool reads two ranges:

* `old..new`: **new commits**, the commits that are in the new release and not in the old one.
* `new..old`: **old-only commits**, the commits that are reachable from the old release but not from the new one.

Across branches, most old-only commits are cherry-picks: the same change landed on both
branches with different SHAs. An old-only commit counts as a **gap commit** only when no
new-side commit has the same `Change-Id` or subject. Gap commits are the candidates to port
forward, or to confirm as intentionally dropped.

### Caveats

* Matching by Change-Id or subject is a heuristic. A change that was squashed, reworded, or
  reimplemented upstream still shows up as a gap. A **Match pool truncated** mark means the
  project had more new commits than `--match-cap`, so some reported gaps may be false positives.
* Gitiles may rate-limit large runs. Failures are retried with backoff, and any project
  that still fails is listed under **Projects with errors**. Re-running reuses `.cache/`.
* Removed projects in a cross-version comparison are often moved into a different
  repository or delivered as prebuilts rather than deleted outright. Check before
  treating one as a gap.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
