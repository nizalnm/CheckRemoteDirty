#!/usr/bin/env python3
"""Verify that the files of a deploy are on the server exactly as in a git commit.

Lightweight and sequential on purpose: ONE FTP connection, one file at a time, a polite
delay between files, no parallelism, so a throttling server (the CRD loop's
"0 of 20 rows read") is not hammered further. Read-only: it only downloads.

What it checks: every file changed between --base and --goal (git diff --name-only,
minus the workflow's excludePatterns) is compared byte-for-byte (also with CRLF folded)
against `git show <goal>:<path>`. Files deleted in the range must be absent.

Usage:
  verify_deploy.py --project acmeapp --goal HEAD
  verify_deploy.py --project acmeapp --goal HEAD --base latest-staging-deployed --delay 0.5
  verify_deploy.py --project acmeapp --goal HEAD --move-tag      # move the deployed tag only if ALL ok
  verify_deploy.py --project acmeapp --goal HEAD --files config/resources.manifest.json system/x.php

--project reads <CRD_ROOT>/<project>_workflow.json (CRD_ROOT env, default C:\\www\\CheckRemoteDirty)
for workingDir, ftpConfig, excludePatterns, deployedTag. Exit code 0 = all files match,
1 = some differ/missing, 2 = could not connect or finish (retry later; nothing is claimed).
"""
from __future__ import annotations

import argparse
import fnmatch
import ftplib
import io
import json
import os
import subprocess
import sys
import time


def load(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def git(repo: str, *args: str) -> bytes:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout


def excluded(path: str, patterns) -> bool:
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(os.path.basename(path), p) for p in patterns)


def connect(cfg: dict, tries: int, wait: float) -> ftplib.FTP:
    last = None
    for i in range(tries):
        try:
            ftp = ftplib.FTP(cfg["host"], timeout=60)
            ftp.login(cfg["user"], cfg["password"])
            return ftp
        except Exception as exc:  # noqa: BLE001 - report and retry
            last = exc
            print(f"connect attempt {i + 1}/{tries} failed: {exc}", file=sys.stderr)
            time.sleep(wait)
    raise SystemExit(f"could not connect: {last}") from None


def fetch(ftp: ftplib.FTP, path: str):
    buf = io.BytesIO()
    try:
        ftp.retrbinary("RETR " + path, buf.write)
    except ftplib.error_perm as exc:
        if str(exc).startswith("550"):
            return None  # missing
        raise
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--goal", default="HEAD")
    ap.add_argument("--base", help="commit-ish the server had before (default: the workflow's deployedTag)")
    ap.add_argument("--files", nargs="*", help="check just these paths instead of the git range")
    ap.add_argument("--delay", type=float, default=0.3, help="seconds between files (default 0.3)")
    ap.add_argument("--retries", type=int, default=3, help="reconnect attempts per failure (default 3)")
    ap.add_argument("--move-tag", action="store_true", help="move the deployed tag to the goal when everything matches")
    a = ap.parse_args()

    root = os.environ.get("CRD_ROOT", r"C:\www\CheckRemoteDirty")
    wf = load(os.path.join(root, f"{a.project}_workflow.json"))
    repo = wf["workingDir"]
    ftp_cfg = load(wf["ftpConfig"] if os.path.isabs(wf["ftpConfig"]) else os.path.join(root, wf["ftpConfig"]))
    patterns = wf.get("excludePatterns", [])
    tag = wf.get("deployedTag", "latest-staging-deployed")
    goal = git(repo, "rev-parse", a.goal).decode().strip()

    deleted: set[str] = set()
    if a.files:
        paths = a.files
    else:
        base = a.base or tag
        out = git(repo, "diff", "--name-status", "--no-renames", f"{base}..{goal}").decode().splitlines()
        paths = []
        for line in out:
            status, _, p = line.partition("\t")
            if excluded(p, patterns):
                continue
            (deleted.add(p) if status.startswith("D") else paths.append(p))
    print(f"goal {goal[:8]}: {len(paths)} file(s) to compare, {len(deleted)} deletion(s) to confirm")

    ftp = connect(ftp_cfg, a.retries, 5.0)
    bad: list[str] = []
    unknown: list[str] = []
    for n, p in enumerate(paths, 1):
        want = git(repo, "show", f"{goal}:{p}")
        got = None
        for attempt in range(a.retries):
            try:
                got = fetch(ftp, p)
                break
            except Exception as exc:  # noqa: BLE001 - reconnect and retry this file
                print(f"  {p}: {exc}; reconnecting", file=sys.stderr)
                time.sleep(3.0)
                try:
                    ftp = connect(ftp_cfg, a.retries, 5.0)
                except SystemExit:
                    break
        if got is None:
            # either missing (550) or could not be read after retries; distinguish by one more explicit probe
            try:
                probe = fetch(ftp, p)
            except Exception:  # noqa: BLE001
                probe = False
            if probe is None:
                bad.append(p)
                print(f"[{n}/{len(paths)}] MISSING {p}")
            else:
                unknown.append(p)
                print(f"[{n}/{len(paths)}] UNREAD  {p}")
        elif got == want or got.replace(b"\r\n", b"\n") == want.replace(b"\r\n", b"\n"):
            print(f"[{n}/{len(paths)}] ok      {p}")
        else:
            bad.append(p)
            print(f"[{n}/{len(paths)}] DIFF    {p} (server {len(got)} bytes, git {len(want)} bytes)")
        time.sleep(a.delay)

    for p in sorted(deleted):
        try:
            still = fetch(ftp, p) is not None
        except Exception:  # noqa: BLE001
            unknown.append(p)
            continue
        if still:
            bad.append(p)
            print(f"DELETED-BUT-PRESENT {p}")
    try:
        ftp.quit()
    except Exception:  # noqa: BLE001
        pass

    if unknown:
        print(f"\nINCOMPLETE: {len(unknown)} file(s) could not be read (throttling?): re-run later. Nothing is claimed.")
        return 2
    if bad:
        print(f"\nMISMATCH: {len(bad)} file(s) differ or are missing:\n  " + "\n  ".join(bad))
        return 1
    print("\nALL FILES MATCH the goal commit.")
    if a.move_tag:
        mover = os.path.join(os.path.dirname(os.path.abspath(__file__)), "move_deployed_tag.py")
        subprocess.run([sys.executable, mover, "--repo", repo, "--commit", goal, "--tag", tag], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
