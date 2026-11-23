# CheckRemoteDirty

A Python utility to verify if locally modified files in a Git repository differ from those deployed on a remote FTP server. This is especially useful when your project doesn't have proper CI/CD set up and your teammates have the all-too-common  habit of not committing their changes before deploying to the remote server. 

By comparing your local hash snapshots with the remote server before deployment, you can avoid accidentally wiping out someone else's hard work — their grave sin of git-slacking notwithstanding.

## Quick Start (30-Second Setup)

### 1. Requirements
- **Python 3.7+**
- **Git** (accessible via command line)
- No external Python libraries needed (uses `argparse`, `hashlib`, `ftplib`, etc.)

### 2. Basic Command
```bash
python CheckRemoteDirty.py --workingDir "C:\my_project" --vsGit "check.json" --ftpConfig "ftp.json" --deployOnClean
```

### 3. Glossary (Jargon Buster)
*   **Dirty Files**: Files in your local folder that have changes not yet committed to Git.
*   **HEAD**: The latest commit in your current Git branch (your "Clean" baseline).
*   **Git Blob**: The actual snapshot of a file stored inside the Git database.
*   **Baseline**: A known "safe" version of a file (e.g., a previous deployment or a specific Git commit).

### 4. Setup Shortcuts (.bat / .sh)
Sample scripts are provided in the repo to save you from typing long commands:
*   `preflight`: Runs a safety check (Remote vs Git).
*   `deploy`: Safety check + backs up remote + uploads local.
*   `postdeploy`: Verified local disk matching remote.

---

## Why This Tool Exists (The Real-World Problem)

You know the scenario: It's 4:45 PM on Friday. You've got a quick CSS fix to push live. But wait, did Sarah deploy her PHP changes this morning without committing? 
If you FTP your local files, will you overwrite her work?

**Without this tool**: You either (a) blindly deploy and hope, (b) spend 20 minutes manually diffing files, or (c) give up and leave it for Monday.

**With this tool**: Run one command, get a clear "SAFE" or "CONFLICT" status in seconds.

*Hold the pitchforks, o CI/CD crusaders! I know proper deployment pipelines solve this. But alas, not every project gets the red-carpet DevOps treatment.*

## Technical Overview: The Two-Phase Safety Check

To prevent accidental deployments of unfinalized work or merge patches, `CheckRemoteDirty` enforces a two-stage verification process:

### Phase 1: Local Integrity Check (Pre-FTP)
Before connecting to the server, the script compares your **Local Disk Files** against the **Git source of truth** (`HEAD`).

**Why?** To ensure you aren't about to deploy a "messy" file that contains half-finished merge conflicts or uncommitted debug code without realizing it.

| Local vs Git | Status | Prompt |
| :--- | :--- | :--- |
| **Match** | `Clean` | Proceed automatically. |
| **Mismatch** | `LOCAL MISMATCH` | **Decision required**: Use Local, Use Git (Temp), or Abort. |

> **Note on [G]it Version (Temp)**: The script fetches the "clean" file from Git into a temporary folder for deployment. No dirty local working directory files were harmed in this process.

### Phase 2: Remote Comparison (Local/Git vs Remote)
Once the local goal is set, the script connects to FTP and compares your **Goal** against the **Remote File**.

#### Visual Example Output:
```text
File                                     | Status          | Details
-----------------------------------------------------------------------------------------------
index.php                                | MATCH GOAL      | [L: 2026-02-09 = R: 2026-02-09]
config/db.php                            | MATCH BASELINE  | (Safe, matches baseline/commit)
pemohon/ajax_search.php                  | DIFF HASH       | !! CONFLICT: Unknown remote change
```

| Status | Meaning | Action |
| :--- | :--- | :--- |
| **`MATCH GOAL`** | Remote already matches your update. | Skip (already synced). |
| **`MATCH BASELINE`** | Remote matches an old known version. | Safe to overwrite. |
| **`DIFF HASH`** | Remote has unknown changes. | **Conflict Prompt**. |

#### Conflict Resolution Options:
When a **`DIFF HASH`** is encountered during deployment, you can choose:
1.  **`[r]` replace**: Overwrites the remote file with your chosen version.
2.  **`[ra]` replace all**: Automatically applies "replace" to all remaining conflicts.
3.  **`[k]` keep**: Skips deployment for this file and **immediately downloads a backup** of the remote version to the `backups/` folder (plus a `.meta.json` sidecar — see below).
4.  **`[l]` list**: Skips all deployments but downloads backups (and sidecars) for **all** remaining conflicting files.
5.  **`[Enter]` / abort**: Cancels the entire process immediately.

#### Conflict Handoff: the `.meta.json` Sidecar

Downloading the remote backup tells you *that* a file diverged, but not *how* to reconcile it. So alongside every `<file>.<timestamp>.conflict_bk`, `CheckRemoteDirty` writes a `<file>.<timestamp>.conflict_bk.meta.json` — an accountable record of the conflict, so resolving it later doesn't mean re-deriving the history by hand:

```json
{
  "schema": "crd-conflict-meta/1",
  "rel_path": "config/db.php",
  "conflict_backup": "db.php.20260210_030405.conflict_bk",
  "detected_at": "2026-02-10T03:04:05",
  "remote_mtime": "2026-02-09 22:10:00",
  "hashes": { "local": "…", "git": "…", "remote": "…", "goal": "…" },
  "baseline": {
    "merge_base_ref": "<commit to use as the 3-way merge base, if known>",
    "git_baseline_ref": "<--gitBaselineHash, if passed>",
    "last_deploy_commit": "<commit recorded at this file's previous deploy>",
    "last_deploy_hash": "…"
  },
  "merge_hint": "3-way: git show <ref>:<path> > base; git merge-file <local> base <conflict_bk>."
}
```

**Why the base matters.** A two-way diff (local vs the remote backup) can't tell whether a line is a *local addition* or a *remote deletion* — you have to reconstruct that from history. If `merge_base_ref` is known you have the common ancestor, and a real **3-way merge** resolves every one-sided change automatically, leaving only the lines *both* sides changed for a human:

```bash
git show <merge_base_ref>:<rel_path> > base
git merge-file <local_working_file> base <the .conflict_bk>   # clean, or <<<<<<< markers where both changed
```

**Where the base comes from** (priority order): `--gitBaselineHash` if you pass it, else `deployed_commit` — which `CheckRemoteDirty` now records in the hash manifest's `my_remote` on every successful deploy, so each file remembers the commit it was last deployed from. If neither is available, `merge_base_ref` is `null` and you fall back to a two-way reconciliation.

> The sidecar is **additive and best-effort**: it never blocks a deploy, and its `.meta.json` name can't be mistaken for a `.conflict_bk`. Tooling that only reads `.conflict_bk` files is unaffected, and older hash manifests (without `deployed_commit`) still load — the new fields simply read as `null`.

---

### Advanced Argument Interactions

You can mix and match these arguments to control *Scope* (What to check), *Standard Reference* (Phase 1 Benchmark), and *Extra Safety* (Phase 2 Baselines).

| Scenario | Scope (List of Files) | Standard Hash (Ref A) | Additional Baselines (Ref B) | Default Payload |
| :--- | :--- | :--- | :--- | :--- |
| **Default** (Local Sync) | `git status` (Local Dirty) | `HEAD` | history (`my_remote`) | Local Disk File |
| **Deploy Commit** | Changed in `CommitHash` | `CommitHash` | `CommitHash` + history | Local Disk File |
| **Sync Check** | `git status` (Local Dirty) | `HEAD` | `Baseline` + history | Local Disk File |
| **Full Safety Audit** | Changed in `ListHash` | `CommitHash` | `Baseline` + history | Local Disk File |

**Terminology Clarification**:
*   **Standard Hash (Ref A)**: The "Source of Truth" (clean version). If local disk differs from this, Phase 1 flags a mismatch.
*   **Safety Baselines (Ref B)**: Known safe states for the remote server. If the remote file matches *any* of these, it's considered unmodified/outdated and safe to overwrite. By default, the `Standard Hash` is always included as a baseline.
*   **Default Payload**: The script always defaults to uploading your **Local Disk File**. You can switch to the **Git Blob** during the Phase 1 decision prompt.

---


## Configuration

### FTP Configuration (`ftp.json`)

Create a JSON file with your FTP credentials. You can use `sample_ftp_config.json` as a base.

```json
{
    "host": "ftp.example.com",
    "user": "your_username",
    "password": "your_password",
    "port": 21,
    "remote_root": "/public_html/"
}
```

> [!WARNING]
> **Security Risk**: Storing your FTP password in plaintext is dangerous.
> 1.  **NEVER** commit your FTP config file to Git.
> 2.  **ALWAYS** add `*config.json` (or your specific filename) to your `.gitignore`.
> 3.  Ensure your config files have restricted local permissions.

---

## Troubleshooting & FAQ

### Common Errors
| Message | Meaning | Fix |
| :--- | :--- | :--- |
| `FTP Error: 530 Login incorrect` | Wrong username or password. | Double check your `ftp.json`. |
| `FTP Error: 550 No such file` | The remote path provided doesn't exist. | Check `remote_root` in your config. |
| `Git not found` | The `git` command isn't in your system PATH. | Install Git or add it to PATH. |
| `UnboundLocalError` | A technical bug in the script. | Report the issue or check if variable initialization is missing. |
| `SSL: BAD_LENGTH` / `WinError 10054` mid-upload | The FTP server dropped the connection; a large deploy stops part-way. | Re-run, or use `crd_deploy_loop.py` (below) to repeat until every file matches. |

### FAQ
**Q: Does this script change my local files?**
A: **No.** Even when using the "Git Version (Temp)" option, the script only writes to a temporary `backups/` folder. Your local working directory is never modified.

**Q: Can I use this for non-Git projects?**
A: No, the core logic relies on Git HEAD as a source of truth.

**Q: Why does the script say DIFF SIZE when the files look identical?**
A: Likely a line-ending mismatch (Windows CRLF vs Linux LF). Use the included `diff_normalized.py` for a more accurate comparison.

---

## Complete Argument Reference

### Scope & Mode Flags
*   `--workingDir <path>`: **Required**. Path to your local Git repo.
*   `--vsGit <file>`: Use Git HEAD/commit as the source of truth (Safety Check).
*   `--updateHashFile <file>`: Use Local Working Directory as source of truth (Verification).
*   `--vsHashFile <file>`: Use a previously saved JSON snapshot (Audit).

### Advanced Options
*   `--ftpConfig <file>`: Path to your FTP JSON config.
*   `--gitCommitHash <hash>`: Use a specific commit version instead of `HEAD`.
*   `--vsGitListHash <A..B>`: Derive the file list from a git range instead of the current dirty/`HEAD` state - the only mode that also detects deletions (see below).
*   `--gitBaselineHash <hash>`: Define a specific "expected" (i.e. safe to be overwritten) remote state.
*   `--deployOnClean`: Prompts to upload local changes if the remote is "safe."
*   `--exclude <glob>` (repeatable): Add extra `fnmatch` exclusion patterns on top of CRD's always-enforced default exclusions (`.agent/*`, `.agents/*`, `.beads/*`, `.ralph-tui/*`, `tasks/*`, `.githooks/*`, `.github/*`, `.crdignore`, `.crd-trash/*`, `dev/*`, `tests/*`, `*/tests/*`, `scratch/*`, `*.test.php`, `*.test.js`) and repo `.crdignore` rules across `--vsGit`, `--vsHashFile`, and `--updateHashFile`.
*   `--include <path-pattern>` (repeatable): Bypass an enforced exclusion only for specifically listed paths or concrete subdirectory patterns (e.g. `dev/migrations/*.sql`). Also supported via `!pattern` lines in `.crdignore`. Catch-all wildcards (like `*`, `*.php`, `dev/`, or `dev/*`) are rejected.
*   **Built-in default include:** `dev/db/migrations/*.sql` (primary and `audit-trails/` DB migrations) always bypasses the `dev/*` exclusion, because the live migration runner reads them from the server. Any path containing `tracker` (separate tracker-DB audit/replay records) is omitted from this bypass and stays excluded.
*   **`--checkSizeOnly`**: Faster, size-only comparison (warning: inaccurate across platforms).

---

## Deletion Support: quarantine, restore, purge

CRD used to have no concept of deletions at all - a file removed from git just
silently stayed live on the server forever, or showed up as a confusing,
unresolvable conflict. That's fixed, deliberately conservatively: **nothing
is ever deleted outright.** See `docs/deletion-support-proposal.md` for the
full design reasoning; the short version:

> **Setup requirement — add an explicit deny rule for `.crd-trash/` to your
> project's own web-server config before your first `--pruneDeleted` run.**
> Don't assume it's unreachable by default: whether a freshly-created
> directory at the docroot ends up 403/blocked or actually servable depends
> on host-specific rewrite-rule interactions and directory-listing defaults
> that are easy to get wrong and easy to never notice you got wrong (see the
> widgetco incident this was caught on — a directory that only "happened"
> to be blocked, not deliberately). Apache example, same pattern as any
> other deny-listed path:
> ```apache
> RewriteRule ^\.crd-trash/ - [F,L]
> ```
> nginx: a `location ^~ /.crd-trash/ { deny all; }` block. IIS: a
> `web.config` `<authorization>` deny rule scoped to that path. If the
> project mirrors its `.htaccess` into a separate WHM/hosting-panel
> `hardening.conf` or similar, update that too — CRD can't do this for you,
> since it only ever touches files inside the git-tracked project.

1. **Detection is always on, action is always opt-in.** When you run with
   `--vsGitListHash <A..B>` (or `--gitCommitHash`), any path git shows as
   removed between those two points is reported - printed plainly, every
   time, with no flag needed. Nothing happens to it on the remote unless you
   also pass `--pruneDeleted`.
2. **`--pruneDeleted` soft-deletes, never hard-deletes.** Confirmed
   candidates (paths git says are gone *and* still present on the remote)
   are listed, and you have to type back the exact count to proceed - a
   stricter confirmation than the ordinary upload prompt, on purpose. What
   actually happens is an **atomic FTP rename** into
   `<remote_root>/.crd-trash/<timestamp>/<original/path>` - the file never
   stops existing on the server, it just moves. Deny-list a small set of
   paths this will never touch regardless of what git says (`.htaccess`,
   `web.config`, `.env`, anything already under `.crd-trash/`, any path that
   normalizes outside the project root).
3. **`--restoreFromTrash <pattern>` undoes it.** Matches quarantined entries
   by their original path (glob or plain substring), newest batch first,
   and moves the chosen one back via the same atomic rename.
4. **`--purgeTrash --olderThanDays N [--yes]` is the only genuinely
   permanent step**, and it's a separate command on its own retention
   window. Without `--yes` it's a dry-run listing of what *would* be
   purged - nothing is ever removed by accident on this path.

Every quarantine/restore/purge action is appended to
`<CRD_ROOT>/backups/<project>/.trash-log.jsonl` (one JSON line per action) -
the delete-side equivalent of the `.conflict_bk` naming convention that
already records overwrite history.

```bash
# See what git deleted between the last deploy and now (no flag needed for this part)
python CheckRemoteDirty.py --workingDir <dir> --vsGit <hashfile> --ftpConfig <cfg> --vsGitListHash "<deployedTag>..HEAD"

# Also quarantine those paths on the remote
python CheckRemoteDirty.py --workingDir <dir> --vsGit <hashfile> --ftpConfig <cfg> --vsGitListHash "<deployedTag>..HEAD" --pruneDeleted

# Bring one back
python CheckRemoteDirty.py --workingDir <dir> --ftpConfig <cfg> --restoreFromTrash "some/file.php"

# Preview, then actually purge anything quarantined 30+ days ago
python CheckRemoteDirty.py --workingDir <dir> --ftpConfig <cfg> --purgeTrash --olderThanDays 30
python CheckRemoteDirty.py --workingDir <dir> --ftpConfig <cfg> --purgeTrash --olderThanDays 30 --yes
```

---

## Deploying a big change over a flaky FTP link: `crd_deploy_loop.py`

Some hosts drop the FTP connection after a handful of files (`SSL: BAD_LENGTH`, `WinError 10054`) and then refuse new logins for a while, so one `--deployOnClean` run uploads only part of a large deploy. Every re-run uploads only what is not yet at the target version, so repeating converges. `.claude/skills/crd-deploy-workflow/scripts/crd_deploy_loop.py` automates that loop for any project that has a `<project>_workflow.json` (see `assets/sample_workflow_config.json`):

```bash
# preflight only, uploads nothing
python .claude/skills/crd-deploy-workflow/scripts/crd_deploy_loop.py --project myproject --goal <commit-ish> --status
# deploy, then record the result (local tag moved forward, mirror fast-forwarded) and remove the temporary checkout
python .claude/skills/crd-deploy-workflow/scripts/crd_deploy_loop.py --project myproject --goal <commit-ish> --move-tag --cleanup
```

What it adds over repeating the command by hand:

* **Pinned goal.** `--goal` is resolved once to a full commit hash, so a branch that moves mid-run (someone merging) cannot change what is uploaded.
* **Dedicated clean checkout.** Files are uploaded from a detached worktree of exactly that commit, never from a working directory that may hold other work.
* **No blind overwrites.** A server file that differs from both the old and the new version stops the run, unless it is provably a truncated upload (empty, or a strict prefix of the new file) left by a dropped connection.
* **Adaptive wait.** The wait between passes starts at 1 second and doubles (up to a ceiling, default 60 seconds) only while passes upload nothing, resetting as soon as a pass makes progress. Base: `--delay N`, else env `CRD_LOOP_DELAY`, else `loopDelaySeconds` in the workflow config. Ceiling: `--max-delay N`, else env `CRD_LOOP_MAX_DELAY`, else `loopMaxDelaySeconds`.
* **Non-runtime files skipped.** `loopExcludePatterns` in the workflow config (default `dev/tests/*`, `tests/*`) plus the project's `excludePatterns`.
* **Stops when stuck.** It gives up after several passes without progress (`--stall`, default 8); wait and re-run.

It never runs database migrations and never pushes anything.

---

## Appendix: `diff_normalized.py`

A standalone utility included in this repo to compare two files (or a file vs git) while **ignoring line endings (`\r\n` vs `\n`)**. This is useful for verifying `DIFF SIZE` warnings.

**Usage**:
```bash
python diff_normalized.py file_a.php::file_a_v2.php [file_b.php::file_b_v2.php | ...]
python diff_normalized.py file.php --vsGit HEAD
```


