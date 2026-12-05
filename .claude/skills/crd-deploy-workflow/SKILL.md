---
name: crd-deploy-workflow
description: >-
  Reconcile a CRD-managed FTP server with Git, classify stale historical copies
  separately from unknown server edits, resolve conflicts, deploy, and update the
  local deployed tag and mirror. Use for deploy requests, server drift/orphan
  reconciliation, CRD preflight checks, and deployed-tag maintenance. Not for
  projects without CRD configuration or isolated backup merges.
---

# CRD deploy workflow

This skill orchestrates an eight-stage pipeline around CheckRemoteDirty (CRD), the
FTP-vs-git safety tool at the core of this whole workflow. CRD itself only
answers "does the local/git state match the live server?" — the stages here
are the human process built around that answer: pull in what the server has
that git doesn't, converge both branches with it *before* shipping anything,
check safety, merge conflicts, deploy, and record what's now live. Expose the
stages as simple actions ("deploy X", "what's pending on X") — the user
shouldn't need to know the eight steps by name to use this.

**Read `merge-from-crd-backup`'s SKILL.md before Stage 5.** This skill calls
into it rather than re-implementing 3-way merge logic — that skill owns the
merge contract (modes, exit codes, report format) and is the authority on it.
Stage 1 also imports that skill's existing exact-history matcher from the
sibling `merge-from-crd-backup/scripts/three_way_merge.py`; keep both skills
installed together. If that lookup fails, the scan retains the file as
unresolved drift and never pull-replaces it.

## Setup: one config file per project

Every project this skill drives needs a small JSON file, `<project>_workflow.json`,
sitting next to that project's other CRD files (its `*_config.json` FTP creds
and `*_dirty_check.json` hash manifest). See `assets/sample_workflow_config.json`
for the template:

```json
{
  "project": "acmeapp",
  "workingDir": "C:\\www\\acmeapp",
  "mirrorBranch": "staging",
  "deployBranch": "staging",
  "deployedTag": "latest-staging-deployed",
  "dirtyCheckFile": "acmeapp_dirty_check.json",
  "ftpConfig": "acmeapp_config.json",
  "stage1StateFile": "acmeapp_stage1_state.json",
  "gitRemote": "origin",
  "excludePatterns": ["cache/*", "*.log", "Thumbs.db"]
}
```

`stage1StateFile` names the small JSON sidecar `scripts/stage1_gate.py` uses to
track Stage 1's daily-scan gate, drift-triggered enforcement window, and
mtime watermark for skipping unchanged-file re-checks (see Stage 1 below). It
lives next to `ftpConfig`/`dirtyCheckFile` under `CRD_ROOT`, same as those. If
omitted, defaults to `<project>_stage1_state.json`. Missing file == fresh
state, so it doesn't need to be created up front.

**`mirrorBranch` and `deployBranch` are two different jobs that happen to be
the same branch in some projects, but not all.**

- `mirrorBranch` is a passive record of "what does the server actually have
  right now" — the branch Stage 1's remote-vs-local scan lands its findings
  on. In some projects (acmeapp) this is also the branch that gets deployed.
  In others (widgetco) it's kept in sync by CRD's own conflict-backup flow
  and by Stage 1, but nothing is ever deployed *from* it — it always already
  mirrors live, so running preflight/deploy against it finds nothing to push.
- `deployBranch` is what Stage 4/6 actually run CRD's preflight and deploy
  against — the branch new work actually lands on (a dev branch, e.g.
  widgetco's `claude`, or a worktree branch feeding into it).

If a project doesn't distinguish the two, set both fields to the same branch
name (as in the example above) — `deployBranch` defaults to `mirrorBranch`
when omitted, so simple setups don't need to think about this at all.
**Check which case you're in before assuming** — `git log --oneline -1
<mirrorBranch>` vs the branch actually being worked on; if they're
consistently identical in history, they're the same branch for this purpose.
If unsure, ask the user rather than guessing: deploying from the wrong branch
either silently deploys nothing (mirror already matches live) or deploys the
wrong commit.

`excludePatterns` is a persistent, project-level list of glob patterns for Stage 1's remote scan to skip outright — server-only housekeeping (logs, cache, thumbnails) that was never meant to be version-controlled. This is on top of whatever `.gitignore` already covers, for the case where `.gitignore` doesn't happen to list something the host generates.

**CRD's actual deploy tool (`CheckRemoteDirty.py`) has its own separate, hardcoded exclusion** baked into `get_files_changed_in_commit()`: any path under `.agent/`, `.agents/`, `.beads/`, `.ralph-tui/`, or `tasks/` is silently dropped from the file list for *both* `--vsGit` and the range-scoped `--vsGitListHash` form — these paths are permanently deploy-exempt (agent-workspace/session bookkeeping, not app content), independent of `excludePatterns`. That's a feature, not a bug: files like `.agents/AGENTS.md` are meant to stay git-versioned forever without ever going out over FTP. It also means Stage 1's proactive scan (a separate script, its own `excludePatterns`) will otherwise flag these paths as "modified" every single run once the live copy inevitably drifts — because it doesn't know about CRD's hardcoded list. Mirror CRD's five prefixes into every project's `excludePatterns` (as globs: `.agents/*`, `.agent/*`, `.beads/*`, `.ralph-tui/*`, `tasks/*`) so Stage 1 stops reporting deliberately-never-deployed drift as if it were a real conflict.

**`CheckRemoteDirty.py` also takes its own `--exclude <pattern>` flag** (repeatable, fnmatch-style glob against the git-relative path), applied on top of the five hardcoded prefixes above. Unlike the hardcoded list, this one *is* driven by `excludePatterns` — pass every pattern from the project's `excludePatterns` as a repeated `--exclude` on **every** Stage 4/6 invocation (both the plain and range-scoped forms below already show this). This is for paths that must stay fully committed to git but should never be FTP-checked or deployed — the canonical case is a `dev/db/migrations/*tracker*.sql`-style pattern for tracker-DB audit/replay migration records (see "Finishing comments" below): they're real, meaningful history that belongs in git forever, just never on the live server. If a project's `excludePatterns` has entries that only make sense for Stage 1's server-scan (housekeeping paths like `cache/*`, `*.log` that would never appear in a git diff range anyway), passing them here too is harmless — a pattern that never matches anything in the file list is a no-op.

`mirrorWorktree` (split-branch projects only): path to a **persistent git
worktree that permanently holds `mirrorBranch` checked out** (create once
with `git worktree add <path> <mirrorBranch>`). Two jobs at once. It's where
Stage 1's pulls and Stage 2's commits actually happen, so the main working
dir never has to leave `deployBranch` at any stage. And it's a checkout
lock: git refuses to check out a branch that's already checked out in
another worktree, so no concurrent session can accidentally land the main
dir on the mirror branch and clobber (or get clobbered by) remote pulls.
Keep it persistent rather than temporary — the lock only protects while the
worktree exists, and re-creating it per run costs a full checkout each time
for no benefit. Note the flip side: while it exists, mirror-branch git
operations (Stage 2 commits, Stage 8's catch-up merge) must run **inside
the worktree** — `git checkout <mirrorBranch>` in the main dir will fail by
design.

If a project's `dirtyCheckFile` doesn't exist yet, or you're correcting an
inconsistently-named leftover from before this skill existed (a typo'd
project name, a one-off dated filename from a manual run, etc.), don't just
point the config at a fresh empty filename. CRD's `--vsGit` mode loads
whatever JSON already exists at that path (`load_json(args.vsGit) or []`) and
carries its per-file records forward rather than starting from a blank slate
— copy the old file's content into the correctly-named one first, point
`dirtyCheckFile` at the new name, and re-run whatever check you were doing so
it picks up the carried-forward state instead of losing it.

If a project the user names has no `<project>_workflow.json` yet, that's not
an error — help them create one. Ask for (or infer from the repo) the working
directory, and the mirror/deploy branch and deployed-tag names — check what
already exists (`git branch -a`, `git tag`, `git log`) before assuming
`staging` / `latest-staging-deployed`; those are just this workflow's common
defaults, not guaranteed, and `mirrorBranch`/`deployBranch` being the same
branch is a per-project fact, not a default to assume either way. The FTP
config and dirty-check filenames should match whatever that project's existing
CRD wrapper scripts (e.g. `<project>_preflight.ps1`) already use — don't
invent new ones if the project already has CRD set up.

**Where CRD itself lives is separately configurable**, so this is portable to
a teammate's machine: resolve it the same way `merge-from-crd-backup` already
does — the `CRD_ROOT` environment variable, falling back to
`C:\www\CheckRemoteDirty` if unset. Repos live under `REPOS_ROOT`
(env var, falling back to `C:\www`) unless a workflow config's `workingDir` is
absolute (it always should be). Don't hardcode either path in anything you
write or run.

## The eight stages

Run these in order for a full deploy ("deploy acmeapp"), gated by a Stage 0
preflight that must resolve clean before Stage 1 starts. A user can also ask
for just one stage — map their words to the stage, run only that, and say so
(Stage 0 still applies whenever the request would touch `workingDir`, i.e.
anything from "pull orphaned files" through "deploy X"; the read-only
"what's pending" check does not need it).

### Stage 0 — Preflight: is the main working dir clean?

Before Stage 1 touches anything, check the actual deploy-branch working tree
(`workingDir` — the main checkout, not `mirrorWorktree`):

```bash
cd <workingDir>
git status --short
```

If clean, proceed to Stage 1.

If dirty, determine provenance before deciding what to do — don't assume the
files are safe to commit, defer, or ignore just because a deploy was
requested:

1. **Check for another Claude Code session already working in this
   directory.** Call the session-management `list_sessions` tool and look
   for an entry whose `cwd` matches `workingDir` (or, for worktree-based
   projects, a worktree under this same repo) with recent activity. A past
   session having once used this `cwd` is normal and not a signal by
   itself — this project's main dir is not worktree-isolated, so plenty of
   unrelated past sessions will list it. What matters is whether one looks
   like the actual author of the *current* uncommitted changes: recent
   `lastActivityAt`, and/or the changed file paths plausibly matching what
   that session's title says it was doing.
2. **If another live session plausibly owns the dirty files:** send it a
   message (`send_message`) asking it to commit its work if done, and to
   signal back — then wait for that signal before proceeding to Stage 1.
   Don't commit someone else's in-flight work on their behalf, and don't
   silently deploy around it: their commit might be exactly what's meant to
   ship this cycle, or might conflict with what Stage 3 is about to fold in.
3. **If the dirty files are this session's own already-completed work**
   (edited earlier in this same conversation, and you consider that work
   done): say so plainly and ask the user directly whether to commit it now
   as part of this deploy. Don't commit unasked — this codebase's standing
   rule is to only commit when the user requests it — and don't silently
   proceed as though it were already committed either.
4. **If the dirty files have no identifiable Claude-session owner at all**
   (no matching session, or the owning session is long stale) — or once
   steps 2/3 resolve without a clear "yes, commit and proceed" answer — stop
   and ask the user to choose:
   - **Deploy committed files only** — proceed with Stages 1-8 as if the
     dirty files don't exist. They won't appear in any commit-range diff, so
     they're simply excluded from this deploy; the working tree stays dirty
     afterward, and say so plainly (it's easy to mistake "deploy succeeded"
     for "everything I see in the tree went out").
   - **Commit the dirty files and deploy them too** — commit on
     `workingDir`'s current branch, then continue; the newly-committed files
     become part of the same deploy range.
   - **Abort** — stop the whole run here, no further stages.

Never silently start Stage 1 against a dirty `workingDir` without one of the
above resolutions — a stray uncommitted edit that quietly rides along into
(or quietly gets excluded from) a live deploy is exactly the kind of
surprise this stage exists to prevent.

### Stage 1 — Reconcile the whole remote tree against the mirror branch

**Always `git fetch <gitRemote>` BEFORE any Stage 1 scan (standing rule, user 2026-11-09), and reconcile teammate commits first.** Teammates push to `origin/<deployBranch>` (and feature branches) and often deploy straight from their own checkout, so the server drifts from our local branches by exactly their commits. Fetching first lets the scan's orphan/modified lists be explained by known commits instead of looking like unknown drift. Sequence: (1) `git fetch origin`; (2) check `git rev-list --count <deployBranch>..origin/<deployBranch>` and the authors; (3) if ahead, merge `origin/<deployBranch>` into `<deployBranch>` in a throwaway worktree (`git worktree add <path> -b merge-origin-<date> <deployBranch>`; resolve conflicts there; merge back only when clean and the main tree is clean); (4) only then run the Stage 1 scan, and classify each orphan/modified entry as explained-by-merged-commits (compare whitespace-normalized server content to the merged HEAD) or genuinely unknown server-only drift. Do this even when Stage 1's daily gate says skip: the fetch/merge is cheap and changes what Stage 4 will find.

**Gate this stage before running it — it does not run on every deploy by
default.** Stage 1's full recursive directory listing is expensive relative
to CRD's own targeted preflight (see below), so the default is once per
calendar day: the first deploy of the day runs it, later deploys that same
day skip straight to Stage 4. That default gate is *overridden* by a
drift-triggered enforcement window: if a later stage (Stage 4's preflight,
typically) ever finds a real, unexpected conflict — drift Stage 1 didn't
catch, whether because it was gated off this cycle or missed it — Stage 1
starts running on **every** deploy again until it comes back clean three
times in a row, at which point the daily gate resumes.

Check the gate first, from any checkout:

```bash
python <this skill>/scripts/stage1_gate.py --state-file <stage1StateFile> --check --json
```

Read `should_run` from the output:

- **`true`** — run the scan below as usual (passing `--mtime-cutoff` from the
  gate's current `mtimeWatermark` — see below), then record what it found:
  `python <this skill>/scripts/stage1_gate.py --state-file <stage1StateFile> --record-run --outcome clean` if it found no orphans/modified/missing-locally files, or `--outcome drift` if it did. Recording `drift` (re)activates the enforcement window and resets the clean-streak to 0 — say so to the user briefly ("drift found — Stage 1 will run every deploy until 3 clean scans in a row").  Recording `clean` while enforcement is active advances the streak, and lifts enforcement once it hits 3 (the tool reports which happened — surface it: e.g. "2/3 clean scans, still enforcing" or "3 clean scans reached — back to once-daily"). When the scan's own output includes a `suggested_new_watermark` (only present on a run that left nothing unresolved), pass it along as `--new-watermark <value>` on this same `--record-run` call — see the watermark paragraph below for why.
- **`false`** — skip straight to Stage 4 for this deploy. Say so plainly
  ("already scanned today, skipping Stage 1") so the user isn't left assuming
  it ran.

**If Stage 1 was skipped this cycle and Stage 4 then finds an unexpected
`DIFF HASH`** (see Stage 4), don't just note it for *next* time — treat it as
a live signal that the server is being touched directly right now:

```bash
python <this skill>/scripts/stage1_gate.py --state-file <stage1StateFile> --record-external-drift
```

This activates the enforcement window immediately. Then, as a precaution for
**this same deployment**, go back and run Stage 1's full scan right now
(before proceeding to Stage 5), and record its outcome with `--record-run`
exactly as above — don't wait for the next deploy to actually run the scan
that enforcement is meant to trigger.

**Speeding up repeat scans with `--mtime-cutoff` (the mtime watermark):** on
a project where most of the tracked tree is vendored/third-party code that's
effectively never hand-edited on the server (a large `node_modules`,
`vendor`, or bundled-plugins tree — see bigcms's case, ~91% of its tracked
files), the expensive part of a repeat scan isn't the directory listing, it's
downloading and comparing the full content of every one of those files over
and over on every run. The FTP directory listing this stage already does
(MLSD) returns each file's own remote modify-time for free in the same
response — `scan_remote_vs_local.py` now uses that to skip the
download+compare entirely for any tracked file whose remote mtime predates
`--mtime-cutoff`, on the theory that nothing has touched it since the last
run that actually verified it. Unlike `excludePatterns`, this is not a
permanent blind spot and carries no deploy-safety tradeoff: the directory
walk itself is untouched (a new file anywhere is still discovered as an
orphan), and a file that's genuinely edited again gets a newer mtime, so it
naturally drops back out of "skip" on the very next scan.

Pass the gate's current `mtimeWatermark` (from the `--check` call above, in
its `state` object — `null` until the first watermark-advancing run) as
`--mtime-cutoff` on every Stage 1 invocation once it's non-null. After the
scan, only advance the watermark when it left nothing unresolved — pass its
own `suggested_new_watermark` field (present only on such a run; `null` if
any `modified`/`stale_remote`/`missing_locally` entries remain) to
`stage1_gate.py --record-run --outcome clean --new-watermark <value>`, per
the paragraph above. Never invent or advance the watermark by hand
(`date`, "now", etc.) — always the value the scan itself reports, since it's
computed from *when the scan started*, not when it finished, which is what
makes the safety argument (a file touched mid-scan is never wrongly treated
as covered) hold.

The server can diverge from git in three different ways, and CRD's own diffing
only ever catches files git already knows to be dirty — it can't see either of
these on its own:

- **Orphans** — a file exists on the remote that git has never heard of at
  all (a teammate created it straight on the server).
- **Modified** — a file git *does* track, but the remote's copy is a real
  difference that does not match the searched Git history. Treat it as
  unrecognized server content requiring review, not proof of a teammate edit.
- **Stale server copy** — a tracked file differs from the current checkout
  but exactly matches a reachable historical version after line-ending
  normalization. Report its commit and date separately in `stale_remote`;
  there is no new server content to merge. Do not pull-replace the mirror,
  create a conflict backup, or overwrite the server merely because it is stale.

```bash
python <this skill>/scripts/scan_remote_vs_local.py --ftp-config <ftpConfig> --working-dir <workingDir> --ref <mirrorBranch> --baseline-ref <deployedTag> --mtime-cutoff <mtimeWatermark> --exclude "<pattern>" ...
```

Pass every pattern from the config's `excludePatterns` as a repeated
`--exclude`. Pass `--baseline-ref <deployedTag>` (the singleton tag from Stage
6, e.g. `latest-staging-deployed`) so any conflict this finds already carries
a real, valid 3-way merge base — that's a big improvement over CRD's own
reactive flow, which usually starts with no base at all.

The "modified" comparison reuses **CRD's own normalization** (strip CR, LF,
space, tab, then compare) — the exact rule CRD's own `MATCH GOAL`/`DIFF HASH`
logic uses. A file that only differs by line endings or whitespace hashes
equal and is silently skipped, the same as it would be in CRD's own preflight;
this is what makes the "later modified timestamp" case tractable via plain
FTP instead of needing a tool like Beyond Compare specifically — any FTP
access is enough, because the noise-filtering is CRD's normalization, not a
feature of any particular diff client.

For each remaining tracked mismatch, the scan searches the file's history
reachable from `--ref` (the mirror branch by default), using the merge skill's
`find_exact_history()` helper. `--history-ref <ref>` explicitly selects another
history, such as the deploy branch when needed. The ref is resolved once per
scan; unrelated branches and remote timestamps alone do not prove staleness.
History matching normalizes line endings only, preserving spaces and tabs.
It runs only for content mismatches, and the helper is loaded once per process.
JSON and text reports separate current matches, stale copies, and unrecognized
edits. Stale copies keep `suggested_new_watermark` null so subsequent scans
cannot silently count them as current matches via the mtime shortcut. Refresh
stale server files only through a separately scoped CRD deploy when requested;
do not expand the current deployment automatically to include them.

**This stage does a full recursive directory listing of the remote host,**
which is a much chattier conversation than CRD's own preflight (which only
ever touches specific, already-known file paths — it never lists directories
at all). Some hosts handle that fine; others reset the connection partway
through. If this stage fails or times out on a host, don't block the rest of
the pipeline on it — skip straight to Stage 4 (CRD's own preflight has a track
record against hosts this stage might not), and say so; a failed proactive
scan is a missed optimization, not a blocker, since CRD's own reactive
conflict detection in Stage 4/5 still catches anything Stage 1 would have.

Read the report before acting on it. An unexpectedly large orphan list often
means `--ref` is wrong (you're comparing against a stale branch, not
`mirrorBranch`) rather than a genuine pile of new files.

**Pulling (projects with a `mirrorWorktree` — the preferred setup):** run the
pull inside the mirror worktree, with both pull modes on and the pending
deploy range declared:

```bash
cd <mirrorWorktree>
python <this skill>/scripts/scan_remote_vs_local.py --ftp-config <ftpConfig> --working-dir <mirrorWorktree> --ref <mirrorBranch> --baseline-ref <deployedTag> --mtime-cutoff <mtimeWatermark> --pull-orphans --pull-modified --deploy-range "<deployedTag>..<deployBranch>" [--exclude ...]
```

- **Orphans** are downloaded into the worktree (no local copy exists to
  conflict with).
- **Modified tracked files** are pull-replaced with the remote's bytes —
  mirror semantics, the remote wins. A mirror checkout has no local work to
  protect by construction (all local development enters through
  `deployBranch`), so no merge and no backup sidecar is needed: the commit
  in Stage 2 is the versioned record, git history is the safety net.
- **Historical matches** are classified before either pull mode or conflict
  capture; `--pull-modified` never replaces the mirror with a stale copy.
- **Exception, enforced by `--deploy-range`:** any modified path that also
  appears in the pending deploy diff is *not* pull-replaced — it gets a
  CRD-format conflict backup instead, because that file needs Stage 5's
  3-way merge on `deployBranch` (reconciling the teammate's edit with the
  pending local work), and the merged result reaches `mirrorBranch` via
  Stage 8 after deployment. Pull-replacing it here would put both branches'
  versions of the same path in play at once, manufacturing a git conflict
  at Stage 3's fold over an edit Stage 5 is designed to reconcile properly.

The script hard-refuses any pull mode (exit 2, before touching the network)
unless the target working tree is clean AND checked out on `mirrorBranch`
(or a `crd-pull/*` collector branch) — so running it against the wrong
checkout, or on top of someone's in-flight edits, fails loudly instead of
clobbering anything.

**Fallback (no worktree yet):** the old collector-branch flow in the main
working dir still works — `git checkout <mirrorBranch> && git pull && git
checkout -b crd-pull/<project>-<date>`, then the same scan command with
`--working-dir <workingDir>` — but it requires the main dir's tree to be
clean and leaves it off `deployBranch` until Stage 2 finishes, which is
exactly the concurrent-session hazard the worktree exists to remove. Offer
to create the worktree (`git worktree add <path> <mirrorBranch>`, then
record it as `mirrorWorktree` in the config) instead of using the fallback
twice.

**Scanning without pulling** (report-only, from any checkout) also still
works — without `--pull-*` flags the script never writes to the working
dir; modified files just produce conflict backups under
`<CRD_ROOT>/backups/<repo>/...` in CRD's own format, which Stage 5 can act
on regardless of what's checked out. When scanning from the `deployBranch`
checkout, known older versions go into `stale_remote`; content not reachable
from the selected history remains in `modified` for review. Backups are inert
until something applies them — don't treat a backup as "handled".

If Stage 1 pulled nothing, there's nothing to commit in Stage 2. If it found
no modified files either, Stage 4's preflight should come back clean.

**Remote-side manifest scanner (optional, opt-in per project) — for
projects where Stage 1's FTP walk itself is the bottleneck, not just
re-fetching unchanged content.** `--mtime-cutoff` above still lists every
remote directory on every run; it only skips downloading content for files
that haven't moved. When most of a project's tracked tree is vendored/
third-party code with no `composer.json`/`package.json` to regenerate it
from (so it's tracked as real source rather than gitignored — verified on
bigcms, where this was ~91% of ~48K tracked files), even the listing cost
dominates. A small PHP scanner, deployed once to the project's own web root,
moves that walk off the network entirely — verified end-to-end against a
real production host (bigcms): a full 8,111-directory walk done *locally on
the server* completed in ~4.7 seconds, repeatedly, versus a ~2+ hour
projected FTP walk for the same tree (measured to 55% completion before
being superseded by this). That's roughly three orders of magnitude, not a
marginal win — worth the one-time setup for any project with a similarly
large static/vendor tree.

*Setup, once per project — `install_remote_scanner.py` does steps 1–3 in one
shot, and is safe to run repeatedly (idempotent: a no-op if the file is
already there):*

```bash
python <this skill>/scripts/install_remote_scanner.py --ftp-config <ftpConfig> --remote-path _crd_stage1_scan.php --url https://<project host>/_crd_stage1_scan.php --workflow-config <the project's own workflow.json path> --exclude-patterns-json '<the project workflow.json excludePatterns, as a JSON array string>' --json
```

This checks the target path **over FTP** (never HTTP — see the script's own
docstring for why: the deployed scanner deliberately returns the same
generic 404 for a wrong token as for genuinely not-installed, so an HTTP
404 can't safely be read as "go ahead and install" without risking a
clobber over a real deployment on a simple auth mismatch). Only installs
when FTP confirms the file is truly missing; pass `--force` to deliberately
reinstall/rotate the secret. Generates a fresh secret, fills in the
template (both the secret and, via `--exclude-patterns-json`, the
project's own excludePatterns — no more hand-syncing two copies of that
list), uploads it, and writes `remoteManifestUrl`/`remoteManifestSecret`
straight into `--workflow-config` — the secret is written to that file,
never printed to this script's own output when `--workflow-config` is
given (omit it only if nothing has file access to save it, in which case
it comes back in the JSON result instead, the only way to hand it over at
all in that case).

**Run this same command as an automatic reconciliation step at the start of
every Stage 1 cycle** for any project that has `remoteManifestUrl`
configured — cheap (one FTP SIZE/MLSD check when already installed, which
is the common case) and self-healing if the file is ever deleted from the
server, a fresh clone of the workflow config lands on a project that never
had it deployed, or similar drift.

After installing (by either path), verify the manifest is actually blocked
from direct HTTP access before relying on this — fetch
`<remoteManifestUrl's dir>/.crd_stage1/manifest.sqlite` directly once the
scanner has run once (it creates the `.htaccess` itself on first run) and
confirm it 403s. `.htaccess` honoring isn't guaranteed on every host
(`AllowOverride` can be restricted) — this is a real check, not a
formality.

*Using it, each Stage 1 cycle (when should_run was true):*

```bash
python <this skill>/scripts/remote_manifest_precheck.py --url <remoteManifestUrl> --secret <remoteManifestSecret> --working-dir <workingDir> --ref <mirrorBranch> --watermark <remoteManifestLastMtime> --json
```

(Omit `--watermark` on the very first check for a project — the state file's
`remoteManifestLastMtime` starts null, and the precheck itself treats "no
watermark" as "prime it, do a full walk this time" rather than erroring.)

Read the result:
- **`remote_available: false`** — the precheck couldn't reach/trust the
  scanner (network error, rate-limited, wrong response shape). Fails safe:
  proceed with Stage 1's normal FTP walk exactly as if this optional step
  didn't exist. Never treat unavailability as "skip the check" — that would
  turn a network hiccup into a silent correctness hole.
- **`skip_walk: true`** — the remote's root mtime hasn't moved since the
  last known-clean watermark. Nothing under the whole tree has changed;
  skip Stage 1's FTP walk entirely for this cycle and say so.
- **`skip_walk: false`** with a non-empty `prune_patterns`/`include_roots` —
  something changed, but only in the listed subtrees. Pass the extras
  through to the *same* Stage 1 `scan_remote_vs_local.py` invocation
  documented above — either every entry in `prune_patterns` as additional
  `--exclude` flags (on top of the project's persistent `excludePatterns`),
  **or** every entry in `include_roots` as `--include-root` flags. Both
  represent the identical scope; they're two different encodings of the same
  decision, not two different levels of safety — see the note below on
  which to prefer.
- **`skip_walk: false` with both lists empty** — no prior watermark yet
  (first check for this project) or the pruning step itself failed after a
  trustworthy root-level "something changed" read; do the normal full Stage
  1 walk, unnarrowed.

*After a `remote_available: true` result whose walk actually ran to
completion* (i.e. not a rate-limited or otherwise unavailable cycle), record
its `remote_root_mtime` as the new baseline:

```bash
python <this skill>/scripts/stage1_gate.py --state-file <stage1StateFile> --set-remote-manifest-mtime <remote_root_mtime>
```

*`--exclude`/`prune_patterns` vs `--include-root`/`include_roots` — which to
use:* prefer `--include-root` — same coverage as `--exclude`, far more
compact input (a real production comparison on bigcms: 9 touched-set
entries vs. 114 exclude patterns for the identical change, with **identical
results**: same orphans/modified/missing/matched_count, `--include-root` a
little faster in that run though live network timing isn't a reliable
signal either way). `prune_patterns` stays available mainly for comparison/
debugging.

Getting `--include-root` to that point of genuine parity took two real bugs,
worth knowing about since both are easy to reintroduce:

1. **A naive version jumped straight to the touched leaf paths**, never
   listing `remote_root` or any ancestor on the way down. That missed
   orphans sitting loose in the root itself (verified live: it silently
   missed the scanner's own deployment files sitting there). Fixed by still
   listing every ancestor, exactly like `--exclude` does — only the
   *descend* decision differs, not what gets listed.
2. **Reducing the touched set down to just its deepest ("leaf") paths and
   checking "is this an ancestor-of/descendant-of a leaf" seems equivalent
   to passing the full set, but isn't.** Once the walk is inside a leaf's
   own subtree, every path there trivially satisfies "descendant of" — so a
   touched leaf's own *untouched* children got walked too (verified live: a
   touched `xs/plugins/noty` caused its stale `lib`/`docs`/`demo`/`test`/
   `.github`/`src` subdirectories to be fully walked as well, more than
   doubling the run's file count and wall time versus `--exclude`). The fix
   was to stop reducing to leaves at all: `--include-root` now expects the
   **full** touched-path set (still small — proportional to how deep the
   real changes are, not to how many stale siblings exist), and the descend
   check is plain set membership, nothing cleverer. `remote_manifest_precheck.py`
   already does this correctly; if you're ever tempted to "simplify" its
   `include_roots` down to leaves again, don't — see the comment above
   `compute_prune_patterns` in that file for the full account.

*What this is not a substitute for:* the remote manifest's "touched since
watermark" model only ever answers "what changed since the last time we
looked" — it cannot retroactively surface something that was already
sitting on the server (an old orphan, stray content) before any watermark
existed for that project. That's exactly what Stage 1's own full,
un-narrowed first run (no watermark case above) is for — don't skip it by
priming a watermark some other way (e.g. calling this precheck once just to
seed `remoteManifestLastMtime`) without an actual completed full walk
somewhere in that project's history to back it up.

### Stage 2 — Commit the pulls onto the mirror branch

With a `mirrorWorktree`, Stage 1's pulls (orphans + pull-replaced modified
files) already sit in the worktree as ordinary dirty files on
`mirrorBranch`. Read the diff before committing — an unexpected entry here
is the last cheap moment to catch a bad pull — then commit directly:

```bash
cd <mirrorWorktree>
git status --short
git add -A
git commit -m "chore(crd-pull): record server state - orphans + teammate edits from <today's date>"
```

In the collector-branch fallback, commit on the collector branch the same
way, then fold it in:

```bash
git checkout <mirrorBranch>
git merge --no-ff crd-pull/<project>-<date> -m "merge(crd-pull): fold in server-only files"
git checkout <deployBranch>
```

Either way this updates `mirrorBranch`'s record of "what the server actually
has" — it is **not** where you run the deploy from next (the main working
dir should be on `deployBranch` for Stages 3-6; with a worktree it never
left). Stage 3 now brings this content over to `deployBranch` — before the
deploy, deliberately.

### Stage 3 — Fold the mirror into the deploy branch (split-branch projects only)

Skip when `mirrorBranch == deployBranch`, or when Stages 1/2 pulled nothing
this cycle (nothing to fold).

Everything Stage 2 committed — teammate edits on paths `deployBranch` never
touches, files created straight on the server — exists only on
`mirrorBranch` so far. Fold it into `deployBranch` **now, before the
preflight and deploy**, from the main working dir (already on
`deployBranch`; require a clean tree — if concurrent-session work is in
flight, resolve that first):

```bash
git status --short
git diff --name-only <deployBranch>...<mirrorBranch>   # review what's about to come in
git merge <mirrorBranch> -m "merge(crd-sync): fold server-side changes into <deployBranch>"
```

Mechanically this merge is clean by construction: Stage 2's commits are
restricted to paths outside the pending deploy diff, so only one side ever
changed any given path. **That conflict-freedom is precisely why it needs
eyes.** Git cannot flag *semantic* overlap — a teammate may have built the
same feature this deploy is about to ship, under different filenames (a
parallel take on the same tracker task, possibly a better one). After the
merge, compare what came in against the pending deploy diff (`git diff
--name-only <deployedTag>..HEAD`): same module or directory, similar
basenames, the same tracker keys or feature names in file headers and
commit messages. On any topical overlap, **stop and surface it to the user
before deploying** — folding before the deploy exists exactly so a
superior or duplicate implementation is discovered while there's still time
to adopt or reconcile it, instead of shipping the redundant version and
walking it back afterward.

Two mechanical notes:

- **This fold cannot contaminate the deploy.** CRD decides per file by
  hash, and everything pulled from the server is byte-identical to the
  server, so at deploy time those files classify `MATCH GOAL` and are
  skipped — never uploaded back.
- **Junk stays out of dev history at the review step, not after.** A
  server-only stray (log, scratch file) that slipped past `excludePatterns`
  into the orphan pull should be cleaned up on `mirrorBranch` and added to
  `excludePatterns` before this merge, not imported and reverted later.

If the user explicitly wants to defer the fold for a cycle, that's allowed —
but say plainly that it re-introduces both problems this stage exists to
prevent: `deployBranch` drifting from real server state, and
parallel-work discovery happening only after the deploy.

### Stage 4 — CRD preflight against the remote

Run this from `deployBranch`'s checked-out working tree (confirm you're on it
— `git branch --show-current` — before running).

**`--vsGit` alone only catches *uncommitted* working-tree changes** (it's
literally `git status --porcelain -uall` under the hood) — it does NOT look at
commits already made. For a same-branch project where you edit-then-check
before committing, that's exactly right:

```bash
python <CRD_ROOT>/CheckRemoteDirty.py --workingDir <workingDir> --vsGit <dirtyCheckFile> --ftpConfig <ftpConfig> --exclude "<pattern>" ...
```

Pass every pattern from the project's `excludePatterns` as a repeated `--exclude` here too (same list Stage 1 uses) — this is the flag that actually keeps deploy-exempt paths (tracker-migration audit records, etc.) off the live server; `excludePatterns` alone only reaches Stage 1's separate scan script, not this tool.

But for a **split mirrorBranch/deployBranch project** (work lands as commits
on `deployBranch` well before it's deployed — the normal case for e.g.
widgetco' `claude`), a clean working tree makes this command report nothing
at all even when there's a pile of undeployed commits. Use the range-scoped
form instead, deriving the file list from everything committed since the last
deploy and classifying each against that baseline:

```bash
python <CRD_ROOT>/CheckRemoteDirty.py --workingDir <workingDir> --vsGit <dirtyCheckFile> --ftpConfig <ftpConfig> --gitBaselineHash <deployedTag> --vsGitListHash "<deployedTag>..HEAD" --exclude "<pattern>" ...
```

`--vsGitListHash "A..B"` derives the file list from `git diff --name-only
A..B` (a real range diff, not a single commit's own change-set); reference
content for the FTP comparison still comes from `--gitCommitHash` (defaults to
`HEAD`). `--gitBaselineHash <deployedTag>` classifies any remote file that
still matches the last-deployed commit as `MATCH BASELINE` (safe to overwrite,
no real conflict) instead of a false-positive dirty flag — every
already-committed file the deploy branch changed will otherwise look "dirty"
with no baseline to compare against. **Which form applies is a fact about the
project (whether `mirrorBranch == deployBranch`), not a per-run choice** — use
the range-scoped form whenever they differ.

(If the project has its own `<project>_preflight.ps1`/`.sh`, check what it
actually invokes before assuming it's equivalent — it may only wrap the plain
form.) This is a **read-only safety check**: it reports `MATCH GOAL` / `MATCH
BASELINE` / `DIFF HASH` per file without deploying anything. `DIFF HASH` means
the server has an edit git doesn't know about — a real conflict, and the thing
Stage 5 resolves. If everything is clean, you can skip straight to Stage 6.

**Any `DIFF HASH` here is exactly the "unexpected drift" Stage 1's gate cares
about.** If Stage 1 ran this cycle, its own `--record-run --outcome drift`
call already covers this (do that instead of a second call here). If Stage 1
was *skipped* this cycle (the daily gate said not to run it) and this stage
still turned up a `DIFF HASH`, that's the drift catching you off guard — go
back to Stage 1's gate section above, run `--record-external-drift`, then run
Stage 1's full scan right now for this same deployment before moving on to
Stage 5.

If `mirrorBranch` and `deployBranch` are different branches, expect this to
report the actual pending work on `deployBranch` — not "clean" — since
`mirrorBranch` already mirrors live and `deployBranch` is where new commits
land. A "nothing to deploy" result here when you know there's unpushed work
is the tell that you're accidentally still on `mirrorBranch` (or forgot the
range-scoped flags above).

**The file list can grow between one run and the next** if another session
commits to `deployBranch` in the meantime (no worktree isolation means this
genuinely happens) — re-run this preflight immediately before Stage 6 rather
than trusting an earlier run's count, and re-confirm with the user if the
set of files changed (see Stage 6).

This is also the whole answer to "what's pending deploy on X" — run this stage
alone and report the table back; don't proceed further unless the user asked
for the full deploy.

### Stage 5 — Resolve every conflict via merge-from-crd-backup

For each `DIFF HASH` file, CRD needs a decision (`[k]eep`+download, or
`[l]ist` to download all pending conflicts as backups without touching the
deploy). Once conflict backups exist under `<CRD_ROOT>/backups/<project>/...`,
enumerate and resolve them:

```bash
python <path to merge-from-crd-backup skill>/scripts/resolve_backup.py --scan <project>
```

Then invoke the **merge-from-crd-backup skill** for each pending conflict it
lists — that skill owns the 3-way merge, the safety-net commit, and the report
format; don't reimplement any of it here. Its default is to apply the merge
directly to the working file, which is what you want before deploying (Stage 6
needs the merged file, not the pre-merge one). Stay on `deployBranch` for this
— the merge applies to whatever's currently checked out.

Only move to Stage 6 once every conflict from this scan is resolved (or the
user has explicitly told you to defer specific ones).

**Split-branch projects: commit the resolutions before Stage 6.**
`merge-from-crd-backup` applies its merge to the working file but does not
commit the result (only a pre-merge safety-net commit, if the file was
dirty). Stage 6's split-branch form derives its file list from `git diff
--name-only <deployedTag>..HEAD` — a commit-based range. A merged-but-
uncommitted file that isn't otherwise part of today's committed diff will be
silently absent from that range and never reach the deploy. Commit each
resolved file (`git commit -m "chore(crd-merge): fold in server edits to
<path>" -- <path>`, one file or one logical group at a time, same as the
merge-from-crd-backup skill's own safety-net commits) before moving on. This
doesn't apply to same-branch projects, where the plain `--vsGit` form derives
its file list from `git status` and picks up the uncommitted merge directly.

### Stage 6 — Deploy

Still on `deployBranch`, using the **same mode** (plain or range-scoped) that
Stage 4 needed for this project:

```bash
python <CRD_ROOT>/CheckRemoteDirty.py --workingDir <workingDir> --vsGit <dirtyCheckFile> --ftpConfig <ftpConfig> --exclude "<pattern>" ... --deployOnClean
# split-branch form:
python <CRD_ROOT>/CheckRemoteDirty.py --workingDir <workingDir> --vsGit <dirtyCheckFile> --ftpConfig <ftpConfig> --gitBaselineHash <deployedTag> --vsGitListHash "<deployedTag>..HEAD" --exclude "<pattern>" ... --deployOnClean
```

Use the **same `--exclude` list** here as Stage 4 — the file list must match between the read-only preflight and the real deploy, or the deploy could act on files the preflight never showed the user.

**This is a real, visible, hard-to-reverse action — it overwrites files on a
live server.** Before running it, tell the user exactly what's about to go
out: the branch, the commit, and the file list from Stage 4/5 that changed.
Wait for explicit confirmation. Don't fold this confirmation into a general
"deploy X" go-ahead the user gave at the start of the conversation — the set
of files can change between when they asked and when the deploy actually runs
(that's the whole point of Stages 1-5); if it changed since Stage 4 (e.g.
another session committed in between), show the updated list and confirm
again before proceeding — the earlier confirmation covered the old file set,
not this one.

`--deployOnClean` still prompts an interactive `Proceed with deployment?
(Y/n)` even when everything is clean — with no attached terminal that prompt
hangs / errors on EOF, so pipe the confirmation in (`echo Y | python
CheckRemoteDirty.py ...`). Piping "Y" is answering CRD's own internal
prompt, not a substitute for the user's explicit go-ahead you already
obtained in chat — get that first, same as always.

**CRD can surface up to three separate interactive prompts sharing the same
stdin**, not just the one above: a per-file `[r]eplace/[k]eep/[l]ist` choice
if it hits an unexpected `DIFF HASH`, and a `Proceed anyway? (y/N)` warning if
any file has uncommitted local-vs-git differences, both of which happen
*before* the final deploy confirmation. A single piped `Y` only ever answers
whichever prompt comes first; if a second one is needed, it hits `EOFError`
and the whole run aborts — but this is safe, not a partial deploy: the actual
upload loop only starts *after* the final confirmation succeeds, so any
crash-on-EOF here means zero files were touched. If you hit this, it means
Stage 4's report was stale (something changed between it and the deploy) —
don't retry with more piped input, re-run Stage 4 fresh and re-confirm with
the user instead.

**Flaky FTP link: use `scripts/crd_deploy_loop.py` instead of hand-repeating Stage 4/6.** On some hosts the FTP server
drops the connection after a handful of files (`SSL: BAD_LENGTH`, `WinError 10054/10013`) and then refuses new logins for
a while, so one `--deployOnClean` run only uploads part of a large deploy. Every re-run uploads only what is not yet at the
goal version, so the loop converges; the script automates it and adds the safeguards a hand-run loop lacks. It reads the
project's `<project>_workflow.json`:

```bash
python <this skill>/scripts/crd_deploy_loop.py --project <project> --goal <commit-ish> --status   # preflight only
python <this skill>/scripts/crd_deploy_loop.py --project <project> --goal <commit-ish> --move-tag --cleanup
```

What it guarantees: (1) the goal is resolved ONCE to a full commit hash and pinned (a branch another session moves mid-run
cannot change what goes up; this happens when a teammate's session merges into the deploy branch during a long upload); (2) files are uploaded from a
dedicated clean detached worktree `<workingDir>-deploy-<short>` of exactly that commit, so uncommitted or later work in the
main checkout can never leak to the server; (3) a server file that differs from BOTH the old and the new version is never
overwritten unless it is provably a truncated upload (empty or a strict prefix of the new file) left by a dropped connection
(one such pass left a zero-byte file); (4) tests (`loopExcludePatterns`, default `dev/tests/*`, `tests/*`) and the project's
`excludePatterns` are not uploaded; (5) it stops after N passes with no progress; (6) `--move-tag` moves the LOCAL deployed
tag only forward (never pushed) and fast-forwards the mirror worktree. Only run ONE loop at a time (two fight over the same
FTP server). Never start it with a goal that is not the exact commit you showed the user in the Stage 6 confirmation. After a
hand-run pass that dropped, ALWAYS finish with a full preflight showing every file `MATCH GOAL` before moving the tag
(Stage 7); for the file every page loads (e.g. `system/bootstrap.php`) also check it is byte-identical to the goal, because a
dropped upload can leave it empty. It does not run database migrations.

**Chunks (`--chunk N`, default 20; 0 = old whole-range passes)**: CRD compares EVERY file of the range inside ONE FTP session before it
uploads the first byte, and on a slow host that comparison alone takes minutes. A dropped link (`WinError 10013` / `10054` / `BAD_LENGTH`)
during it kills the run with NOTHING uploaded - and CRD still exits 0, so a whole-range loop can burn an hour uploading nothing (it did,
on a 155-file range). The loop therefore does ONE full preflight (retried if it dies half-way), then works through the files that still
need uploading N at a time: each pass is a read-only preflight of just the chunk (DIFF vetting) plus a deploy run of just the chunk, with
every other path of the range excluded by exact name, so a session lasts about a minute and a drop costs one chunk. Files uploaded and
verified, or already at the goal, are not compared again in this run; when nothing is pending, ONE final full unskipped preflight must see
every file at the goal before the run counts as finished (and before the tag moves). When a pass shows `0 attempted, 0 uploaded` and an
`FTP Error` in CRD's own output, that is this failure, not "nothing to do".

**Heartbeat / "is it stuck?"**: the script streams CRD's output live (child runs unbuffered) and prints a `[hb HH:MM:SS]` line every
15 s (`--heartbeat N`, env `CRD_LOOP_HEARTBEAT`, 0 = off): pass n/max, phase (PREFLIGHT / DEPLOY / WAITING with the seconds left),
files uploaded of the total (%, files/min, ETA), the file in flight and how long it has been going, the last file that finished and
how long ago, link drops, and a `QUIET` flag with the watchdog limit when CRD has printed nothing for 2 minutes. Each finished file
also prints `ok [n/total] path`. A hang watchdog (`--hang-timeout`, default 900 s, 0 = off) kills a CRD run that went completely
silent and lets the loop continue (a dropped pass). The same state is written to `<CRD_ROOT>/<project>_deploy_progress.json` every
heartbeat (state running/finished/stopped, phase, counts, current file, seconds since last output, pid, `last_update`): when you run
the script in the background, READ THAT FILE (or the redirected log) to report progress; never pipe the script through
`Select-Object -Last N` / `tail`, which show nothing until it exits (that is exactly what made a long deploy look frozen).

Wait between passes is ADAPTIVE: start aggressive (base 1 second) and back off only while passes upload nothing: after a pass
that uploads no file the wait doubles (2, 4, 8 ... up to the ceiling, default 60 seconds) and snaps back to the base as soon as
a pass gets a file through (early passes with a 3 second pause moved 20-59 files each; a fixed long wait was not what made
things work, the server only started refusing after sustained hammering). Base: `--delay N`, else env `CRD_LOOP_DELAY`, else
`"loopDelaySeconds"` in the workflow config, else 1. Ceiling: `--max-delay N`, else env `CRD_LOOP_MAX_DELAY`, else
`"loopMaxDelaySeconds"`, else 60. A base of 0 means no wait while things progress (back-off still applies when they stop).

**CRD now supports deletions, but only as an explicit opt-in, separate from
the normal upload flow above** (`CheckRemoteDirty.py`'s deletion-support
design, `docs/deletion-support-proposal.md` in the CRD repo — added
2026-08-02). Both Stage 4 command forms already print any deleted-in-git
paths that are still live on the remote, with no flag needed — that
visibility is unconditional. Actually removing them from the server is a
**separate, explicit action, never bundled into Stage 6's regular deploy**:

```bash
python <CRD_ROOT>/CheckRemoteDirty.py --workingDir <workingDir> --vsGit <dirtyCheckFile> --ftpConfig <ftpConfig> --gitBaselineHash <deployedTag> --vsGitListHash "<deployedTag>..HEAD" --exclude "<pattern>" ... --pruneDeleted
```

This soft-deletes (atomic rename into `.crd-trash/<timestamp>/...` on the
remote, never a hard delete) after its own separate, stricter confirmation
(type back the file count). Treat this the same as Stage 6 itself — tell the
user exactly which paths would be quarantined and get explicit go-ahead
before running it, even though quarantine is designed to be cheap to reverse
(`--restoreFromTrash <path>`) unlike the old all-or-nothing behavior. Don't
run `--pruneDeleted` automatically as part of a routine "deploy X" — it's
opt-in for a reason; only reach for it when the user has actually asked
about the deleted files Stage 4 surfaced, or when doing a dedicated cleanup
pass. The genuinely permanent step, `--purgeTrash --olderThanDays N --yes`,
is further still — a separate command entirely, dry-run by default, and not
something this workflow should ever suggest running as part of a normal
deploy cycle.

### Stage 7 — Move the deployed tag

The commit that just went live is `deployBranch`'s current `HEAD`:

```bash
python <this skill>/scripts/move_deployed_tag.py --repo <workingDir> --commit HEAD --tag <deployedTag>
```

This is deliberately a **singleton, force-moved** tag — exactly one commit is
ever "what's live right now" for this project, which is what lets
`merge-from-crd-backup` resolve a 3-way merge base unambiguously later. The
script refuses to move the tag somewhere that isn't a descendant of where it
already points (guarding against an out-of-order run silently corrupting that
invariant) — if it refuses, stop and ask the user rather than passing
`--force` reflexively.

**Never push this tag to `origin` — not with `--push`, not by any other
route (`git push origin <deployedTag>`, `git push --tags`, etc.).** The
deployed tag is a **local-machine fact, not a shared one**: it records "what
this machine last pushed live via CRD," and `origin` is a passive point
where every contributor's commits land regardless of who deployed what from
where. A dev machine that has never run a CRD deploy has no business owning
an opinion on what's "live," and two machines deploying independently would
fight over the same shared ref for two genuinely different facts. Keep the
move purely local:

```bash
python <this skill>/scripts/move_deployed_tag.py --repo <workingDir> --commit HEAD --tag <deployedTag>
```

If a `<deployedTag>` is ever found already sitting on `origin` (e.g. a
leftover from before this rule was understood), delete it there —
`git push origin --delete <deployedTag>` — and say so; do not treat its
presence on `origin` as sanctioning pushing it again.

### Stage 8 — Fast-forward the mirror branch (split mirrorBranch/deployBranch projects only)

Skip this stage entirely when `mirrorBranch == deployBranch` — the deploy
already happened on that branch and there's nothing to catch up.

When they differ, Stage 6 just deployed `deployBranch`'s HEAD to the live
server, and Stage 7 moved the tag to record that — but neither step touches
`mirrorBranch`'s git ref. Left alone, this means `mirrorBranch` falls one
deploy further behind reality every cycle, and the **next** Stage 1 scan
mistakes everything just deployed for orphans "a teammate created directly on
the server" (they didn't — it's our own history that `mirrorBranch` never
recorded). Close the gap immediately after Stage 7. With a `mirrorWorktree`,
run it **inside the worktree** — the main dir can't (and shouldn't) check
out `mirrorBranch` while the worktree holds it:

```bash
cd <mirrorWorktree>
git merge --ff-only <deployedTag>
```

(No worktree: the old `git checkout <mirrorBranch> && git merge --ff-only
<deployedTag> && git checkout <deployBranch>` in the main dir.)

When the pipeline ran in full, this fast-forward **always succeeds**:
Stage 3 merged `mirrorBranch` into `deployBranch` before the deploy, so
every `mirrorBranch` commit is an ancestor of the deployed commit and the
mirror is strictly behind. A fast-forward failure here therefore means one
of two things:

- **Stage 3's fold was skipped or deferred this cycle** (mirror has this
  run's Stage 2 commits, deployed commit doesn't). Do a real merge instead —
  clean by the disjoint-paths argument, since Stage 2's commits are
  restricted to paths outside the deploy diff:

  ```bash
  git merge <deployedTag> -m "merge(crd-deploy): fold in the just-deployed commit"
  ```

- **Anything else** — commits on `mirrorBranch` that don't trace back to
  this run's Stage 2 (someone committed to it directly, or a previous
  cycle's pulls were never reconciled): a genuine, unexpected divergence.
  Stop and ask the user how to reconcile rather than merging blind. A
  *content conflict* in the fallback merge is the same signal — it means
  the `--deploy-range` exclusion was skipped or wrong somewhere; don't
  force a side, check whether the deployed version already incorporates
  the teammate's edit (via Stage 5) before resolving.

This step is *why* the old "no blanket merge" caution doesn't apply here:
that caution is about not merging `deployBranch`'s unreviewed, not-yet-live
work into `mirrorBranch` preemptively. This is the opposite direction and
timing — advancing `mirrorBranch` to a commit that Stage 6 just finished
proving live, and no further. If a project's convention is to never advance
`mirrorBranch` via git at all (FTP-sync-back only, by deliberate choice),
skip this stage for that project and say so — but flag to the user that
Stage 1's orphan counts will then keep including the project's own past
deploys every time, which is the tradeoff of that choice.

## Stage 6b - Manually include changed files that CRD's built-in exclusions skip (never omit)

**Update 2026-11-23: DB migrations no longer need this step.** `CheckRemoteDirty.py` now has built-in `DEFAULT_INCLUDE_PATTERNS` (`dev/db/migrations/*.sql`, which also covers `dev/db/migrations/audit-trails/*.sql`) that bypass the `dev/*` default exclusion in every mode, minus any path containing `tracker` (`DEFAULT_INCLUDE_OMIT_PATTERNS`, the tracker-DB audit/replay records, which stay excluded). The run prints "Bypassed exclusions for N file(s) via explicit include pattern(s)". Only `dev/scripts/**`, `dev/db/migration_followups_backfill.json` and similar runtime files still need `upload_excluded_paths.py` (pass `--repo` and `--ftp-config` explicitly). The text below predates this.

Since CRD commit 9199255 (2026-11-12) `CheckRemoteDirty.py` always excludes `dev/*`, `tests/*`, `*/tests/*`, `scratch/*`, `*.test.php`, `*.test.js` (plus `.github/*`, `.githooks/*` ...) from every deploy, and `crd_deploy_loop.py` has no `--include` passthrough. A deploy can therefore print "ALL FILES AT GOAL" while files the server needs are missing: on 2026-11-15 the new `dev/db/migrations/*.sql` files and changed `dev/scripts/*.php` were silently left out, and `migrate.php up` had nothing to run.

After EVERY deploy (before the finishing comments), and before telling the user migrations can be run:
1. List changed files in `<oldTag>..<goal>` that match those exclusions but are needed at runtime: new/changed `dev/db/migrations/*.sql` (not tracker/cleanup audit records), `dev/scripts/**/*.php` (migrate follow-ups, cron/CLI jobs), `dev/db/migration_followups_backfill.json`. Lint/test tooling, baselines and tests stay off the server.
2. Upload them with `python <this skill>/scripts/upload_excluded_paths.py --base <oldTag commit BEFORE Stage 7 moved it> --goal <goal>` (adjust the file filter for the project). It replaces a server file only when missing or equal to the base version, skips anything the server changed, and reads every upload back.
3. State the result in the finishing comments. Never claim "migrations are on the server" from the loop's verification alone: it cannot see excluded paths. Check one migration with `verify_deploy.py --files <path>`.

## Finishing comments: flag any pending live DB migrations

**Ordering rule (do not get this backwards):** a migration can only be run on the live server AFTER its `.sql` file has been deployed there, because the runner (`migrate.php up`) reads the file from the server's own `dev/db/migrations/`. So the order is always: deploy files (code + migration file together) -> THEN run the migration. Never tell the user to "run the migration first, then deploy", and never hold a deploy waiting for a migration that cannot run yet. When the deploy range includes both code that needs a new column/table and its migration, the code and migration file ship in the same deploy; the code is broken for the short window until the user runs the migration right after. Say so plainly in the pre-deploy confirmation ("public search will error on X until you run migrate.php up"), let the user choose to proceed, then give the run command immediately after the deploy. If the window is unacceptable, the fix is to make the code tolerate the missing column, or deploy only the migration file first (a separate, earlier deploy of just that file), not to run the migration before it exists on the server.

CRD only ever moves files over FTP — it never runs SQL against the live
database. If the deploy range (`<deployedTag>..HEAD` on `deployBranch`, the
same range Stage 4/6 already compute) added new files under the project's
migrations directory (commonly `dev/db/migrations/`, but confirm from the
project's own migration runner — e.g. `dev/scripts/migrate.php status` for a
project that has one), those schema changes are now sitting in the deployed
code but have **not** been applied to the remote database. Silently leaving
this unsaid is how a deploy "succeeds" while the live app immediately breaks
against a schema it now expects but doesn't have.

As the last step of every full deploy (Stage 6 onward), before the finishing
summary:

1. List migration files added in the deploy range:
   `git diff --name-status <deployedTag_before_move>..<deployedTag_after_move> -- <migrations dir>`
   (diff against the *pre-deploy* tag position — capture it before Stage 7
   moves the tag — since that's what "already applied" means).
2. **Exclude tracker-only migrations** — files that are audit/replay records
   of writes already made directly to a separate shared tracker DB (not this
   project's own live app DB), the same distinction `tracker-populate` and
   `tracker-readiness-analysis` write out (their header comments say so
   explicitly, e.g. "Audit/replay record of what the write script executed
   ... NOT consumed by dev/scripts/migrate.php" or "targets the REMOTE shared
   tracker DB, NOT this project's own app DB"). These need no action here —
   the tracker DB was already written to directly when the skill ran, and
   `migrate.php`-style runners deliberately skip them.
3. Whatever's left is a real, unapplied app-DB migration. **State this
   plainly and explicitly in the finishing comments** — don't fold it
   silently into "deploy complete" — naming each file and the command to run
   it against the remote (the project's own migration runner if it has one,
   e.g. `php dev/scripts/migrate.php up`, run *against the remote DB's
   credentials*, not local). This tool does not run remote SQL on its own
   (running arbitrary migrations against a live production database without
   an explicit, separate go-ahead is exactly the kind of hard-to-reverse
   action this skill's own deploy-confirmation gate exists for) — surface it
   as an action item for the user, or offer to run it only after they
   explicitly confirm the target database and accept the risk.
4. If none of the deploy range's migrations are real app-DB migrations (empty
   after step 2, or step 1 found nothing), say so briefly and positively
   ("no pending DB migrations") rather than staying silent — silence is
   indistinguishable from "didn't check."

## Mapping user requests to stages

| User says | Run |
| --- | --- |
| "deploy X" / "push X live" | Stage 0 preflight, then Stages 1 → 8 in order, with confirmation gates at 6 and 7 (Stages 3 and 8 auto-skip when mirrorBranch == deployBranch; Stage 1 itself only actually scans when its gate says to — see Stage 1) |
| "pull orphaned files from X" / "check the remote for anything newer before I start" | Stage 0, then Stage 1 only (plus Stage 2's commit if pulls landed) |
| "fold the server's / teammates' changes into claude" | Stage 0, then Stages 1 → 3 (scan, commit on mirror, fold into deploy branch — with the overlap review) |
| "what's pending deploy on X" / "is X safe to push" | Stage 4 only (on `deployBranch`) — report the table, stop; read-only, Stage 0 not required |
| "merge in the server's conflicts for X" | Stage 5 only (assumes Stage 4 already ran / conflicts already exist) |
| "move the deployed tag for X" | Stage 7 only |
| "sync staging up to what's deployed" | Stage 8 only |
| "check/install the remote scanner for X" / "make sure the remote manifest scanner is deployed" | `install_remote_scanner.py` only (idempotent — reports already-installed and stops if it's already there) |

If a user asks for the full deploy but a config file doesn't exist yet, walk
them through creating one (see Setup) before Stage 1 — don't guess at FTP
credentials or branch names.

## Packaging this for teammates

CheckRemoteDirty is public and MIT-licensed at
**https://github.com/nizalnm/CheckRemoteDirty** — a teammate's first move
should generally be pulling from there directly (or opening a PR there if
they've improved something), not treating a copied bundle as the source of
truth going forward.

For a one-time drop-in bundle (this skill + `merge-from-crd-backup` + the
non-secret CRD installables), run:

```bash
python scripts/package_teammate_bundle.py --crd-root <CRD_ROOT> --output crd-teammate-bundle.zip
```

It deliberately leaves out every `*_config.json` (FTP credentials),
`*_dirty_check.json`/`*_workflow.json` (this machine's deploy history and repo
paths), and the `backups/`/`remotes/` directories — see the script's own
docstring for the full exclusion list and reasoning. The zip's bundled README
walks a teammate through setting `CRD_ROOT`/`REPOS_ROOT` and filling in their
own config from the `sample_*` templates.

## verify_deploy.py: lightweight verification when the CRD loop is throttled

`scripts/verify_deploy.py --project <p> --goal <commit> [--base <commit>] [--files ...] [--move-tag]` downloads (read-only, ONE sequential FTP connection, polite delay) every file changed between the deployed tag and the goal and compares it byte-for-byte (CRLF-folded) with `git show <goal>:<path>`; exit 0 = all match, 1 = mismatch/missing, 2 = could not read (retry later, nothing claimed). Use it when `crd_deploy_loop.py` keeps printing "chunk preflight incomplete (0 of N rows read)": the loop's heavy preflight can be throttled while plain RETRs still work. After a clean run, move the singleton tag with `move_deployed_tag.py` (or pass `--move-tag`). It does not update the staging mirror branch that the loop updates after a successful deploy.
