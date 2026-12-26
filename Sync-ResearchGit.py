# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "requests>=2.31,<3",
#     "python-dateutil>=2.9,<3",
#     "mcp>=1.27.1,<2",
# ]
# ///
"""One-way Git-selected file sync to a regular Baidu Netdisk folder."""

import argparse
import hashlib
import asyncio
import random
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, closing, contextmanager, nullcontext
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import sqlite3
import stat
import subprocess
import sys
from threading import local
import time

import requests

import transfers
from sync_profile import ROOTS, CLOUD, STATE, SUMMARY, TRUSTED_WORKTREE, INCLUDE_METADATA, baidu

EVENTS = False  # --events: mirror progress to stdout for a front end
SCAN_SKIP = {".venv", "node_modules", ".lake", ".uv-cache", "__pycache__", ".pytest_cache"}
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024)


def is_link(details):
    return stat.S_ISLNK(details.st_mode) or bool(getattr(details, "st_file_attributes", 0) & REPARSE)


class VerificationError(RuntimeError):
    def __init__(self, missing, conflicts):
        self.missing = set(missing)
        self.conflicts = set(conflicts)
        super().__init__("Sync verification failed")


class InventoryError(RuntimeError):
    def __init__(self, repo, reason, returncode=None):
        self.details = {"repository": repo.as_posix(), "reason": reason,
                        "git_exit_code": returncode}
        super().__init__(reason)


def git_listing(repo, *, sparse=True):
    args = ["git", "--no-optional-locks", "-c", "core.quotepath=false"]
    if repo == TRUSTED_WORKTREE:
        marker = repo / ".git"
        if (repo.resolve(strict=True) != repo or not marker.is_dir()
                or is_link(marker.lstat())):
            raise InventoryError(repo, "unexpected_git_directory")
        args.extend(["-c", f"safe.directory={repo.as_posix()}", "-c", "core.fsmonitor=false"])
    # Expanding a sparse worktree's index can freshen loose objects and
    # multi-GB packs shared with another checkout on every inventory pass.
    args.extend(["-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    if sparse:
        args.append("--sparse")
    result = subprocess.run(args, capture_output=True)
    if result.returncode:
        # Never forward arbitrary Git output to unattended logs. A skipped
        # checkout could otherwise mark all of its old files for deletion.
        reason = "git_ls_files_failed"
        if b"dubious ownership" in result.stderr:
            reason = "git_dubious_ownership"
        elif b"not a git repository" in result.stderr:
            reason = "git_repository_unavailable"
        raise InventoryError(repo, reason, result.returncode)
    names = result.stdout.decode("utf-8").split("\0")
    if sparse and any(name.endswith("/") and (repo / name).exists() for name in names):
        # A directory outside the sparse cone has materialized locally.
        # Ask Git for individual paths to retain the normal selection.
        return git_listing(repo, sparse=False)
    return [name for name in names if name and not name.endswith("/")]


class UploadError(RuntimeError):
    """Extract only known stage names and numeric codes, never the provider URL."""
    def __init__(self, result):
        message = str(result.get("message") or "")
        match = re.search(r'"(?:errno|error_code)"\s*:\s*(-?\d{1,9})\b|:\s*(-?\d{1,9})\s*$', message)
        code = next((int(v) for v in match.groups() if v), None) if match else None
        if type(result.get("errno")) is int:
            code = result["errno"]
        self.details = {"reason": "MCP upload failed", "stage": "response"}
        for marker, stage in (("预创建文件失败", "precreate"), ("创建文件失败", "finalize"),
                              ("分片", "block"), ("文件上传失败", "block"),
                              ("本地文件不存在", "local"), ("上传文件过程发生错误", "uploader")):
            if marker in message:
                self.details["stage"] = stage
                break
        if code is not None:
            self.details["provider_code"] = code
        for label in ("ReadTimeout", "ConnectTimeout", "ConnectionResetError", "ConnectionError",
                      "ProxyError", "SSLError", "MaxRetryError", "TimeoutError", "PermissionError"):
            if label in message:
                self.details["cause"] = label
                break
        self.retry = (code is None and self.details["stage"] != "local"
                      and self.details.get("cause") != "PermissionError")
        super().__init__(self.details["reason"])


async def upload_checked(uploader, token, local_path, relative, size, mtime, previous, report):
    folder = str(PurePosixPath(relative).parent)
    for attempt in range(2):
        try:
            if size > transfers.BLOCK:
                result = await asyncio.to_thread(
                    transfers.send, Cloud(token), local_path, relative, size, mtime, previous,
                    STATE.parent / "parts")
            else:
                result = await baidu.call(uploader, "upload_file", {
                    "local_file_path": str(local_path), "remote_path": folder,
                }, timeout=14_400)
        except (TimeoutError, ConnectionError, requests.RequestException) as exc:
            # A timeout can happen after the service committed the object.
            result = {"message": "上传文件过程发生错误: " + type(exc).__name__}
        except transfers.Conflict:
            report["conflicts"] += 1
            raise RuntimeError("Cloud file conflicts with the local file") from None
        file_id = str(result.get("fs_id") or "")
        if (result.get("status") == "success" and file_id.isdigit()
                and result.get("remote_path") == relative and result.get("size") == size):
            return file_id
        error = UploadError(result)
        if attempt or not error.retry:
            raise error
        report["retries"] = report.get("retries", 0) + 1
        report.setdefault("first_retry", {"path": relative, **error.details})
        await asyncio.sleep(2 + random.random())
        # A lost response can mean the write already succeeded. Never blindly
        # overwrite a new or changed remote object on a second attempt.
        current = await asyncio.to_thread(Cloud(token).list, folder)
        row = current.get(relative)
        source = local_path.lstat()
        if (not stat.S_ISREG(source.st_mode) or is_link(source)
                or (source.st_size, source.st_mtime_ns) != (size, mtime)):
            raise RuntimeError("Local file changed before retry")
        if row and (previous is None or row.get("isdir") != 0
                    or str(row.get("fs_id")) != previous[2] or row.get("size") != previous[0]):
            if row.get("isdir") == 0 and row.get("size") == size and str(row.get("fs_id")).isdigit():
                remote = await asyncio.to_thread(baidu.download_digest, token, row["fs_id"], size)
                if remote == (await asyncio.to_thread(baidu.digests, local_path))[0]:
                    return str(row["fs_id"])
            report["conflicts"] += 1
            raise RuntimeError("Cloud file conflicts with the local file")


def error_details(exc):
    while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    details = {"error_type": type(exc).__name__}
    if isinstance(exc, VerificationError):
        details.update(reason=str(exc), missing=len(exc.missing), changed=len(exc.conflicts),
                       missing_sample=sorted(exc.missing)[:10], changed_sample=sorted(exc.conflicts)[:10])
    elif isinstance(exc, transfers.TransferError):
        details.update(stage=exc.stage, provider_code=exc.code)
    elif isinstance(exc, UploadError):
        details.update(exc.details)
    elif isinstance(exc, InventoryError):
        details.update(exc.details)
    elif isinstance(exc, OSError):
        details["errno"] = exc.errno
    elif isinstance(exc, RuntimeError) and str(exc) in (
            "Set BAIDU_NETDISK_ACCESS_TOKEN before online operations",
            "Specify a trusted fileupload_tool.py for loose-file uploads",
            "Read-back failed", "Cloud directory disappeared during listing",
            "Incomplete or inconsistent directory response"):
        details["reason"] = str(exc)
    elif isinstance(exc, RuntimeError):
        # Only fixed messages or numeric service codes are safe to persist.
        if re.fullmatch(r"MCP upload failed(?: -?\d{1,9})?|Baidu account check failed with code -?\d{1,9}"
                        r"|Cloud file conflicts with the local file|Sync verification failed"
                        r"|Local file changed before retry|Receipt changed during verification"
                        r"|Could not check Baidu Netdisk capacity",
                        str(exc)):
            details["reason"] = str(exc)
    return details


@contextmanager
def writer_lock():
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with STATE.with_suffix(".lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            def lock(acquire):
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def lock(acquire):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB if acquire else fcntl.LOCK_UN)
        try:
            lock(True)
        except OSError as exc:
            if exc.errno in (11, 13):
                yield False
                return
            raise
        try:
            yield True
        finally:
            lock(False)


def repositories(root):
    def scan_failed(error):
        raise error

    for directory, dirs, files in os.walk(root, onerror=scan_failed):
        folder = Path(directory)
        git_marker = folder / ".git"
        if ".git" in dirs and (git_marker / "HEAD").is_file():
            yield folder
        elif ".git" in files:
            with git_marker.open("rb") as marker:
                if marker.read(8) == b"gitdir: ":
                    yield folder
        dirs[:] = [name for name in dirs if name != ".git" and name not in SCAN_SKIP
                   and not (is_link((folder / name).lstat()))]


def collect(roots):
    paths, repos = {}, 0
    for root in roots:
        if (not (root / ".git").exists() or is_link(root.lstat())
                or root.resolve(strict=True) != root.absolute()):
            raise InventoryError(root, "missing_git_root")
        safe_parents = {}
        work_files = 0
        for repo in repositories(root):
            repos += 1
            listing = git_listing(repo)
            candidates = {repo / name for name in listing if name}
            administrative = repo / ".git"
            if INCLUDE_METADATA and administrative.is_dir() and not is_link(administrative.lstat()):
                candidates.update(administrative / name for name in (
                    "HEAD", "index", "config", "packed-refs", "shallow", "description"
                ))
                for name in ("refs", "objects", "info"):
                    candidates.update((administrative / name).rglob("*"))
            elif INCLUDE_METADATA:
                print(f"External Git metadata omitted for {repo.relative_to(root)}", flush=True)
            for candidate in candidates:
                try:
                    details = candidate.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if (not stat.S_ISREG(details.st_mode) or is_link(details)
                        or candidate.name.startswith("~$") or candidate.suffix == ".lock"
                        and ".git" in candidate.parts):
                    continue
                parent = candidate.parent
                if parent not in safe_parents:
                    safe_parents[parent] = parent.resolve(strict=True) == parent.absolute()
                if not safe_parents[parent]:
                    continue
                relative = PurePosixPath(root.name, *candidate.relative_to(root).parts)
                if ".." in relative.parts or "\\" in relative.as_posix():
                    raise InventoryError(root, "ambiguous_path")
                if not INCLUDE_METADATA and ".git" in relative.parts:
                    continue
                if ".git" not in relative.parts:
                    work_files += 1
                paths[f"{CLOUD}/{relative}"] = (candidate, details.st_size, details.st_mtime_ns)
        if not work_files:
            raise InventoryError(root, "empty_source")
    return paths, repos


def guard_inventory(candidates, previous, roots):
    for root in roots:
        prefix = f"{CLOUD}/{root.name}/"
        # Git GC can turn thousands of loose objects into a single pack.
        # Count working files, including those from nested worktrees, independently.
        prior = sum(path.startswith(prefix) and "/.git/" not in path for path in previous)
        active = sum(path.startswith(prefix) and "/.git/" not in path for path in candidates)
        # Count only the relevant namespace. No remote write on sudden major loss.
        if not active or (prior >= 100 and active * 2 < prior):
            raise InventoryError(root, "source_shrank_unexpectedly")


class Cloud:
    def __init__(self, token):
        self.session = requests.Session()
        self.token = token

    def request(self, method, *, data=None, **params):
        endpoint = "multimedia" if method == "filemetas" else "file"
        for attempt in range(3):
            try:
                result = self.session.request(
                    "POST" if data is not None else "GET",
                    f"https://pan.baidu.com/rest/2.0/xpan/{endpoint}",
                    params={"method": method, "access_token": self.token, **params},
                    data=data, timeout=25, allow_redirects=False,
                ).json()
                break
            except (requests.RequestException, ValueError) as exc:
                if data is not None or attempt == 2:
                    raise RuntimeError(f"Baidu {method} request failed ({type(exc).__name__})") from None
                self.session.close()
                self.session = requests.Session()
                time.sleep(1 + attempt)
        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected Baidu {method} response")
        return result

    def list(self, folder, *, missing_ok=False):
        files = {}
        for start in range(0, 100_000, 1000):
            result = self.request("list", dir=folder, limit=1000, start=start, order="name")
            if missing_ok and result.get("errno") in {-9, 31066}:
                if start:
                    raise RuntimeError("Cloud directory disappeared during listing")
                return {}
            rows = result.get("list")
            if result.get("errno") != 0 or not isinstance(rows, list):
                raise RuntimeError(f"Baidu could not list {folder}: {result.get('errno')}")
            for row in rows:
                name = row.get("path") if isinstance(row, dict) else None
                if (not isinstance(name, str) or str(PurePosixPath(name).parent) != folder
                        or row.get("isdir") not in (0, 1) or name in files):
                    raise RuntimeError("Incomplete or inconsistent directory response")
                files[name] = row
            if len(rows) < 1000:
                return files
        raise RuntimeError(f"Baidu listing limit exceeded for {folder}")

    def mkdir(self, folder):
        result = self.request("create", data={"path": folder, "size": 0, "isdir": 1,
                                             "rtype": 0, "block_list": "[]"})
        if result.get("errno") not in (0, -8):
            raise RuntimeError(f"Could not create {folder}: {result.get('errno')}")


def load_receipts():
    if not STATE.exists():
        return {}
    with closing(sqlite3.connect(STATE.as_uri() + "?mode=ro", uri=True)) as db:
        return {path: (size, mtime, file_id) for path, size, mtime, file_id
                in db.execute("SELECT path, size, mtime, file_id FROM synced")}


def pending_state(candidates):
    receipts = load_receipts()
    pending = {path for path, entry in candidates.items()
               if receipts.get(path, ())[:2] != entry[1:]}
    stale = receipts.keys() - candidates.keys()
    return receipts, pending, stale


def emit(event, **values):
    # A front end must not open the summary or part journals while they are being
    # replaced: on Windows an open reader makes os.replace fail mid-upload.
    if EVENTS:
        print(json.dumps({"event": event, **values}, ensure_ascii=False), flush=True)


def describe(candidates, previous):
    """Per-folder receipt totals and each pending file, relative to the remote folder."""
    folders, files = defaultdict(lambda: [0, 0]), []
    for path, (_, size, mtime) in candidates.items():
        name = path[len(CLOUD) + 1:]
        receipt = previous.get(path)
        if receipt and receipt[:2] == (size, mtime):
            totals = folders[str(PurePosixPath(name).parent)]
            totals[0] += 1
            totals[1] += size
        else:
            files.append([name, size, "changed" if receipt else "new"])
    return {"folders": folders, "files": sorted(files),
            "last_receipt": STATE.stat().st_mtime if STATE.exists() else None}


def write_summary(summary, destination=SUMMARY):
    emit("summary", summary=summary)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    temporary.replace(destination)


def repair_receipt_ids(token, receipts, sources, paths):
    """Writer lock held. Rebind only managed, unchanged local files, never stale paths."""
    cloud = Cloud(token)
    replacements = {}
    for path in paths:
        source = sources.get(path)
        size, mtime, old_id = receipts[path]
        if not source or source[1:] != (size, mtime):
            continue
        local_path = source[0]
        folder = str(PurePosixPath(path).parent)
        row = cloud.list(folder, missing_ok=True).get(path)
        if (not row or row.get("isdir") != 0 or row.get("path") != path
                or row.get("size") != size or not str(row.get("fs_id", "")).isdigit()):
            continue
        new_id = str(row["fs_id"])
        if new_id == old_id:
            continue

        def unchanged():
            s = local_path.lstat()
            return (stat.S_ISREG(s.st_mode) and not is_link(s)
                    and (s.st_size, s.st_mtime_ns) == (size, mtime))

        if not unchanged():
            continue
        local_digest = baidu.digests(local_path)[0]
        if baidu.download_digest(token, new_id, size) != local_digest or not unchanged():
            continue
        # Recheck the current path binding after downloading by ID.
        fresh = cloud.list(folder, missing_ok=True).get(path)
        if (fresh and fresh.get("path") == path and fresh.get("isdir") == 0
                and fresh.get("size") == size and str(fresh.get("fs_id")) == new_id):
            replacements[path] = (size, mtime, new_id)
    if replacements:
        with closing(sqlite3.connect(STATE)) as db, db:
            for path, (size, mtime, new_id) in replacements.items():
                result = db.execute(
                    "UPDATE synced SET file_id=? WHERE path=? AND size=? AND mtime=? AND file_id=?",
                    (new_id, path, size, mtime, receipts[path][2]))
                if result.rowcount != 1:
                    raise RuntimeError("Receipt changed during verification")
        receipts.update(replacements)
        print(f"Cloud IDs reconciled by SHA-256: {len(replacements)}", flush=True)
    return replacements


def verify_receipts(token, receipts, *, sources=None, progress=None, repair_ids=False):
    # Check IDs in batches, then resolve any unconfirmed path via the
    # original directory listing. Never accept a partial metadata response.
    thread = local()

    def client():
        if not hasattr(thread, "cloud"):
            thread.cloud = Cloud(token)
        return thread.cloud

    def matches(row, path):
        size, _, file_id = receipts[path]
        return (row is not None and row.get("isdir") == 0 and row.get("path") == path
                and row.get("size") == size and str(row.get("fs_id")) == file_id)

    def verify_batch(batch):
        ids = [int(receipts[path][2]) for path in batch]
        try:
            result = client().request("filemetas", fsids=json.dumps(ids, separators=(",", ":")))
        except RuntimeError:
            return batch
        if result.get("errno") != 0 or not isinstance(result.get("list"), list):
            return batch
        rows = {row.get("path"): row for row in result["list"] if isinstance(row, dict)}
        return [path for path in batch if not matches(rows.get(path), path)]

    def verify_folder(item):
        folder, expected = item
        actual = client().list(folder, missing_ok=True)
        return [(path, path not in actual) for path in expected if not matches(actual.get(path), path)]

    paths = list(receipts)
    folders = defaultdict(list)
    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = (paths[i:i + 100] for i in range(0, len(paths), 100))
        for index, unconfirmed in enumerate(pool.map(verify_batch, batches), start=1):
            for path in unconfirmed:
                folders[str(PurePosixPath(path).parent)].append(path)
            if progress and index % 50 == 0:
                progress("verify", checked=min(index * 100, len(paths)))
        problems = dict(pair for group in pool.map(verify_folder, folders.items()) for pair in group)
        mismatches = list(problems)
    rebound = [p for p in mismatches if not problems[p]]
    if rebound and repair_ids:
        if sources is None:
            sources, _ = collect(ROOTS)
        fixed = repair_receipt_ids(token, receipts, sources, rebound)
        mismatches = [path for path in mismatches if path not in fixed]
        if fixed and progress:
            progress("verify", reconciled_ids=len(fixed))
    if mismatches:
        print(f"Baidu directory verification found {len(mismatches):,} missing or changed paths", flush=True)
        for path in mismatches[:10]:
            print(f"Cloud verification mismatch: {path}", flush=True)
        missing = {p for p in mismatches if problems[p]}
        raise VerificationError(missing, set(mismatches) - missing)
    if sources is not None:
        pending = {path for path, entry in sources.items() if receipts.get(path, ())[:2] != entry[1:]}
        print(f"Cloud objects verified: {len(receipts):,}; local paths pending refresh: {len(pending):,}", flush=True)
    else:
        print(f"Cloud objects verified: {len(receipts):,}", flush=True)
    return len(receipts)


async def sync(roots, mcp_root, *, check, limit, worker_count, retry_paths=None,
               managed_round=None, progress=None, details=False):
    candidates, repo_count = collect(roots)
    if check:
        previous = load_receipts()
        guard_inventory(candidates, previous, roots)
        changes = {path: entry for path, entry in candidates.items()
                   if previous.get(path, ())[:2] != entry[1:]
                   and (retry_paths is None or path in retry_paths)}
        return {"scanned": len(candidates), "repositories": repo_count,
                "changes": len(changes), "bytes": sum(entry[1] for entry in changes.values()),
                "stale": len(previous.keys() - candidates.keys()) if retry_paths is None else 0,
                **(describe(candidates, previous) if details else {})}
    with closing(sqlite3.connect(STATE)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS synced "
                   "(path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, file_id TEXT)")
        previous = {path: (size, mtime, file_id) for path, size, mtime, file_id
                    in db.execute("SELECT path, size, mtime, file_id FROM synced")}
        guard_inventory(candidates, previous, roots)
        changes = {path: entry for path, entry in candidates.items()
                   if previous.get(path, ())[:2] != entry[1:]
                   and (retry_paths is None or path in retry_paths)}
        stale = sorted(previous.keys() - candidates.keys()) if roots == ROOTS and retry_paths is None else []
        byte_count = sum(entry[1] for entry in changes.values())
        result_summary = managed_round if managed_round is not None else {}
        result_summary.update({
            "scanned": len(candidates),
            "repositories": repo_count,
            "changes": len(changes),
            "bytes": byte_count,
            "stale": len(stale),
            "uploaded": 0,
            "uploaded_bytes": 0,
            "unstable": 0,
            "failed": 0,
            "deleted": 0,
            "conflicts": 0,
        })
        print(f"Git repos: {repo_count}; files: {len(candidates):,}; "
              f"uploads: {len(changes):,} ({byte_count / 1024**3:.2f} GiB); "
              f"old paths retained: {len(stale):,}", flush=True)
        if progress:
            progress("upload")
        token = baidu.baidu_token(mcp_root)
        if changes:
            baidu.check_quota(token, byte_count)
        priority = {f"{CLOUD}/{root.name}/{name}": index
                    for root in roots for index, name in enumerate(
                        ("README.md", ".git/HEAD", ".git/index")
                    )}
        ordered = sorted(changes, key=lambda path: (priority.get(path, 3), path))
        tasks = iter(ordered[:limit] if limit is not None else ordered)
        async with AsyncExitStack() as stack:
            prepared_folders = {}
            folder_requests = local()
            consecutive_errors = 0
            last_progress = time.monotonic()

            def prepare_folder(folder):
                if not hasattr(folder_requests, "cloud"):
                    folder_requests.cloud = Cloud(token)
                client = folder_requests.cloud
                client.mkdir(folder)
                return client.list(folder)

            async def folder_listing(folder):
                if folder == "/":
                    return {}
                if folder not in prepared_folders:
                    async def prepare():
                        await folder_listing(str(PurePosixPath(folder).parent))
                        return await asyncio.to_thread(prepare_folder, folder)

                    prepared_folders[folder] = asyncio.create_task(prepare())
                return await prepared_folders[folder]

            async def worker(uploader):
                nonlocal consecutive_errors, last_progress
                while consecutive_errors < 20:
                    relative = next(tasks, None)
                    if relative is None:
                        return
                    local, size, mtime = changes[relative]
                    target = PurePosixPath(relative)
                    folder = str(target.parent)
                    try:
                        starting = local.lstat()
                        if not stat.S_ISREG(starting.st_mode) or is_link(starting):
                            raise RuntimeError("Local file type changed during sync")
                        size, mtime = starting.st_size, starting.st_mtime_ns
                        listing = await folder_listing(folder)
                        existing = listing.get(relative)
                        if relative in previous:
                            # A long-running queue can outlive the initial directory listing.
                            fresh = await asyncio.to_thread(Cloud(token).list, folder)
                            existing = fresh.get(relative)
                        transfers._snapshot(local, size, mtime)
                        if existing and (relative not in previous or existing.get("isdir")
                                         or str(existing["fs_id"]) != previous[relative][2]
                                         or existing["size"] != previous[relative][0]):
                            if existing.get("isdir") or existing["size"] != size:
                                result_summary["conflicts"] += 1
                                raise RuntimeError("Cloud file conflicts with the local file")
                            digest = await asyncio.to_thread(baidu.digests, local)
                            expected = await asyncio.to_thread(
                                baidu.download_digest, token, existing["fs_id"], size
                            )
                            if expected != digest[0]:
                                result_summary["conflicts"] += 1
                                raise RuntimeError("Cloud file conflicts with the local file")
                            file_id = str(existing["fs_id"])
                        else:
                            file_id = await upload_checked(
                                uploader, token, local, relative, size, mtime, previous.get(relative),
                                result_summary)
                        try:
                            current = local.lstat()
                        except FileNotFoundError:
                            current = None
                        changed = (current is None or not stat.S_ISREG(current.st_mode)
                                   or is_link(current)
                                   or (current.st_size, current.st_mtime_ns) != (size, mtime))
                        db.execute("INSERT OR REPLACE INTO synced VALUES (?, ?, ?, ?)",
                                   (relative, size, -1 if changed else mtime, file_id))
                        db.commit()
                        if changed:
                            result_summary["unstable"] += 1
                            print(f"File {relative} changed during upload", flush=True)
                        consecutive_errors = 0
                        result_summary["uploaded"] += 1
                        result_summary["uploaded_bytes"] += size
                        total_done = result_summary["uploaded"]
                        if total_done <= 2 or total_done % 100 == 0:
                            print(f"Uploaded or reconciled: {total_done:,}", flush=True)
                            if progress:
                                progress("upload")
                        elif progress and EVENTS and time.monotonic() - last_progress >= 1:
                            last_progress = time.monotonic()
                            progress("upload")
                    except (OSError, RuntimeError, TimeoutError) as exc:
                        result_summary["failed"] += 1
                        consecutive_errors += 1
                        details = error_details(exc)
                        key = " ".join(str(details[k]) for k in ("error_type", "stage", "cause", "provider_code")
                                       if k in details)
                        counts = result_summary.setdefault("error_counts", {})
                        counts[key] = counts.get(key, 0) + 1
                        if "first_error" not in result_summary:
                            result_summary["first_error"] = {"path": relative, **details}
                            if progress:
                                progress("upload")
                        if managed_round is None or counts[key] <= 3 or counts[key] % 100 == 0:
                            print(f"File {relative}: {key} (count {counts[key]})", flush=True)

            capacity = min(worker_count, limit) if limit is not None else worker_count
            count = min(capacity, len(changes))
            if any(entry[1] <= transfers.BLOCK for entry in changes.values()):
                uploaders = [await baidu.connect(stack, mcp_root, "upload", quiet_requests=True)
                             for _ in range(count)]
            else:
                uploaders = [None] * count
            await asyncio.gather(*(worker(uploader) for uploader in uploaders))
        if result_summary["failed"] and managed_round is None:
            raise RuntimeError(f"{result_summary['failed']} file operations failed; partial receipts are saved")
        print(f"Finished with {result_summary['uploaded']:,} uploads or reconciliations", flush=True)
        if managed_round is not None:
            return set(stale)
        return result_summary


def queue_missing(token, receipts, missing):
    """Recheck complete parent listings. Preserve old IDs, mark just these rows pending."""
    if not missing or len(missing) > 100:
        return False
    groups = defaultdict(set)
    for path in missing:
        groups[str(PurePosixPath(path).parent)].add(path)
    api = Cloud(token)
    for folder, names in groups.items():
        # Missing directory, failed page or reappearing name: stop, never infer mass loss.
        if api.list(str(PurePosixPath(folder).parent)).get(folder, {}).get("isdir") != 1:
            return False
        if names.intersection(api.list(folder)):
            return False
    with closing(sqlite3.connect(STATE)) as db, db:
        for path in missing:
            changed = db.execute(
                "UPDATE synced SET mtime=-1 WHERE path=? AND size=? AND mtime=? AND file_id=?",
                (path, *receipts[path]))
            if changed.rowcount != 1:
                raise RuntimeError("Receipt changed during verification")
    return True


def refresh_local_state(roots, report):
    candidates, _ = collect(roots)
    receipts, pending, stale = pending_state(candidates)
    guard_inventory(candidates, receipts, roots)
    report.update(pending=len(pending), stale=len(stale), receipt_count=len(receipts))
    return receipts, pending, stale


async def run_until_clean(roots, mcp_root, *, max_rounds, settle_seconds,
                          worker_count, report, summary_path=None, upload_only=True):
    def progress(phase, **values):
        report["phase"] = phase
        report["rounds"][-1].update(values)
        if summary_path is not None:
            write_summary(report, summary_path)

    for round_number in range(1, max_rounds + 1):
        round_report = {"round": round_number}
        report["rounds"].append(round_report)
        progress("inventory")
        stale_at_start = await sync(roots, mcp_root, check=False, limit=None,
                                    worker_count=worker_count, managed_round=round_report,
                                    progress=progress)
        progress("rescan")
        receipts, pending, stale = refresh_local_state(roots, report)
        if round_report["conflicts"]:
            return "cloud_conflict"
        if not pending and not round_report["failed"] and stale <= stale_at_start:
            token = baidu.baidu_token(mcp_root)
            progress("verify")
            current = {p: row for p, row in receipts.items() if p not in stale}
            try:
                verified = verify_receipts(token, current, progress=progress, repair_ids=True)
            except VerificationError as exc:
                round_report.update(error_details(exc))
                if exc.conflicts or not queue_missing(token, current, exc.missing):
                    raise
                pending = exc.missing
                report["pending"] = len(pending)
                progress("repair_queued", requeued=len(pending))
            else:
                receipts.update(current)
                progress("rescan", checked=verified)
                latest, pending, latest_stale = refresh_local_state(roots, report)
                if not pending and latest_stale == stale and latest == receipts:
                    report.update(cloud_verified=verified, retained=len(stale))
                    return "converged"
                stale = latest_stale
        round_report.update(pending=len(pending), stale=len(stale))
        if round_number < max_rounds:
            report["cloud_verified"] = None
            progress("retry_wait")
            await asyncio.sleep(settle_seconds * round_number)
    return "max_rounds"


def run_managed(args):
    report = {
        "status": "running", "phase": "starting", "rounds": [],
        "mode": "upload_only",
        "run_started": datetime.now().astimezone().isoformat(timespec="seconds"),
        "cloud_verified": None, "pending": None, "stale": None,
    }
    write_summary(report, args.summary_path)
    exit_code = 1
    try:
        reason = asyncio.run(run_until_clean(
            ROOTS, args.mcp_root, max_rounds=args.max_rounds,
            settle_seconds=args.settle_seconds, worker_count=args.workers, report=report,
            summary_path=args.summary_path, upload_only=args.upload_only,
        ))
        exit_code = {"converged": 0, "max_rounds": 2, "cloud_conflict": 1}[reason]
        report.update(status="verified" if exit_code == 0 else "incomplete", stop_reason=reason)
    except (KeyboardInterrupt, asyncio.CancelledError) as exc:
        exit_code = 130
        report.update(status="interrupted", stop_reason="interrupted", error_type=type(exc).__name__)
    except Exception as exc:
        report.update(status="failed", stop_reason="error", **error_details(exc))
    finally:
        if report["status"] == "running":
            report.update(status="interrupted", stop_reason="unexpected_exit")
        for field in ("uploaded", "failed", "deleted", "unstable", "conflicts"):
            report["total_" + field] = sum(row.get(field, 0) for row in report["rounds"])
        report.update(exit_code=exit_code,
                      run_finished=datetime.now().astimezone().isoformat(timespec="seconds"))
        write_summary(report, args.summary_path)
        print(json.dumps(report, ensure_ascii=False), flush=True)
    return exit_code


def canonical_root(path):
    """Normalize Windows 8.3 aliases without following symlinks or junctions."""
    raw = path.expanduser().absolute()
    for component in (*reversed(raw.parents), raw):
        if is_link(component.lstat()):
            raise ValueError("Source roots cannot traverse a link")
    return raw.resolve(strict=True)


def main():
    global ROOTS, CLOUD, STATE, SUMMARY, EVENTS
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("mcp_root", type=Path, nargs="?", default=None,
                        help="Path to the external Baidu uploader (needed for small loose files)")
    parser.add_argument("--root", action="append", type=Path, help="Local Git worktree, repeatable")
    parser.add_argument("--remote", help="Absolute netdisk directory")
    parser.add_argument("--pack-small", action="store_true",
                        help="Separate incremental ZIP archive of pending small working files")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--details", action="store_true",
                        help="With --check, also list folders and pending files in the JSON output")
    parser.add_argument("--events", action="store_true",
                        help="Print progress as JSON lines (used by webui.py)")
    parser.add_argument("--upload-only", action="store_true",
                        help="Upload and verify current files without deleting old cloud copies")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--repair-receipts", action="store_true",
                        help="With --verify, refresh changed IDs only after SHA-256 read-back")
    parser.add_argument("--retry-log", type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--settle-seconds", type=int, default=30)
    parser.add_argument("--summary-path", type=Path)
    args = parser.parse_args()
    if args.events:
        EVENTS = True
        transfers.notify = lambda path, sent, size: emit("part", path=path, sent=sent, size=size)
        if hasattr(signal, "SIGBREAK"):
            # A Windows child in its own group can only be interrupted by Ctrl+Break.
            signal.signal(signal.SIGBREAK, signal.default_int_handler)
    if args.root:
        try:
            ROOTS = tuple(canonical_root(p) for p in args.root)
        except (OSError, ValueError, RuntimeError):
            parser.error("Choose accessible source roots without links or junctions")
    if args.remote:
        CLOUD = args.remote.rstrip("/")
    if (not ROOTS or any(not r.name or not r.is_dir() for r in ROOTS)
            or len({r.name.casefold() for r in ROOTS}) != len(ROOTS)):
        parser.error("Choose existing Git roots with distinct names using --root")
    if (not CLOUD or not CLOUD.startswith("/") or CLOUD.startswith("//") or "\\" in CLOUD
            or ".." in PurePosixPath(CLOUD).parts or str(PurePosixPath(CLOUD)) != CLOUD):
        parser.error("Choose an absolute remote folder using --remote")
    if args.verify and (args.check or args.upload_only or args.pack_small):
        parser.error("--verify cannot be combined with check, upload or packing")
    if args.pack_small and (args.limit is not None or args.retry_log):
        parser.error("Pack mode cannot take --limit or --retry-log")
    if INCLUDE_METADATA and (args.root or args.remote):
        parser.error("Local profile uses fixed roots and destination")
    if not INCLUDE_METADATA:
        identity = json.dumps([CLOUD, sorted(str(r) for r in ROOTS)])
        STATE = STATE.parent / hashlib.sha256(identity.encode()).hexdigest()[:24] / STATE.name
        SUMMARY = STATE.with_name(SUMMARY.name)
        if any(STATE.parent.resolve().is_relative_to(r.resolve()) for r in ROOTS):
            parser.error("Keep the receipt directory outside source roots")
    if not args.upload_only and not args.verify:
        args.check = True
    if args.summary_path is None:
        args.summary_path = SUMMARY
    elif (args.summary_path.suffix.lower() != ".json" or args.summary_path.is_symlink()
          or any(args.summary_path.resolve().is_relative_to(root.resolve()) for root in ROOTS)):
        parser.error("Choose a JSON summary path outside the sources")
    if args.repair_receipts and not args.verify:
        parser.error("--repair-receipts requires --verify")
    if (args.workers < 1 or (args.limit is not None and args.limit < 1)
            or args.max_rounds < 1 or args.settle_seconds < 0):
        parser.error("Worker count, limits, rounds and settle time must be valid")
    try:
        if args.verify:
            with writer_lock() as acquired:
                if not acquired:
                    raise SystemExit(3)
                receipts = load_receipts()
                sources, _ = collect(ROOTS)
                guard_inventory(sources, receipts, ROOTS)
                active = {p: value for p, value in receipts.items() if p in sources}
                verify_receipts(baidu.baidu_token(args.mcp_root), active, sources=sources,
                                repair_ids=args.repair_receipts)
                if any(active.get(p, ())[:2] != entry[1:] for p, entry in sources.items()):
                    raise SystemExit(2)
                return
        if args.pack_small:
            import small_packs
            with (writer_lock() if not args.check else nullcontext(True)) as acquired:
                if not acquired:
                    raise SystemExit(3)
                files, _ = collect(ROOTS)
                old = load_receipts()
                guard_inventory(files, old, ROOTS)
                small_packs.run(sys.modules[__name__], files, old, args)
            return
        retry_paths = None
        if args.retry_log:
            retry_paths = set(re.findall(r"^File (/[^\n:]+): ",
                                         args.retry_log.read_text(encoding="utf-8"), re.M))
        if args.check:
            result = asyncio.run(sync(ROOTS, args.mcp_root, check=True, limit=args.limit,
                                      worker_count=args.workers, retry_paths=retry_paths,
                                      details=args.details))
            print(json.dumps(result, ensure_ascii=False), flush=True)
            return
        with writer_lock() as acquired:
            if not acquired:
                print("The current Git file sync is already running.", flush=True)
                raise SystemExit(3)
            if args.limit is not None or retry_paths is not None:
                asyncio.run(sync(ROOTS, args.mcp_root, check=False, limit=args.limit,
                                 worker_count=args.workers, retry_paths=retry_paths))
                return
            raise SystemExit(run_managed(args))
    except Exception as exc:
        print(json.dumps(error_details(exc), ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
