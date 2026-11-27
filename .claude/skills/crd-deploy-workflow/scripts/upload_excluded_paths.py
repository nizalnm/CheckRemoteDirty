"""Upload files that CheckRemoteDirty's built-in exclusions (dev/*, tests...) keep out of a deploy, for a pinned commit.
Usage: python upload_excluded_paths.py --base <old commit> --goal <deployed commit> --repo DIR --ftp-config PATH
Only replaces a server file when it is missing or equals the BASE version; reads each upload back to verify.
The file filter in the `keep` loop below is an example (migrations, dev/scripts, followups json): edit it per project."""
import argparse
import ftplib, json, subprocess, sys, fnmatch, time, io, os
ap = argparse.ArgumentParser(); ap.add_argument("--base", required=True); ap.add_argument("--goal", required=True)
ap.add_argument("--repo", required=True); ap.add_argument("--ftp-config", required=True)
a = ap.parse_args(); REPO, BASE, GOAL = a.repo, a.base, a.goal
cfg = json.load(open(a.ftp_config, encoding="utf-8"))
def git(*a, check=True):
    r = subprocess.run(["git", "-C", REPO, *a], capture_output=True)
    if check and r.returncode: raise RuntimeError(r.stderr.decode())
    return r.stdout
names = git("diff", "--name-only", "--diff-filter=AM", f"{BASE}..{GOAL}", "--", "dev").decode().split()
keep = []
for n in names:
    if fnmatch.fnmatch(n, "dev/db/migrations/*.sql") and not ("tracker" in n or "_cleanup_" in n): keep.append(n)
    elif fnmatch.fnmatch(n, "dev/scripts/*.php") or fnmatch.fnmatch(n, "dev/scripts/lib/*.php"): keep.append(n)
    elif n == "dev/db/migration_followups_backfill.json": keep.append(n)
norm = lambda b: b.replace(b"\r", b"").replace(b"\n", b"").replace(b" ", b"").replace(b"\t", b"")
def conn():
    for i in range(5):
        try:
            f = ftplib.FTP(cfg["host"], timeout=60); f.login(cfg["user"], cfg["password"]); return f
        except Exception as e:
            print("connect retry", e); time.sleep(3)
    sys.exit(2)
def retr(f, p):
    b = io.BytesIO()
    try: f.retrbinary("RETR " + p, b.write)
    except ftplib.error_perm as e:
        if str(e).startswith("550"): return None
        raise
    return b.getvalue()
def mkdirs(f, d):
    parts = d.split("/"); cur = ""
    for p in parts:
        cur = f"{cur}/{p}" if cur else p
        try: f.mkd(cur)
        except ftplib.error_perm: pass
f = conn(); up = skip = same = 0
for n in keep:
    new = git("show", f"{GOAL}:{n}")
    for attempt in range(4):
        try:
            cur = retr(f, n)
            if cur is not None and norm(cur) == norm(new): same += 1; print("at goal ", n); break
            if cur is not None:
                old = git("show", f"{BASE}:{n}", check=False)
                if not old or norm(cur) != norm(old):
                    skip += 1; print("SKIP (server differs from base and goal)", n); break
            mkdirs(f, os.path.dirname(n))
            f.storbinary("STOR " + n, io.BytesIO(new)); up += 1; print("uploaded", n)
            back = retr(f, n)
            assert back is not None and norm(back) == norm(new), "verify failed"
            break
        except Exception as e:
            print("retry", n, e); time.sleep(3)
            try: f.close()
            except Exception: pass
            f = conn()
    else:
        print("FAILED", n); sys.exit(1)
print(f"done: uploaded {up}, at goal {same}, skipped {skip}, of {len(keep)}")
sys.exit(1 if skip else 0)
