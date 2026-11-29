#!/usr/bin/env python3
import argparse
import subprocess
import hashlib
import os
import json
import ftplib
import datetime
import sys
import io
import fnmatch
import re
from pathlib import PurePosixPath
from ftplib import FTP_TLS

class Colors:
    HEADER = '\033[95m'
    OKBLUE = '\033[94m'
    OKGREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    BG_FAIL = '\033[41m'
    WHITE = '\033[97m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'
    UNDERLINE = '\033[4m'

def calculate_file_hash_and_size(filepath):
    """Calculates normalized MD5 hash (no CRLF) and raw size of a file."""
    hash_md5 = hashlib.md5()
    size = 0
    try:
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                # Normalize: Strip CR, LF, Space, and Tab to be whitespace-agnostic
                chunk_norm = chunk.replace(b'\r', b'').replace(b'\n', b'').replace(b' ', b'').replace(b'\t', b'')
                hash_md5.update(chunk_norm)
                size += len(chunk)
        return hash_md5.hexdigest(), size
    except FileNotFoundError:
        return None, None

def get_file_timestamp(filepath):
    """Returns the last modified timestamp of a file in ISO 8601 format."""
    try:
        timestamp = os.path.getmtime(filepath)
        return datetime.datetime.fromtimestamp(timestamp).isoformat()
    except FileNotFoundError:
        return None

DEFAULT_EXCLUDE_PATTERNS = (
    '.agent/*',
    '.agents/*',
    '.beads/*',
    '.ralph-tui/*',
    'tasks/*',
    '.githooks/*',
    '.github/*',
    '.crdignore',
    '.crd-trash/*',
    'dev/*',
    'tests/*',
    '*/tests/*',
    'scratch/*',
    '*.test.php',
    '*.test.js',
)

# Paths that are ALWAYS deployed even though a default exclusion (dev/*) would skip them: DB migrations for the primary
# (dev/db/migrations/*.sql) and the audit DB (dev/db/migrations/audit-trails/*.sql; fnmatch's '*' crosses '/'), because the
# live migration runner reads them from the server. Files whose path contains any DEFAULT_INCLUDE_OMIT_PATTERNS entry
# (tracker audit/replay records for the separate tracker DB) never get this bypass and stay excluded.
DEFAULT_INCLUDE_PATTERNS = (
    'dev/db/migrations/*.sql',
)
DEFAULT_INCLUDE_OMIT_PATTERNS = (
    '*tracker*',
)

def default_include_matches(rel_path):
    norm = normalize_rel_pattern(rel_path).lower()
    if any(fnmatch.fnmatch(norm, pat) for pat in DEFAULT_INCLUDE_OMIT_PATTERNS):
        return False
    return any(fnmatch.fnmatch(norm, pat) for pat in DEFAULT_INCLUDE_PATTERNS)

def normalize_rel_pattern(pattern):
    pat = pattern.strip().replace('\\', '/').strip('"')
    while pat.startswith('./'):
        pat = pat[2:]
    return pat.lstrip('/')

def _has_literal_chars(segment):
    cleaned = re.sub(r'\[[^\]]*\]|[*?]', '', segment)
    return any(c.isalnum() for c in cleaned)

def validate_bypass_pattern(raw_pattern, source="CLI"):
    raw = raw_pattern.strip().replace('\\', '/').strip('"')
    if any(seg == '..' for seg in raw.split('/')):
        raise ValueError(f"Invalid path traversal in bypass pattern '{raw_pattern}' ({source}).")
    pat = normalize_rel_pattern(raw_pattern)
    if not pat:
        raise ValueError(f"Empty exclusion bypass pattern in {source}.")

    trimmed = pat.rstrip('/')
    if not trimmed:
        raise ValueError(f"Catch-all bypass pattern '{raw_pattern}' is not allowed ({source}).")
    if pat.endswith('/') and '/' not in trimmed:
        raise ValueError(
            f"Bypass pattern '{raw_pattern}' ({source}) is too broad; list a specific file or nested path pattern."
        )

    has_glob = any(ch in trimmed for ch in ('*', '?', '['))
    if not has_glob:
        return pat

    if '/' not in trimmed:
        raise ValueError(
            f"Wildcard bypass pattern '{raw_pattern}' ({source}) must target a specific subdirectory path (e.g. 'dev/migrations/*.sql')."
        )
    parts = [seg for seg in trimmed.split('/') if seg]
    if len(parts) < 2 or not _has_literal_chars(parts[0]) or not _has_literal_chars(parts[-1]):
        raise ValueError(
            f"Wildcard bypass pattern '{raw_pattern}' ({source}) is too broad; specify concrete leading directory and filename pattern characters."
        )
    return pat

def path_matches_pattern(rel_path, pattern):
    norm = normalize_rel_pattern(rel_path)
    pat = normalize_rel_pattern(pattern)
    if not pat:
        return False
    if fnmatch.fnmatch(norm, pat):
        return True
    pat_dir = pat.rstrip('/')
    if pat_dir and (norm == pat_dir or norm.startswith(pat_dir + '/')):
        return True
    return False

path_matches_exclude = path_matches_pattern

def is_default_ignored(rel_path):
    return any(path_matches_pattern(rel_path, pat) for pat in DEFAULT_EXCLUDE_PATTERNS)

def load_crdignore(working_dir):
    exclude_patterns = []
    include_patterns = []
    seen_files = set()
    candidates = [working_dir]
    git_root = get_git_repo_root(working_dir)
    if git_root:
        candidates.append(git_root)
    for base_dir in candidates:
        ignore_path = os.path.abspath(os.path.join(base_dir, '.crdignore'))
        ignore_key = os.path.normcase(ignore_path)
        if ignore_key in seen_files or not os.path.isfile(ignore_path):
            continue
        seen_files.add(ignore_key)
        try:
            with open(ignore_path, 'r', encoding='utf-8') as f:
                for line_no, raw_line in enumerate(f, 1):
                    line = raw_line.strip()
                    if not line or line.startswith('#'):
                        continue
                    if line.startswith('!'):
                        inc = validate_bypass_pattern(line[1:], source=f"{ignore_path}:{line_no}")
                        include_patterns.append(inc)
                    else:
                        exclude_patterns.append(line)
        except OSError as e:
            print(f"Warning: could not read {ignore_path}: {e}")
    return exclude_patterns, include_patterns

def build_exclusion_rules(working_dir, cli_excludes=None, cli_includes=None):
    repo_excludes, repo_includes = load_crdignore(working_dir)
    excludes = list(DEFAULT_EXCLUDE_PATTERNS) + repo_excludes
    for pat in (cli_excludes or []):
        stripped = (pat or '').strip()
        if stripped.startswith('!'):
            raise ValueError(f"Negated pattern '{pat}' is not valid in --exclude; use --include instead.")
        if stripped:
            excludes.append(stripped)

    includes = list(repo_includes)
    for pat in (cli_includes or []):
        includes.append(validate_bypass_pattern(pat, source="--include"))

    dedup_excludes = list(dict.fromkeys(excludes))
    dedup_includes = list(dict.fromkeys(includes))
    return dedup_excludes, dedup_includes

def filter_excluded_paths(paths, exclude_patterns=DEFAULT_EXCLUDE_PATTERNS, include_patterns=()):
    if not paths:
        return [], 0, []
    kept = []
    skipped = 0
    bypassed = []
    for p in paths:
        is_excluded = any(path_matches_pattern(p, pat) for pat in exclude_patterns)
        if not is_excluded:
            kept.append(p)
        elif default_include_matches(p) or any(path_matches_pattern(p, pat) for pat in include_patterns):
            kept.append(p)
            bypassed.append(p)
        else:
            skipped += 1
    return kept, skipped, bypassed

def get_git_repo_root(working_dir):
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=working_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True
        )
        return os.path.abspath(result.stdout.strip())
    except Exception:
        return None

def adjust_paths_to_working_dir(paths, working_dir):
    git_root = get_git_repo_root(working_dir)
    if not git_root:
        return paths
    
    try:
        rel_sub = os.path.relpath(os.path.abspath(working_dir), git_root)
        if rel_sub == '.' or rel_sub == './' or not rel_sub:
            return paths
        rel_sub = rel_sub.replace('\\', '/')
    except Exception:
        return paths
        
    adjusted_paths = []
    prefix = rel_sub + '/'
    for p in paths:
        p_norm = p.replace('\\', '/')
        if p_norm.startswith(prefix):
            adjusted_paths.append(p_norm[len(prefix):])
    return adjusted_paths

def apply_exclusions_with_report(paths, exclude_patterns, include_patterns, label="file(s)", extra_note=""):
    kept, skipped, bypassed = filter_excluded_paths(paths, exclude_patterns, include_patterns)
    if skipped:
        suffix = f" {extra_note}" if extra_note else ""
        print(f"Excluded {skipped} {label} matching default / .crdignore / --exclude rule(s){suffix}.")
    if bypassed:
        print(f"Bypassed exclusions for {len(bypassed)} {label} via explicit include pattern(s): {', '.join(bypassed)}")
    return kept, skipped, bypassed

def get_git_dirty_files(working_dir, apply_default_filters=True, exclude_patterns=DEFAULT_EXCLUDE_PATTERNS, include_patterns=()):
    """
    Returns a list of relative file paths that are dirty (modified/added) 
    in the git repository at working_dir.
    """
    try:
        # Check for both modified and untracked files
        # -uall shows untracked files
        result = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=working_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True
        )
        
        dirty_files = []
        for line in result.stdout.splitlines():
            # git status --porcelain format: XY PATH
            # X = index status, Y = work tree status
            # We care about the path, which starts at index 3
            if len(line) > 3:
                # Handle potential quoting in paths
                path = line[3:].strip('"')
                dirty_files.append(path)
                
        adjusted = adjust_paths_to_working_dir(dirty_files, working_dir)
        if not apply_default_filters:
            return adjusted
        kept, _, _ = filter_excluded_paths(adjusted, exclude_patterns, include_patterns)
        return kept
    except subprocess.CalledProcessError as e:
        print(f"Error running git status: {e.stderr}")
        sys.exit(1)
    except FileNotFoundError:
        print("Error: 'git' command not found. Please ensure git is installed.")
        sys.exit(1)

def get_git_file_content(repo_path, rel_path, commit_ref="HEAD"):
    """
    Returns the content of the file at rel_path from commit_ref (default HEAD) in the repo at repo_path.
    Returns None if file is not in that commit.
    """
    try:
        # Use simple forward slashes for git pathspec
        git_path = rel_path.replace('\\', '/')
        if not git_path.startswith('./'):
            git_path = './' + git_path
        result = subprocess.run(
            ["git", "show", f"{commit_ref}:{git_path}"],
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
        return result.stdout
    except subprocess.CalledProcessError:
        return None

def get_git_file_timestamp(repo_path, rel_path, commit_ref="HEAD"):
    """
    Returns the commit timestamp of the file at rel_path from commit_ref (default HEAD) in ISO 8601 format.
    Returns None if file is not in that commit.
    """
    try:
        git_path = rel_path.replace('\\', '/')
        # -1 means last commit, %aI is ISO 8601 author date
        result = subprocess.run(
            ["git", "log", "-1", "--format=%aI", commit_ref, "--", git_path],
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError:
        return None

def find_matching_ancestor_commit(repo_path, rel_path, remote_hash, remote_mtime_str):
    """
    If remote_hash matches an ancestor git commit of rel_path AND remote_mtime is older
    than HEAD's latest commit timestamp for rel_path, return the short commit hash.
    Returns None otherwise.
    """
    if not repo_path or not remote_hash or not remote_mtime_str:
        return None
    try:
        remote_epoch = datetime.datetime.strptime(
            remote_mtime_str[:19], "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None

    git_path = rel_path.replace('\\', '/')
    if git_path.startswith('./'):
        git_path = git_path[2:]

    try:
        log_res = subprocess.run(
            ["git", "log", "--format=%H %ct", "HEAD", "--", git_path],
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True
        )
    except subprocess.CalledProcessError:
        return None

    lines = [ln.strip() for ln in log_res.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None

    try:
        head_ts = int(lines[0].split()[1])
    except (IndexError, ValueError):
        return None

    if remote_epoch >= head_ts:
        return None

    ancestors = []
    for ln in lines[1:]:
        parts = ln.split()
        if parts:
            ancestors.append(parts[0])
    if not ancestors:
        return None

    spec_input = "".join(f"{c}:{git_path}\n" for c in ancestors).encode("utf-8")
    try:
        proc = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=repo_path,
            input=spec_input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
    except subprocess.CalledProcessError:
        return None

    buf = proc.stdout
    pos = 0
    buf_len = len(buf)
    idx = 0
    while pos < buf_len and idx < len(ancestors):
        nl = buf.find(b"\n", pos)
        if nl == -1:
            break
        header = buf[pos:nl].decode("utf-8", errors="replace").strip()
        pos = nl + 1
        commit_sha = ancestors[idx]
        idx += 1
        if header.endswith(" missing"):
            continue
        parts = header.split()
        if len(parts) < 3 or parts[1] != "blob":
            continue
        size = int(parts[2])
        blob = buf[pos:pos + size]
        pos += size + 1  # skip trailing LF after blob
        norm = blob.replace(b'\r', b'').replace(b'\n', b'').replace(b' ', b'').replace(b'\t', b'')
        if hashlib.md5(norm).hexdigest() == remote_hash:
            return commit_sha[:7]

    return None

def resolve_git_commit(repo_path, commit_ref="HEAD"):
    """
    Resolve a ref (branch/tag/HEAD/short-sha) to its full 40-char commit SHA.
    Recorded at deploy time so a later conflict has an exact, retrievable base
    for a 3-way merge (git merge-file base local remote). Returns None on error.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", commit_ref],
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True
        )
        sha = result.stdout.strip()
        return sha or None
    except subprocess.CalledProcessError:
        return None

def get_files_changed_in_commit(repo_path, commit_hash, apply_default_filters=True, exclude_patterns=DEFAULT_EXCLUDE_PATTERNS, include_patterns=()):
    """
    Returns (changed_files, deleted_files) for the specified commit_hash (a
    single commit or an A..B range). changed_files = added/modified/copied,
    exactly what this used to return alone. deleted_files is new: paths git
    says no longer exist at the target - previously invisible to this tool
    entirely, since --name-only silently drops removed paths. --no-renames
    is deliberate: without it a rename can show as a single R-status line
    this parser doesn't understand, and (more importantly) it would hide a
    real deletion at the old path behind what looks like just a move -
    treating a rename as a plain delete + add is the conservative, correct
    choice for a tool whose delete path now does something to the remote.
    """
    try:
        if ".." in commit_hash:
            # Handle ranges (e.g., A..B) nicely to just get the net diff
            result = subprocess.run(
                ["git", "diff", "--no-renames", "--name-status", commit_hash],
                cwd=repo_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True
            )
        else:
            result = subprocess.run(
                ["git", "diff-tree", "--no-commit-id", "--no-renames", "--name-status", "-r", "-m", commit_hash],
                cwd=repo_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True
            )

        changed_files = []
        deleted_files = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            # `git diff --name-status` lines are "<STATUS>\t<path>" (tab-separated).
            parts = line.split('\t')
            if len(parts) < 2:
                continue
            status, path = parts[0], parts[-1]
            clean_path = path.strip('"')
            if status.startswith('D'):
                deleted_files.append(clean_path)
            else:
                changed_files.append(clean_path)
        changed_rel = adjust_paths_to_working_dir(changed_files, repo_path)
        deleted_rel = adjust_paths_to_working_dir(deleted_files, repo_path)
        if not apply_default_filters:
            return changed_rel, deleted_rel
        kept_changed, _, _ = filter_excluded_paths(changed_rel, exclude_patterns, include_patterns)
        kept_deleted, _, _ = filter_excluded_paths(deleted_rel, exclude_patterns, include_patterns)
        return kept_changed, kept_deleted
    except subprocess.CalledProcessError as e:
        print(f"Error getting files from commit {commit_hash}: {e.stderr}")
        return [], []

def load_json(filepath):
    if not os.path.exists(filepath):
        return None
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return json.load(f)
    except json.JSONDecodeError:
        return None

def save_json(filepath, data):
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=4)

def ensure_remote_dirs(ftp, remote_file_path):
    """
    Recursively ensures that the directory hierarchy for remote_file_path exists.
    """
    directory = os.path.dirname(remote_file_path)
    if not directory or directory == '.':
        return

    # Normalize path separators
    directory = directory.replace('\\', '/')
    parts = directory.split('/')
    
    # Save current directory
    try:
        original_pwd = ftp.pwd()
    except ftplib.error_perm:
        # Fallback if PWD fails? Should not happen on standard FTP.
        original_pwd = '/' 

    try:
        # If absolute path, start from root
        if remote_file_path.startswith('/'):
            ftp.cwd('/')
        
        for part in parts:
            if not part: continue # Empty part from leading slash or double slashes
            
            try:
                ftp.cwd(part)
            except ftplib.error_perm:
                # Directory probably doesn't exist, try to create it
                try:
                    ftp.mkd(part)
                    ftp.cwd(part)
                    print(f"[MkDir: {part}]", end=" ") # Feedback
                except ftplib.error_perm as e:
                    # Could be permission invalid or already exists but CWD failed?
                    # Retrying CWD one last time?
                    try:
                        ftp.cwd(part)
                    except:
                        raise Exception(f"Could not create/enter directory: {part} ({e})")

    except Exception as e:
        print(f"Error ensuring remote directories: {e}", end=" ")
        # We don't exit, we let storbinary try and fail if it must
    finally:
        try:
            ftp.cwd(original_pwd)
        except:
            pass


def connect_ftp(config):
    """
    Connects to FTP server using config.
    """
    ftp = FTP_TLS()
    # Socket timeout for control AND data connections: a silently dropped reply must fail fast, not hang the run.
    ftp.connect(config['host'], config.get('port', 21), timeout=config.get('timeout', 60))
    ftp.login(config['user'], config['password'])
    ftp.prot_p() # Secure data connection
    return ftp

def compare_with_ftp(ftp_config_path, file_data_list, check_size_only=False, deploy_on_clean=False, working_dir=None, hash_file_path=None, baseline_hash_ref=None):
    """
    Compares local files (from hash file or git status) with remote FTP files.
    """
    config = load_json(ftp_config_path)
    if not config:
        print(f"Error: Could not load FTP config from {ftp_config_path}")
        return

    try:
        ftp = connect_ftp(config)
        remote_root = config.get('remote_root', '/')
        
        script_dir = os.path.dirname(os.path.abspath(__file__))
        project_name = os.path.basename(working_dir)
        backup_dir = os.path.join(script_dir, "backups", project_name)
        
        # Calculate dynamic column width
        max_path_len = max([len(item['path']) for item in file_data_list]) if file_data_list else 40
        col_width = max(40, max_path_len + 2)
        
        print("\n--- FTP Comparison Results ---")
        print(f"{'File':<{col_width}} | {'Status':<15} | {'Details':<30}")
        print("-" * (col_width + 15 + 30 + 6)) # Sum of widths + separators

        deployable_candidates = [] if deploy_on_clean else None
        updates_to_save = False
        
        counts = {
            "MATCH GOAL": 0,
            "MATCH BASELINE": 0,
            "DIFF HASH": 0,
            "MISSING": 0,
            "DIFF SIZE": 0,
            "MATCH (Size)": 0,
            "MISSING/UNK": 0,
            "LOCAL MISMATCH": 0
        }
        
        # Phase 1 Summary
        total_files = len(file_data_list)
        decisions = [i.get('local_integrity_decision') for i in file_data_list]
        mismatched_count = len([i for i in decisions if i is not None])
        git_count = decisions.count('git_version')
        local_override_count = decisions.count('use_local')
        
        summary_parts = []
        if git_count > 0 and local_override_count > 0:
            summary_parts.append(f"using {local_override_count} local, {git_count} git")
        elif git_count > 0:
            summary_parts.append("using git")
        elif local_override_count > 0:
            summary_parts.append("using local")
        else:
            summary_parts.append("all clean")

        summary_str = ", ".join(summary_parts)
        print(f"\nDeployment Goals: {total_files} files ({mismatched_count} diff local vs git, {summary_str})")



        conflict_backups = []
        bulk_list_mode = False
        bulk_replace_mode = False

        for item in file_data_list:
            rel_path = item['path'].replace('\\', '/')
            remote_path = f"{remote_root}/{rel_path}".replace('//', '/')
            
            # Support both old schema (hash/timestamp) and new (git_hash/local_hash/etc)
            # Fallback for old schema files
            local_hash = item.get('local_hash', item.get('hash', 'N/A'))
            git_hash = item.get('git_hash', 'N/A')
            local_ts = item.get('local_ts', item.get('timestamp', 'N/A'))
            local_size = item.get('local_size', item.get('size', None))
            is_local_git_mismatch = (local_hash != "N/A" and git_hash != "N/A" and local_hash != git_hash)
            
            # Check if file exists remotely and get basic info
            remote_size = None
            remote_mtime = None
            remote_hash = None # Requires download
            
            try:
                # Try to get size
                remote_size = ftp.size(remote_path)
                
                # Check Size Only logic
                if check_size_only:
                    if local_size is not None and remote_size is not None:
                        if local_size != remote_size:
                            print(f"{rel_path:<{col_width}} | {'DIFF SIZE':<15} | Local: {local_size} vs Remote: {remote_size} (Hint: possible line-ending diff)")
                        else:
                            print(f"{rel_path:<{col_width}} | {'MATCH (Size)':<15} | Size: {local_size}")
                    else:
                         print(f"{rel_path:<{col_width}} | {'MISSING/UNK':<15} | Cannot compare size")
                    
                    # Skip hash check
                    continue

                # Try to get modification time (MDTM yyyyMMddHHmmss)
                mdtm_resp = ftp.voidcmd(f"MDTM {remote_path}")
                if mdtm_resp.startswith('213'):
                     # Parse YYYYMMDDHHMMSS -> YYYY-MM-DD HH:MM:SS
                     raw = mdtm_resp.split()[1]
                     if len(raw) >= 14:
                        remote_mtime = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]} {raw[8:10]}:{raw[10:12]}:{raw[12:14]}"
                     else:
                        remote_mtime = raw

                # Format Local Timestamp (ISO) for display
                # usually "YYYY-MM-DDTHH:MM:SS.ssssss" -> "YYYY-MM-DD HH:MM:SS"
                local_ts_display = local_ts.replace('T', ' ')[:19] if local_ts != 'N/A' else 'N/A'
                
                # Timestamp Comparison Operator
                ts_op = "?"
                if local_ts_display != 'N/A' and remote_mtime:
                    if local_ts_display > remote_mtime:
                        ts_op = ">" # Local is newer
                    elif local_ts_display < remote_mtime:
                        ts_op = "<" # Remote is newer
                    else:
                        ts_op = "=" # Same time
                
                # Check hash (Standard mode) with Normalization
                h_md5 = hashlib.md5()
                def handle_binary(more_data):
                    # Normalize: Strip CR, LF, Space, and Tab
                    chunk_norm = more_data.replace(b'\r', b'').replace(b'\n', b'').replace(b' ', b'').replace(b'\t', b'')
                    h_md5.update(chunk_norm)

                ftp.retrbinary(f"RETR {remote_path}", handle_binary)
                remote_hash = h_md5.hexdigest()

                status = ""
                details = ""
                
                # Status Determination Logic
                
                # 1. Determine "Goal Hash"
                # If git_version selected, goal is Git. Otherwise goal is Local.
                if item.get('local_integrity_decision') == 'git_version':
                    goal_hash = git_hash
                else:
                    goal_hash = local_hash
                
                # 2. MATCH GOAL (matches intended source)
                if remote_hash == goal_hash:
                     status = "MATCH GOAL"
                else:
                    # 3. MATCH BASELINE (matches any baseline)
                    last_deploy_hash = item.get('my_remote', {}).get('hash')
                    is_baseline_match = False
                    
                    # Check git commit baseline (if not already the goal)
                    if git_hash != "N/A" and remote_hash == git_hash:
                        is_baseline_match = True
                    # Check last deploy baseline
                    elif last_deploy_hash and remote_hash == last_deploy_hash:
                        is_baseline_match = True
                    # Check custom baseline hash ref
                    elif baseline_hash_ref:
                        baseline_content = get_git_file_content(working_dir, rel_path, baseline_hash_ref)
                        if baseline_content is not None:
                             norm_base = baseline_content.replace(b'\r', b'').replace(b'\n', b'').replace(b' ', b'').replace(b'\t', b'')
                             baseline_md5 = hashlib.md5(norm_base).hexdigest()
                             if remote_hash == baseline_md5:
                                 is_baseline_match = True
                    
                    if is_baseline_match:
                        status = "MATCH BASELINE"
                        details += " (Safe, matches baseline/commit/last-deploy)"
                    else:
                        matched_ancestor = find_matching_ancestor_commit(working_dir, rel_path, remote_hash, remote_mtime)
                        if matched_ancestor:
                            status = "MATCH BASELINE"
                            details += f" (Safe, matches ancestor {matched_ancestor})"
                        else:
                            status = "DIFF HASH"

                # Add Timestamps to Details
                details += f"[L: {local_ts_display} {ts_op} R: {remote_mtime or 'N/A'}]"
                
                if is_local_git_mismatch and not item.get('local_integrity_decision'):
                     details += f" {Colors.FAIL}[LOCAL MISMATCH]{Colors.ENDC}"
                     counts["LOCAL MISMATCH"] += 1
                
            except ftplib.error_perm as e:
                status = "MISSING"
                error_msg = str(e)
                if "550" in error_msg:
                    details = "" # Suppress expected 550 error
                else:
                    details = f"Remote error: {error_msg}"
                remote_hash = "N/A"

            print(f"{rel_path:<{col_width}} | {status:<15} | {details}")
            
            # Update counts
            if status in counts:
                counts[status] += 1
            else:
                # Handle unexpected statuses or grouping
                counts[status] = counts.get(status, 0) + 1

            # Collect candidates for deployment
            if deploy_on_clean:
                # Safe conditions:
                # 1. MATCH GOAL: Remote already matches what we want to deploy -> SKIP
                # 2. MATCH BASELINE: Remote is safe to overwrite -> DEPLOY
                # 3. MISSING: Remote file doesn't exist -> DEPLOY
                #
                # Unsafe Condition:
                # DIFF HASH: Remote matches neither (Potential unknown change) -> UNSAFE
                
                if status == "MATCH GOAL":
                    print(f"Skipping {rel_path} (Already matches goal)")
                    # Auto-seed persistence if needed
                    item['my_remote'] = {
                        "hash": goal_hash, 
                        "timestamp": datetime.datetime.now().isoformat()
                    }
                    updates_to_save = True
                    continue
                
                if status == "DIFF HASH":
                    if bulk_list_mode:
                        user_input = 'list' # Auto-select list behavior
                    elif bulk_replace_mode:
                        user_input = 'replace'
                    else:
                        # Check for existing backup
                        backup_exists = False
                        ts_suffix = remote_mtime.replace(':', '').replace(' ', '_').replace('-', '') if remote_mtime else None
                        if ts_suffix:
                            backup_file_dir = os.path.join(backup_dir, os.path.dirname(rel_path))
                            backup_filename_std = f"{os.path.basename(rel_path)}.{ts_suffix}"
                            backup_filename_conflict = f"{os.path.basename(rel_path)}.{ts_suffix}.conflict_bk"
                            
                            path_std = os.path.join(backup_file_dir, backup_filename_std)
                            path_conflict = os.path.join(backup_file_dir, backup_filename_conflict)
                            
                            if os.path.exists(path_std) or os.path.exists(path_conflict):
                                backup_exists = True
                        
                        conflict_msg = f"!! CONFLICT: {rel_path} differs from remote (DIFF HASH)."
                        if backup_exists:
                            print(f"{conflict_msg} Backup already exists for this modified timestamp.")
                        else:
                            print(conflict_msg)
                            print(f"{Colors.BG_FAIL}{Colors.WHITE} No local backup file exists for the modified timestamp. If you have backed up recently, this might mean the remote file has been modified by someone else. Replacing the remote file might cause irrecoverable loss of their edit. Advisable to keep remote file first for careful backup and merging {Colors.ENDC}")
                        
                        user_input = input(f"   Type '[r]' replace, '[ra]' replace all, '[k]' keep, '[l]' list, or Enter to abort: ").strip().lower()

                    if user_input in ['ra', 'replace all']:
                        bulk_replace_mode = True
                        user_input = 'replace'
                    
                    if user_input in ['r', 'replace']:
                        user_input = 'replace'

                    if user_input in ['k', 'keep']:
                        user_input = 'keep'

                    if user_input == 'replace':
                        deployable_candidates.append({
                            "item_ref": item,
                            "rel_path": rel_path,
                            "remote_path": remote_path,
                            "status": "FORCE REPLACE",
                            "local_path": os.path.join(working_dir, rel_path),
                            "remote_mtime": remote_mtime,
                            "remote_size": remote_size
                        })
                        print(f"   >> Marked for REPLACEMENT (Remote will be backed up during deployment).")

                    elif user_input in ['keep', 'list', 'l']:
                        if user_input in ['list', 'l']:
                            bulk_list_mode = True
                            deployable_candidates = None # Abort deployment
                        
                        # Backup remote file logic
                        try:
                            backup_file_dir = os.path.join(backup_dir, os.path.dirname(rel_path))
                            os.makedirs(backup_file_dir, exist_ok=True)
                            
                            ts_suffix = remote_mtime.replace(':', '').replace(' ', '_').replace('-', '') if remote_mtime else datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                            backup_filename = f"{os.path.basename(rel_path)}.{ts_suffix}.conflict_bk"
                            backup_full_path = os.path.join(backup_file_dir, backup_filename)
                            
                            if not os.path.exists(backup_full_path): # Avoid re-downloading if we loop
                                print(f"   >> Downloading conflict backup to {backup_full_path} ...", end=" ")
                                with open(backup_full_path, 'wb') as f_bk:
                                    ftp.retrbinary(f"RETR {remote_path}", f_bk.write)
                                print("Done.")
                            else:
                                print(f"   >> Backup already exists at {backup_full_path}")

                            # Accountable handoff: write a sidecar recording exactly what
                            # diverged and, when known, the git commit to use as the 3-way
                            # merge base. Additive + best-effort: never blocks the deploy,
                            # and the .meta.json name can't be mistaken for a .conflict_bk.
                            try:
                                last_deploy = item.get('my_remote', {}) or {}
                                base_ref = baseline_hash_ref or last_deploy.get('deployed_commit')
                                meta = {
                                    "schema": "crd-conflict-meta/1",
                                    "rel_path": rel_path.replace('\\', '/'),
                                    "conflict_backup": os.path.basename(backup_full_path),
                                    "detected_at": datetime.datetime.now().isoformat(),
                                    "remote_mtime": remote_mtime,
                                    "hashes": {
                                        "local": local_hash,
                                        "git": git_hash,
                                        "remote": remote_hash,
                                        "goal": goal_hash,
                                    },
                                    "baseline": {
                                        # exact commit to pull the 3-way base from, if known
                                        "merge_base_ref": base_ref,
                                        "git_baseline_ref": baseline_hash_ref,
                                        "last_deploy_commit": last_deploy.get('deployed_commit'),
                                        "last_deploy_hash": last_deploy.get('hash'),
                                    },
                                    "merge_hint": (
                                        "3-way: git show {ref}:{path} > base; "
                                        "git merge-file <local> base <conflict_bk>. "
                                        "Falls back to 2-way if merge_base_ref is null."
                                    ).format(ref=base_ref or "<baseline>", path=rel_path.replace('\\', '/')),
                                }
                                with open(backup_full_path + ".meta.json", 'w', encoding='utf-8') as f_meta:
                                    json.dump(meta, f_meta, indent=2)
                            except Exception as meta_err:
                                print(f"   >> (note: could not write conflict sidecar: {meta_err})")

                            if user_input in ['list', 'l'] or bulk_list_mode:
                                conflict_backups.append(backup_full_path)

                        except Exception as e:
                            print(f"\n   >> Backup failed: {e}")
                        
                        if bulk_list_mode:
                            print(f"   >> Listed (Skipping deployment).")
                        else:
                            print(f"   >> Skipped (Remote kept unchanged).")

                    else:
                        print("   >> Aborting deployment.")
                        deployable_candidates = None 
                        break 

                if status in ["MATCH GIT", "MATCH LAST UPDATE", "MATCH BASELINE", "MISSING"]:
                    # Check for LOCAL <> GIT mismatches (Safety Check) using pre-calculated flag
                    commit_ref = item.get('commit_ref', "HEAD") # Default if missing
                    
                    if deployable_candidates is not None:
                        deployable_candidates.append({
                            "item_ref": item, # Reference to mutable item dict for updating my_remote
                            "rel_path": rel_path,
                            "remote_path": remote_path,
                            "status": status,
                            "local_path": os.path.join(working_dir, rel_path),
                            "remote_mtime": remote_mtime, # for backup suffix
                            "remote_size": remote_size,
                            "local_git_mismatch": is_local_git_mismatch,
                            "git_hash": git_hash,
                            "local_hash": local_hash,
                            "commit_ref": commit_ref,
                            "use_git_content": (item.get('local_integrity_decision') == 'git_version'),
                            "temp_git_path": item.get('temp_git_path')
                        })
        
        # End of comparison loop
        
        if conflict_backups:
            print(f"\n{Colors.WARNING}--- Backup Manifest (Conflicted Files) ---{Colors.ENDC}")
            print(f"The following remote files were backed up for manual merging:")
            for bk_path in conflict_backups:
                print(f"- {bk_path}")
            print("-" * 60)
            drift_marker = os.environ.get("CRD_DRIFT_MARKER")
            if drift_marker:
                try:
                    with open(drift_marker, "w", encoding="utf-8") as mf:
                        mf.write("1")
                except OSError:
                    pass

        print("-" * (col_width + 15 + 30 + 6))
        print("Summary:")
        total_files = len(file_data_list)
        for stat, count in counts.items():
            if count > 0:
                print(f"  {stat:<20}: {count}/{total_files}")

        
        if deploy_on_clean and deployable_candidates is not None:
            # All checks passed
            if not deployable_candidates:
                 print("\nNo files to deploy.")
                 ftp.quit()
                 return

            print(f"\nAll {len(deployable_candidates)} remote files are clean (match HEAD or missing).")
            
            # Sub-Phase: Local Mismatch Safety Warning
            mismatched_candidates = [c for c in deployable_candidates if c.get('local_git_mismatch') and not c['item_ref'].get('local_integrity_decision')]
            if mismatched_candidates:
                print(f"\n{Colors.WARNING}--- WARNING: Deploying files with Uncommitted Local Changes ---{Colors.ENDC}")
                print(f"The following files differ from Git {args.gitCommitHash or 'HEAD'}:")
                for c in mismatched_candidates:
                    print(f" - {c['rel_path']} (Git: {c['git_hash'][:8]} vs Local: {c['local_hash'][:8]})")
                
                confirm = input("\nProceed anyway? (y/N): ").strip().lower()
                if confirm != 'y':
                    print("Aborting deployment.")
                    ftp.quit()
                    return

            response = input("Proceed with deployment? (Y/n): ").strip()
            if response in ['Y', 'y', '']:
                print("\nStarting deployment...")
                print(f"Backups will be stored in: {backup_dir}")
                
                failed_deploys = []

                for item in deployable_candidates:
                    rel_path = item['rel_path']
                    remote_path = item['remote_path']
                    local_path = item['local_path']
                    
                    try:
                        # 1. Backup if exists
                        if item['status'] != "MISSING":
                            # Create nested dirs in backup folder
                            backup_file_dir = os.path.join(backup_dir, os.path.dirname(rel_path))
                            os.makedirs(backup_file_dir, exist_ok=True)
                            
                            # Construct backup filename
                            # Append remote timestamp if available, else standard fallback
                            ts_suffix = item['remote_mtime'].replace(':', '').replace(' ', '_').replace('-', '') if item['remote_mtime'] else datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                            backup_filename = f"{os.path.basename(rel_path)}.{ts_suffix}"
                            backup_full_path = os.path.join(backup_file_dir, backup_filename)
                            
                            print(f"Backing up {rel_path} -> {backup_full_path} ...", end=" ")
                            with open(backup_full_path, 'wb') as f_bk:
                                ftp.retrbinary(f"RETR {remote_path}", f_bk.write)
                            
                            # Verify Backup Integrity
                            backup_size = os.path.getsize(backup_full_path)
                            if item['remote_size'] is not None and backup_size != item['remote_size']:
                                raise Exception(f"Backup verification failed: Size mismatch (Remote: {item['remote_size']}, Backup: {backup_size})")
                            
                            print("Done (Verified).")

                        # 2. Upload
                        print(f"Uploading {rel_path} ...", end=" ")
                        
                        # Ensure directories exist
                        ensure_remote_dirs(ftp, remote_path)
                        
                        if item.get('use_git_content'):
                             # Use Git Content from Temp Path (Safe/Immutable)
                             git_temp_path = item.get('temp_git_path')
                             if not git_temp_path or not os.path.exists(git_temp_path):
                                  raise Exception(f"Git temporary content missing for {rel_path}. Please re-run check.")
                             
                             with open(git_temp_path, 'rb') as f_up:
                                 ftp.storbinary(f"STOR {remote_path}", f_up)
                             print(f"Done (from {item.get('commit_ref', 'Git Commit')}).")
                        else:
                             with open(local_path, 'rb') as f_up:
                                 ftp.storbinary(f"STOR {remote_path}", f_up)
                             print("Done.")
                        
                        # 3. Verification & Retry
                        max_retries = 3
                        verified = False
                        for attempt in range(max_retries + 1):
                             # Calculate remote hash again
                             h_check = hashlib.md5()
                             def handle_check(data):
                                 chunk_norm = data.replace(b'\r', b'').replace(b'\n', b'').replace(b' ', b'').replace(b'\t', b'')
                                 h_check.update(chunk_norm)
                             
                             ftp.retrbinary(f"RETR {remote_path}", handle_check)
                             remote_check_hash = h_check.hexdigest()
                             
                             # Calculate expected hash from local file again (fresh read)
                             # We can use the hash from inputs, assuming local file didn't change mid-script
                             # But best to be safe and re-read local or trust pre-calc.
                             # Let's trust the one we just uploaded based on file content.
                             
                             # Re-calculate local hash for verification
                             h_local_check = hashlib.md5()
                             with open(local_path, "rb") as f_re:
                                 for chunk in iter(lambda: f_re.read(4096), b""):
                                     chunk_norm = chunk.replace(b'\r', b'').replace(b'\n', b'').replace(b' ', b'').replace(b'\t', b'')
                                     h_local_check.update(chunk_norm)
                             local_check_hash = h_local_check.hexdigest()

                             if remote_check_hash == local_check_hash:
                                 verified = True
                                 print(f"Verified.")
                                 break
                             else:
                                 if attempt < max_retries:
                                     print(f"\nVerification FAILED (Attempt {attempt+1}/{max_retries}). Retrying upload...", end=" ")
                                     # Retry upload
                                     with open(local_path, 'rb') as f_up:
                                        ftp.storbinary(f"STOR {remote_path}", f_up)
                                     print("Uploaded. Verifying...", end=" ")
                                 else:
                                     print("\nVerification FAILED after all retries.")
                        
                        if not verified:
                           failed_deploys.append(rel_path)
                        else:
                            # Update persistence data on success. Record the commit
                            # this deploy corresponds to (deployed_commit) so a future
                            # conflict on this file has an exact 3-way merge base even
                            # when no --gitBaselineHash is passed. deployed_from notes
                            # whether the bytes came from the commit or an uncommitted
                            # local edit (in which case the commit is an approximate base).
                            deployed_from = 'git' if item.get('use_git_content') else 'local'
                            deployed_commit = resolve_git_commit(working_dir, item.get('commit_ref', 'HEAD'))
                            item['item_ref']['my_remote'] = {
                                "hash": local_check_hash,
                                "timestamp": datetime.datetime.now().isoformat(),
                                "deployed_commit": deployed_commit,
                                "deployed_from": deployed_from,
                            }
                            updates_to_save = True

                    except Exception as e:
                        print(f"\nError processing {rel_path}: {e}")
                        failed_deploys.append(rel_path)
                
                if failed_deploys:
                    print("\nWARNING: Some files failed to deploy or verify correctly:")
                    for fp in failed_deploys:
                        print(f" - {fp}")
                else:
                    print("\nDeployment completed successfully.")
                
                # Save persistence update if changes occurred
                if updates_to_save and hash_file_path:
                    try:
                        save_json(hash_file_path, file_data_list)
                        print(f"Updated hashfile {hash_file_path} with new remote states.")
                    except Exception as e:
                         print(f"Warning: Failed to save updated hashfile: {e}")
            
            # Also save if we are just checking (no deploy flag) but found MATCH LOCAL updates
            elif updates_to_save and hash_file_path:
                try:
                    save_json(hash_file_path, file_data_list)
                    print(f"Updated persistence data in hashfile {hash_file_path}.")
                except Exception as e:
                     print(f"Warning: Failed to save updated hashfile: {e}")

            else:
                print("Deployment cancelled by user.")
        
        elif deploy_on_clean and deployable_candidates is None:
             print("\nDeployment ABORTED. Not all remote files are clean (match HEAD or missing).")

        ftp.quit()

    except Exception as e:
        print(f"FTP Error: {e}")

# ---------------------------------------------------------------------------
# Deletion support (docs/deletion-support-proposal.md). Three deliberately
# separate code paths - quarantine (soft delete), restore, purge (hard
# delete) - each its own FTP connection, never sharing state with the normal
# upload flow above. See the proposal doc for the full reasoning; the short
# version: every other operation here is recoverable by re-running against
# git, a delete is the one operation whose failure mode is data loss, so it
# gets its own, stricter rules throughout.
# ---------------------------------------------------------------------------

PROTECTED_BASENAMES = {'.htaccess', 'web.config', '.env'}

def is_path_protected(rel_path):
    """
    Hard, non-configurable delete denylist - checked before anything else in
    the quarantine/restore/purge paths, and never overridable by project
    config (unlike --exclude, which the quarantine path also respects
    separately - see process_deleted_files).
    """
    norm = rel_path.replace('\\', '/').strip('/')
    parts = [p for p in norm.split('/') if p not in ('', '.')]
    if any(p == '..' for p in parts):
        return True, "path traversal ('..') segment"
    if parts and parts[0] == '.crd-trash':
        return True, "inside CRD's own quarantine directory"
    basename = parts[-1] if parts else norm
    if basename in PROTECTED_BASENAMES:
        return True, f"protected filename ({basename})"
    return False, None

def list_remote_dir(ftp, path):
    """
    Returns [(name, is_dir), ...] for the immediate children of `path` on the
    remote. Tries MLSD (RFC 3659 - structured, tells you the type directly)
    first; falls back to NLST + a CWD probe per entry for servers that don't
    support MLSD (common on older/shared FTP hosts). Returns [] if the path
    doesn't exist or can't be listed - callers should treat that as "nothing
    here", not an error, since an empty/missing quarantine dir is the normal
    steady state most of the time.
    """
    try:
        entries = []
        for name, facts in ftp.mlsd(path):
            if name in ('.', '..'):
                continue
            entries.append((name, facts.get('type') == 'dir'))
        return entries
    except (ftplib.error_perm, AttributeError):
        pass  # MLSD unsupported/denied on this server - fall back below

    try:
        names = ftp.nlst(path)
    except ftplib.error_perm:
        return []

    original_pwd = None
    try:
        original_pwd = ftp.pwd()
    except ftplib.error_perm:
        pass

    entries = []
    for full in names:
        name = full.rsplit('/', 1)[-1]
        if name in ('.', '..'):
            continue
        is_dir = False
        try:
            ftp.cwd(full if full.startswith('/') else f"{path}/{name}")
            is_dir = True
        except ftplib.error_perm:
            is_dir = False
        entries.append((name, is_dir))
    if original_pwd:
        try:
            ftp.cwd(original_pwd)
        except ftplib.error_perm:
            pass
    return entries

def _walk_trash_subtree(ftp, current_path, ts_root, ts_name):
    """Recursively yields file entries under one .crd-trash/<timestamp>/ batch."""
    for name, is_dir in list_remote_dir(ftp, current_path):
        full = f"{current_path}/{name}"
        if is_dir:
            yield from _walk_trash_subtree(ftp, full, ts_root, ts_name)
        else:
            rel = full[len(ts_root) + 1:]
            yield {
                'timestamp': ts_name,
                'quarantine_path': full,
                'original_rel_path': rel,
            }

def walk_remote_trash(ftp, remote_root):
    """Yields every file currently quarantined under <remote_root>/.crd-trash/, across all timestamp batches."""
    trash_path = f"{remote_root}/.crd-trash".replace('//', '/')
    for ts_name, is_dir in list_remote_dir(ftp, trash_path):
        if not is_dir:
            continue
        ts_root = f"{trash_path}/{ts_name}"
        yield from _walk_trash_subtree(ftp, ts_root, ts_root, ts_name)

def _rmdir_tree(ftp, path):
    """Best-effort recursive rmdir, deepest-first, for a tree already emptied of files. Never fatal - leftover empty dirs are clutter, not data loss."""
    for name, is_dir in list_remote_dir(ftp, path):
        if is_dir:
            _rmdir_tree(ftp, f"{path}/{name}")
    try:
        ftp.rmd(path)
    except Exception:
        pass

def append_trash_log(script_dir, project_name, entry):
    """
    Append-only audit trail for every quarantine/restore/purge action - the
    delete-side equivalent of the .conflict_bk naming convention already
    carrying this information for overwrites. One JSON object per line.
    """
    log_dir = os.path.join(script_dir, "backups", project_name)
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, ".trash-log.jsonl")
    entry = dict(entry)
    entry.setdefault('logged_at', datetime.datetime.now().isoformat())
    try:
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"   >> (note: could not write trash log entry: {e})")

def process_deleted_files(ftp_config_path, working_dir, deleted_rel_paths, triggering_commit=None):
    """
    Phase 2: soft-deletes confirmed candidates via an ATOMIC FTP rename into
    <remote_root>/.crd-trash/<run_timestamp>/<original/rel/path>. The file
    never stops existing on the server, it just moves - there is no
    delete-then-realize-it-was-wrong window. Never a hard delete; that only
    ever happens via the separate --purgeTrash command (cmd_purge_trash), on
    its own retention window, invoked by a human, never automatically.

    Never called unless --pruneDeleted was explicitly passed (see main());
    even then, this always shows the confirmed candidate list and requires
    the operator to type back the count before touching anything remote -
    deliberately stricter than the ordinary upload confirmation, since this
    is the one operation whose failure mode is data loss, not staleness.
    """
    if not deleted_rel_paths:
        return

    config = load_json(ftp_config_path)
    if not config:
        print(f"Error: Could not load FTP config from {ftp_config_path}")
        return

    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_name = os.path.basename(working_dir)

    try:
        ftp = connect_ftp(config)
    except Exception as e:
        print(f"FTP Error (deletion pass): {e}")
        return

    try:
        remote_root = config.get('remote_root', '/')
        run_ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

        print(f"\n{Colors.WARNING}--- Deletion pass: checking {len(deleted_rel_paths)} git-deleted path(s) against the remote ---{Colors.ENDC}")

        candidates = []
        for rel_path in deleted_rel_paths:
            rel_path = rel_path.replace('\\', '/')
            blocked, reason = is_path_protected(rel_path)
            if blocked:
                print(f"  - {rel_path}: SKIPPED (protected: {reason})")
                continue

            remote_path = f"{remote_root}/{rel_path}".replace('//', '/')
            try:
                size = ftp.size(remote_path)
            except ftplib.error_perm:
                # Not on the remote (already quarantined by a prior run, never
                # existed there, or it's a directory - SIZE fails on those too
                # on most servers) - nothing to do, and that's the normal,
                # idempotent steady state on a re-run.
                size = None

            if size is None:
                continue

            candidates.append({'rel_path': rel_path, 'remote_path': remote_path, 'size': size})

        if not candidates:
            print("Nothing to quarantine - none of the git-deleted paths are still present on the remote.")
            return

        print(f"\n--- The following {len(candidates)} file(s) will be moved to quarantine (recoverable via --restoreFromTrash) ---")
        for c in candidates:
            print(f"  - {c['rel_path']}  ({c['size']} bytes)")

        confirm = input(f"\nType the number of files to confirm ({len(candidates)}), or Enter to abort: ").strip()
        if confirm != str(len(candidates)):
            print("Deletion pass aborted - no files were touched.")
            return

        quarantined, failed = [], []
        for c in candidates:
            rel_path = c['rel_path']
            quarantine_path = f"{remote_root}/.crd-trash/{run_ts}/{rel_path}".replace('//', '/')
            try:
                ensure_remote_dirs(ftp, quarantine_path)
                ftp.rename(c['remote_path'], quarantine_path)
                print(f"  >> Quarantined {rel_path} -> .crd-trash/{run_ts}/{rel_path}")
                quarantined.append(rel_path)
                append_trash_log(script_dir, project_name, {
                    'action': 'quarantine',
                    'original_rel_path': rel_path,
                    'quarantine_rel_path': f".crd-trash/{run_ts}/{rel_path}",
                    'triggering_commit': triggering_commit,
                })
            except Exception as e:
                print(f"  >> FAILED to quarantine {rel_path}: {e}")
                failed.append(rel_path)

        print(f"\nQuarantined {len(quarantined)}/{len(candidates)} file(s).")
        if failed:
            print("The following failed and are still live at their original path (re-run to retry):")
            for f in failed:
                print(f"  - {f}")
    finally:
        try:
            ftp.quit()
        except Exception:
            pass

def cmd_restore_from_trash(ftp_config_path, working_dir, pattern):
    """
    Phase 3: lists .crd-trash/ entries whose original path matches `pattern`
    (fnmatch, or a plain substring match as a convenience for "just the
    filename"), newest quarantine batch first, and moves the chosen one back
    to its original location via the same atomic rename used to quarantine
    it. This is what makes the soft delete actually rollbackable, not just
    "backed up somewhere you could theoretically recover by hand."
    """
    if not ftp_config_path:
        print("Error: --ftpConfig is required for --restoreFromTrash.")
        sys.exit(1)

    config = load_json(ftp_config_path)
    if not config:
        print(f"Error: Could not load FTP config from {ftp_config_path}")
        return

    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_name = os.path.basename(working_dir)

    try:
        ftp = connect_ftp(config)
    except Exception as e:
        print(f"FTP Error: {e}")
        return

    try:
        remote_root = config.get('remote_root', '/')
        print(f"Scanning .crd-trash/ for entries matching '{pattern}'...")
        matches = [
            e for e in walk_remote_trash(ftp, remote_root)
            if fnmatch.fnmatch(e['original_rel_path'], pattern) or pattern in e['original_rel_path']
        ]
        matches.sort(key=lambda e: e['timestamp'], reverse=True)  # lexical sort = newest first (YYYYMMDD_HHMMSS)

        if not matches:
            print("No matching quarantined files found.")
            return

        if len(matches) == 1:
            chosen = matches[0]
        else:
            print(f"\n{len(matches)} matching quarantined file(s), newest first:")
            for i, e in enumerate(matches, 1):
                print(f"  [{i}] {e['original_rel_path']}  (quarantined {e['timestamp']})")
            choice = input("Pick a number, or Enter to abort: ").strip()
            if not choice.isdigit() or not (1 <= int(choice) <= len(matches)):
                print("Aborted.")
                return
            chosen = matches[int(choice) - 1]

        original_path = f"{remote_root}/{chosen['original_rel_path']}".replace('//', '/')

        try:
            existing_size = ftp.size(original_path)
        except ftplib.error_perm:
            existing_size = None
        if existing_size is not None:
            confirm = input(
                f"WARNING: a file already exists at {chosen['original_rel_path']} on the remote. "
                f"Overwrite it with the restored version? (y/N): "
            ).strip().lower()
            if confirm != 'y':
                print("Aborted - remote file left unchanged.")
                return

        ensure_remote_dirs(ftp, original_path)
        ftp.rename(chosen['quarantine_path'], original_path)
        print(f"Restored {chosen['original_rel_path']} (from quarantine timestamp {chosen['timestamp']}).")

        append_trash_log(script_dir, project_name, {
            'action': 'restore',
            'original_rel_path': chosen['original_rel_path'],
            'quarantine_rel_path': chosen['quarantine_path'],
        })
    finally:
        try:
            ftp.quit()
        except Exception:
            pass

def cmd_purge_trash(ftp_config_path, working_dir, older_than_days, confirm=False):
    """
    Phase 4: permanently removes .crd-trash/<timestamp>/ batches older than
    older_than_days. Dry-run (lists what WOULD be purged) unless confirm=True
    (--yes) is also passed. This is the one genuinely unrecoverable operation
    in the whole design, so it's the most separate: its own command, its own
    confirmation, and only ever reachable for files that already survived a
    full quarantine cycle - never a direct hard delete from anywhere else.
    """
    if not ftp_config_path:
        print("Error: --ftpConfig is required for --purgeTrash.")
        sys.exit(1)

    config = load_json(ftp_config_path)
    if not config:
        print(f"Error: Could not load FTP config from {ftp_config_path}")
        return

    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_name = os.path.basename(working_dir)

    try:
        ftp = connect_ftp(config)
    except Exception as e:
        print(f"FTP Error: {e}")
        return

    try:
        remote_root = config.get('remote_root', '/')
        trash_path = f"{remote_root}/.crd-trash".replace('//', '/')
        cutoff = datetime.datetime.now() - datetime.timedelta(days=older_than_days)

        stale_ts = []
        for ts_name, is_dir in list_remote_dir(ftp, trash_path):
            if not is_dir:
                continue
            try:
                ts_dt = datetime.datetime.strptime(ts_name, "%Y%m%d_%H%M%S")
            except ValueError:
                continue  # not a batch this tool created - never touch it
            if ts_dt < cutoff:
                stale_ts.append(ts_name)

        if not stale_ts:
            print(f"Nothing in .crd-trash/ older than {older_than_days} day(s). Nothing to purge.")
            return

        print(f"\n--- {len(stale_ts)} quarantine batch(es) older than {older_than_days} day(s) ---")
        all_files = []
        for ts_name in sorted(stale_ts):
            ts_root = f"{trash_path}/{ts_name}"
            files = list(_walk_trash_subtree(ftp, ts_root, ts_root, ts_name))
            print(f"  {ts_name}: {len(files)} file(s)")
            for f in files:
                print(f"    - {f['original_rel_path']}")
            all_files.extend(files)

        if not confirm:
            print(f"\nDry run only - pass --yes to permanently purge these {len(all_files)} file(s). This cannot be undone.")
            return

        print(f"\nPermanently deleting {len(all_files)} file(s) across {len(stale_ts)} batch(es)...")
        deleted_count = 0
        for f in all_files:
            try:
                ftp.delete(f['quarantine_path'])
                deleted_count += 1
                append_trash_log(script_dir, project_name, {
                    'action': 'purge',
                    'original_rel_path': f['original_rel_path'],
                    'quarantine_rel_path': f['quarantine_path'],
                })
            except Exception as e:
                print(f"  >> FAILED to delete {f['quarantine_path']}: {e}")

        for ts_name in sorted(stale_ts):
            _rmdir_tree(ftp, f"{trash_path}/{ts_name}")

        print(f"Purged {deleted_count}/{len(all_files)} file(s).")
    finally:
        try:
            ftp.quit()
        except Exception:
            pass

def run_predeploy_check(working_dir, args):
    """Run a project's tracked check against the exact Git tree before FTP."""
    marker = '.crd-predeploy.json'

    def git(*command, check=True):
        return subprocess.run(['git', *command], cwd=working_dir, capture_output=True, check=check)

    target = git('rev-parse', '--verify', (args.gitCommitHash or 'HEAD') + '^{commit}').stdout.decode().strip()
    config = git('show', f'{target}:{marker}', check=False)
    if config.returncode:
        if git('cat-file', '-e', f'HEAD:{marker}', check=False).returncode == 0:
            raise ValueError(f'The deployment commit is missing required {marker}.')
        return

    if not args.vsGit or not args.vsGitListHash:
        raise ValueError('This repository requires a committed --vsGitListHash deployment range.')
    if git('status', '--porcelain', '--untracked-files=no').stdout:
        raise ValueError('This repository requires a clean tracked worktree for deployment.')
    if git('rev-parse', 'HEAD').stdout.decode().strip() != target:
        raise ValueError('Check out the deployment commit before deploying this repository.')

    settings = json.loads(config.stdout)
    if not isinstance(settings, dict) or not isinstance(settings.get('script'), str):
        raise ValueError(f'{marker} must name a Python script.')
    script = settings['script']
    path = PurePosixPath(script)
    if path.parts[:2] != ('dev', 'scripts') or '..' in path.parts or path.suffix != '.py' or script != path.as_posix():
        raise ValueError(f'{marker} must point to a Python script under dev/scripts/.')
    body = git('show', f'{target}:{script}').stdout
    print(f'Running repository pre-deploy check: {script}', flush=True)
    env = os.environ.copy()
    if args.gitBaselineHash:
        env['CRD_LINT_BASE'] = git('rev-parse', '--verify', args.gitBaselineHash + '^{commit}').stdout.decode().strip()
    subprocess.run([sys.executable, '-', '--ref', target], input=body, cwd=working_dir, env=env, check=True)


def main():
    parser = argparse.ArgumentParser(description="CheckStagingDirty: Check local git dirty state vs remote FTP.")
    
    parser.add_argument("--workingDir", "--workingdir", required=True, dest="workingDir", help="Local project directory with git repo.")
    
    # Mode selection (Mutually Exclusive)
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--vsGit", "--vsgit", dest="vsGit", help="Path to create/overwrite hashfile based on current git dirty files.")
    mode_group.add_argument("--vsHashFile", "--vshashfile", dest="vsHashFile", help="Path to existing hashfile to compare against.")
    mode_group.add_argument("--updateHashFile", "--updatehashfile", dest="updateHashFile", help="Update existing hashfile with current git dirty files' hash/timestamp.")
    mode_group.add_argument("--restoreFromTrash", "--restorefromtrash", dest="restoreFromTrash", help="Mode: restore a quarantined file (fnmatch pattern or substring against its original path) from .crd-trash back to its original remote location.")
    mode_group.add_argument("--purgeTrash", "--purgetrash", dest="purgeTrash", action="store_true", help="Mode: permanently remove .crd-trash/ batches older than --olderThanDays. Dry-run (lists only) unless --yes is also passed - this is the one unrecoverable operation in the deletion-support design.")

    parser.add_argument("--ftpConfig", "--ftpconfig", dest="ftpConfig", help="Path to FTP config JSON file.")
    parser.add_argument("--checkSizeOnly", "--checksizeonly", dest="checkSizeOnly", action="store_true", help="If set, only compares file sizes. Faster but less accurate regarding content equality (ignores line endings issues).")
    parser.add_argument("--deployOnClean", "--deployonclean", dest="deployOnClean", action="store_true", help="If set, attempts to deploy files if remote is clean (matches Git HEAD or missing).")
    parser.add_argument("--gitCommitHash", "--gitcommithash", dest="gitCommitHash", help="Optional. The git commit hash (or ref) to compare against. Defaults to 'HEAD'.")
    parser.add_argument("--vsGitListHash", "--vsgitlisthash", dest="vsGitListHash", help="Optional. A second git commit hash to derive the list of files to be checked. If provided, the reference content will still be pulled from --gitCommitHash (or HEAD).")
    parser.add_argument("--gitBaselineHash", "--gitbaselinehash", dest="gitBaselineHash", help="Optional. Treat this git commit as the 'expected' state of the remote server. If a remote file matches this version, it is considered safe to overwrite (changes are clean).")
    parser.add_argument("--exclude", "--Exclude", dest="exclude", action="append", default=[], help="Glob pattern (fnmatch-style, matched against the git-relative path) to add on top of CRD's always-enforced default exclusions and .crdignore. Repeatable.")
    parser.add_argument("--include", "--Include", dest="include", action="append", default=[], help="Specifically listed path pattern (exact path or concrete subdirectory glob, e.g. 'dev/migrations/*.sql') to bypass enforced exclusions. Repeatable. Catch-all wildcards like '*' or 'dev/*' are rejected.")
    parser.add_argument("--pruneDeleted", "--prunedeleted", dest="pruneDeleted", action="store_true", help="If set (with --vsGit + --vsGitListHash or --gitCommitHash), offers paths git shows as deleted for quarantine into .crd-trash/ on the remote, after the normal upload pass. Off by default - deletions are only ever reported, never acted on, unless this is explicitly passed. See docs/deletion-support-proposal.md.")
    parser.add_argument("--olderThanDays", "--olderthandays", dest="olderThanDays", type=int, default=30, help="For --purgeTrash: only consider quarantine batches at least this many days old. Default 30.")
    parser.add_argument("--yes", dest="yes", action="store_true", help="For --purgeTrash only: actually perform the permanent purge instead of a dry-run listing. Has no effect on any other mode - the quarantine (soft-delete) confirmation always requires typing back the file count, with no bypass.")

    args = parser.parse_args()
    working_dir = os.path.abspath(args.workingDir)

    if not os.path.isdir(working_dir):
        print(f"Error: Working directory {working_dir} does not exist.")
        sys.exit(1)

    try:
        effective_excludes, effective_includes = build_exclusion_rules(
            working_dir, cli_excludes=args.exclude, cli_includes=args.include
        )
    except ValueError as e:
        print(f"{Colors.FAIL}Error in exclusion/bypass pattern: {e}{Colors.ENDC}")
        sys.exit(1)

    # Deletion-support standalone modes (restore / purge) - handled up front,
    # entirely separate from the normal vsGit/vsHashFile/updateHashFile flow
    # below (no dirty-file scan, no hashfile writes, own FTP connection).
    if args.restoreFromTrash:
        cmd_restore_from_trash(args.ftpConfig, working_dir, args.restoreFromTrash)
        return
    if args.purgeTrash:
        cmd_purge_trash(args.ftpConfig, working_dir, args.olderThanDays, confirm=args.yes)
        return

    if args.deployOnClean:
        try:
            run_predeploy_check(working_dir, args)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f'Deployment blocked by repository pre-deploy check: {exc}', file=sys.stderr)
            sys.exit(1)

    affected_files_data = []

    # MODE: vsGit
    deleted_files = []

    if args.vsGit:
        if args.vsGitListHash:
            print(f"Scanning for files changed in commit {args.vsGitListHash}...")
            dirty_files, deleted_files = get_files_changed_in_commit(
                working_dir, args.vsGitListHash, apply_default_filters=False
            )
            dirty_files, _, _ = apply_exclusions_with_report(
                dirty_files, effective_excludes, effective_includes
            )
            deleted_files, _, _ = apply_exclusions_with_report(
                deleted_files, effective_excludes, effective_includes,
                label="deleted file(s)", extra_note="(never a prune candidate)"
            )
        else:
            print(f"Scanning for dirty files in {working_dir}...")
            dirty_files = get_git_dirty_files(working_dir, apply_default_filters=False)
            dirty_files, _, _ = apply_exclusions_with_report(
                dirty_files, effective_excludes, effective_includes
            )
            
            if not dirty_files and not args.gitCommitHash:
                print("Local is clean and no --gitCommitHash specified. Defaulting to target=HEAD and baseline=HEAD~1.")
                args.gitCommitHash = 'HEAD'
                if not args.gitBaselineHash:
                    args.gitBaselineHash = 'HEAD~1'

            # Deletion detection needs a git range to diff against - the plain
            # `git status` scan above has no baseline/target pair to derive
            # "removed since X" from, so it's out of scope for this mode.
            # Use --vsGitListHash (or --gitCommitHash below) for delete detection.

            # If a specific commit hash is provided, also include changed files from that commit
            if args.gitCommitHash:
                print(f"Scanning for files changed in commit {args.gitCommitHash}...")
                commit_files, deleted_files = get_files_changed_in_commit(
                    working_dir, args.gitCommitHash, apply_default_filters=False
                )
                commit_files, _, _ = apply_exclusions_with_report(
                    commit_files, effective_excludes, effective_includes,
                    label="commit file(s)"
                )
                deleted_files, _, _ = apply_exclusions_with_report(
                    deleted_files, effective_excludes, effective_includes,
                    label="deleted file(s)", extra_note="(never a prune candidate)"
                )

                # Add unique files to the list
                existing_files = set(dirty_files)
                added_count = 0
                for f in commit_files:
                    if f not in existing_files:
                        dirty_files.append(f)
                        existing_files.add(f)
                        added_count += 1

                if added_count > 0:
                    print(f"Added {added_count} files from commit {args.gitCommitHash}.")
                elif not dirty_files:
                    print(f"No changed files found in commit {args.gitCommitHash}.")

        if deleted_files:
            print(f"\n{Colors.WARNING}--- {len(deleted_files)} file(s) deleted in git (not yet reflected on the remote) ---{Colors.ENDC}")
            for f in deleted_files:
                print(f"  - {f}")
            if args.pruneDeleted:
                print("--pruneDeleted is set: these will be offered for quarantine after the upload pass.")
            else:
                print("Not removed from the remote (pass --pruneDeleted to quarantine them there too).")

        # Load existing persistence data
        existing_data = load_json(args.vsGit) or []
        existing_map = {item['path']: item for item in existing_data}

        print(f"\n--- Local Dirty Files (HEAD) ---")
        for rel_path in dirty_files:
            # For vsGit mode, we fetch BOTH content/timestamp from HEAD and Local
            
            # 1. GIT INFO (HEAD or Commit Hash)
            commit_ref = args.gitCommitHash if args.gitCommitHash else "HEAD"
            git_content = get_git_file_content(working_dir, rel_path, commit_ref)
            git_hash = "N/A"
            git_ts = "N/A"
            
            if git_content is not None:
                norm_git_content = git_content.replace(b'\r', b'').replace(b'\n', b'').replace(b' ', b'').replace(b'\t', b'')
                git_hash = hashlib.md5(norm_git_content).hexdigest()
                git_ts = get_git_file_timestamp(working_dir, rel_path, commit_ref)
            
            # 2. LOCAL INFO (Working Dir)
            abs_path = os.path.join(working_dir, rel_path)
            local_hash, local_size = calculate_file_hash_and_size(abs_path)
            local_ts = get_file_timestamp(abs_path)
            
            if local_hash is None:
                # File might be deleted locally but present in git dirty checks?
                local_hash = "N/A"
                local_size = 0
                local_ts = "N/A"

            print(f"{rel_path:<50} | Git: {git_ts} | Local: {local_ts}")
            
            item_data = {
                "path": rel_path,
                "git_hash": git_hash,
                "git_ts": git_ts,
                "local_hash": local_hash,
                "local_size": local_size,
                "local_ts": local_ts,
                "commit_ref": commit_ref
            }
            
            # Preserve persistence data (my_remote)
            if rel_path in existing_map and 'my_remote' in existing_map[rel_path]:
                item_data['my_remote'] = existing_map[rel_path]['my_remote']
                
            affected_files_data.append(item_data)
        
        save_json(args.vsGit, affected_files_data)
        print(f"\nSaved {len(affected_files_data)} dirty file records to {args.vsGit}")

    # MODE: vsHashFile
    elif args.vsHashFile:
        print(f"Loading hash file from {args.vsHashFile}...")
        affected_files_data = load_json(args.vsHashFile)
        if affected_files_data is None:
            print("Error: Hash file not found.")
            sys.exit(1)
        print(f"Loaded {len(affected_files_data)} records.")
        loaded_paths = [item['path'] for item in affected_files_data if 'path' in item]
        kept_paths, _, _ = apply_exclusions_with_report(
            loaded_paths, effective_excludes, effective_includes, label="hash record(s)"
        )
        kept_set = set(kept_paths)
        affected_files_data = [item for item in affected_files_data if item.get('path') in kept_set]

    # MODE: updateHashFile
    elif args.updateHashFile:
        print(f"Updating hash file {args.updateHashFile}...")
        
        # Load existing if available
        existing_data = load_json(args.updateHashFile) or []
        existing_map = {item['path']: item for item in existing_data}
        
        # Get current dirty files
        dirty_files = get_git_dirty_files(working_dir, apply_default_filters=False)
        dirty_files, _, _ = apply_exclusions_with_report(
            dirty_files, effective_excludes, effective_includes
        )
        
        print(f"\n--- Local Dirty Files (Working Dir) ---")
        # Update map
        for rel_path in dirty_files:
            abs_path = os.path.join(working_dir, rel_path)
            local_hash, local_size = calculate_file_hash_and_size(abs_path)
            local_ts = get_file_timestamp(abs_path)
            
            if local_hash:
                print(f"{rel_path:<50} | {local_ts}")
                
                # Create base record if not exists
                if rel_path not in existing_map:
                    existing_map[rel_path] = {}
                
                # Update Local fields
                existing_map[rel_path]['path'] = rel_path
                existing_map[rel_path]['local_hash'] = local_hash
                existing_map[rel_path]['local_size'] = local_size
                existing_map[rel_path]['local_ts'] = local_ts
                
                # Ensure git fields exist (set to N/A if missing, don't overwrite if present)
                if 'git_hash' not in existing_map[rel_path]:
                     existing_map[rel_path]['git_hash'] = "N/A"
                if 'git_ts' not in existing_map[rel_path]:
                     existing_map[rel_path]['git_ts'] = "N/A"
        
        kept_existing, _, _ = apply_exclusions_with_report(
            list(existing_map.keys()), effective_excludes, effective_includes, label="existing hash record(s)"
        )
        kept_existing_set = set(kept_existing)
        affected_files_data = [item for path, item in existing_map.items() if path in kept_existing_set]
        save_json(args.updateHashFile, affected_files_data)
        print(f"\nUpdated hash file. Total records: {len(affected_files_data)}")

    # else: unreachable due to required mutually exclusive group

    # FTP Comparison Step
    if args.ftpConfig: 
        if affected_files_data:
            # Phase 1: Local Integrity Check (Local vs Git)
            mismatched_files = [item for item in affected_files_data if item.get('local_hash') != "N/A" and item.get('git_hash') != "N/A" and item.get('local_hash') != item.get('git_hash')]
            
            if mismatched_files:
                print(f"\n{Colors.WARNING}--- Phase 1: Local Integrity Check (Mismatched Local vs Git) ---{Colors.ENDC}")
                col_w = max(40, max([len(i['path']) for i in mismatched_files]) + 2)
                print(f"{'File':<{col_w}} | {'Status'}")
                print("-" * (col_w + 15))
                for item in mismatched_files:
                    # Color the status red
                    print(f"{item['path']:<{col_w}} | {Colors.FAIL}LOCAL MISMATCH{Colors.ENDC}")
                
                print(f"\n{Colors.WARNING}Uncommitted local changes or merge patches detected.{Colors.ENDC}")
                
                bulk_choice = None

                # Auto-default to 'Use Local' if no git commit hash provided
                if not args.gitCommitHash:
                    print(f"\nNo --gitCommitHash provided. Defaulting to [U]se Local for all {len(mismatched_files)} mismatches.")
                    bulk_choice = 'u'

                if not bulk_choice and len(mismatched_files) > 1:
                    while True:
                        print(f"\n{Colors.BOLD}Bulk Decision for {len(mismatched_files)} mismatches:{Colors.ENDC}")
                        print(f"  [U]se Local for ALL")
                        print(f"  [G]it Version (Temp) for ALL")
                        print(f"  [I]ndividual decisions")
                        print(f"  [A]bort")
                        resp = input("   Choice: ").strip().lower()
                        if resp in ['u', 'local', 'g', 'git', 'i', 'individual', 'a', 'abort']:
                            bulk_choice = resp
                            break
                        print(f"{Colors.FAIL}Invalid choice.{Colors.ENDC}")

                if bulk_choice == 'a' or bulk_choice == 'abort':
                    print("   >> Aborting.")
                    sys.exit(0)

                for item in mismatched_files:
                    while True:
                        if bulk_choice in ['u', 'local']:
                            choice = 'u'
                        elif bulk_choice in ['g', 'git']:
                            choice = 'g'
                        else:
                            print(f"\nProcessing: {Colors.BOLD}{item['path']}{Colors.ENDC}")
                            print(f"  Git:   {item['git_hash']} ({item['git_ts']})")
                            print(f"  Local: {item['local_hash']} ({item['local_ts']})")
                            choice = input("   Decision: [U]se Local, [G]it Version (Temp), or [A]bort: ").strip().lower()
                        
                        if choice in ['u', 'local']:
                            item['local_integrity_decision'] = 'use_local'
                            if not bulk_choice: print("   >> Decision: Using LOCAL version as baseline.")
                            break
                        elif choice in ['g', 'git']:
                            item['local_integrity_decision'] = 'git_version'
                            
                            # Fetch Git Version to Temp Path for safety (Local copy untouched)
                            script_dir = os.path.dirname(os.path.abspath(__file__))
                            project_name = os.path.basename(working_dir)
                            temp_dir = os.path.join(script_dir, "backups", project_name, "temp_git_blobs")
                            os.makedirs(temp_dir, exist_ok=True)
                            
                            rel_path = item['path']
                            temp_path = os.path.join(temp_dir, rel_path)
                            os.makedirs(os.path.dirname(temp_path), exist_ok=True)
                            
                            if not bulk_choice: print(f"   >> Fetching Git content to temp path for deployment...", end=" ")
                            git_bytes = get_git_file_content(working_dir, rel_path, args.gitCommitHash or 'HEAD')
                            if git_bytes is None:
                                print(f"{Colors.FAIL}FAILED to fetch git content for {rel_path}.{Colors.ENDC}")
                                sys.exit(1)
                                
                            with open(temp_path, 'wb') as f_temp:
                                f_temp.write(git_bytes)
                            
                            item['temp_git_path'] = temp_path
                            if not bulk_choice: print("Done.")
                            break
                        elif choice in ['a', 'abort']:
                            print("   >> Aborting.")
                            sys.exit(0)
                        else:
                            print(f"{Colors.FAIL}Invalid choice.{Colors.ENDC}")
                
                if bulk_choice in ['u', 'local', 'g', 'git']:
                     target_name = "LOCAL" if bulk_choice in ['u', 'local'] else "GIT"
                     print(f"\n   >> Bulk Decision Applied: Using {target_name} version for all {len(mismatched_files)} files.")

            # Determine which file to save updates to (vsGit or vsHashFile or updateHashFile)
            hash_file_path = args.vsGit or args.vsHashFile or args.updateHashFile
            compare_with_ftp(args.ftpConfig, affected_files_data, check_size_only=args.checkSizeOnly, deploy_on_clean=args.deployOnClean, working_dir=working_dir, hash_file_path=hash_file_path, baseline_hash_ref=args.gitBaselineHash)
        else:
            print("No file data to compare with FTP.")

        # Deletion pass - deliberately its own FTP connection, run only after
        # the normal upload pass above has fully finished, and only ever when
        # --pruneDeleted was explicitly passed (see docs/deletion-support-proposal.md).
        if args.pruneDeleted and deleted_files:
            process_deleted_files(args.ftpConfig, working_dir, deleted_files, triggering_commit=args.vsGitListHash or args.gitCommitHash)

if __name__ == "__main__":
    main()

