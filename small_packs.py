"""Optional append-only ZIPs. Separate receipts never replace loose-file evidence."""
from contextlib import closing
import hashlib
import json
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile
import zipfile

import transfers

MAX_FILE = 64 * 1024
MAX_ITEMS = 1000
MAX_VOLUME = 32 * 1024 * 1024
MANIFEST = "__inventory__.json"


def batches(files, old, archived):
    batch, total = [], 0
    for path in sorted(files):
        local, n, t = files[path]
        if n >= MAX_FILE or ".git" in PurePosixPath(path).parts:
            continue
        if old.get(path, ())[:2] == (n, t) or archived.get(path) == (n, t):
            continue
        if batch and (len(batch) >= MAX_ITEMS or total + n > MAX_VOLUME):
            yield batch
            batch, total = [], 0
        batch.append((path, local, n, t))
        total += n
    if batch:
        yield batch


def write_volume(folder, prefix, batch):
    staged = folder / "volume.zip"
    inventory = []

    def entry(z, name, content):
        # Fixed timestamps make retries deterministic for an unchanged batch.
        z.writestr(zipfile.ZipInfo(name), content, compress_type=zipfile.ZIP_DEFLATED)

    with zipfile.ZipFile(staged, mode="w") as z:
        for path, source, n, t in batch:
            if not path.startswith(prefix + "/"):
                raise ValueError("source outside prefix")
            name = path[len(prefix) + 1:]
            if (not name or name.startswith("/") or "\\" in name or ":" in name
                    or ".." in name.split("/") or name == MANIFEST):
                raise ValueError("unsafe member")
            transfers._snapshot(source, n, t)
            with source.open("rb") as stream:
                data = stream.read(n + 1)
            transfers._snapshot(source, n, t)
            if len(data) != n:
                raise transfers.TransferError("source_changed")
            entry(z, name, data)
            inventory.append(dict(path=name, size=n, mtime_ns=t, sha256=hashlib.sha256(data).hexdigest()))
        entry(z, MANIFEST, json.dumps(inventory, ensure_ascii=False).encode())
    with zipfile.ZipFile(staged) as z:
        if z.testzip() or z.namelist() != [r["path"] for r in inventory] + [MANIFEST]:
            raise ValueError("invalid ZIP")
    with staged.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    result = folder / (digest + ".zip")
    staged.replace(result)
    return result, digest


def store_volume(sync, api, directory, batch):
    with tempfile.TemporaryDirectory(dir=sync.STATE.parent) as tmp:
        archive, digest = write_volume(Path(tmp), sync.CLOUD, batch)
        remote = directory + "/" + archive.name
        info = archive.stat()
        row = api.list(directory).get(remote)
        if row is None:
            sync.baidu.check_quota(api.token, info.st_size)
            result = transfers.send(api, archive, remote, info.st_size, info.st_mtime_ns,
                                    None, sync.STATE.parent / "parts")
            file_id = str(result["fs_id"])
        else:
            file_id = str(row.get("fs_id"))
        if not file_id.isdigit():
            raise transfers.Conflict("invalid ZIP ID")
        if sync.baidu.download_digest(api.token, file_id, info.st_size) != digest:
            raise transfers.Conflict("ZIP digest mismatch")
        row = api.list(directory).get(remote)
        if (not row or row.get("isdir") != 0 or row.get("size") != info.st_size
                or str(row.get("fs_id")) != file_id):
            raise transfers.Conflict("ZIP changed during verification")
        return remote, info.st_size, file_id


def run(sync, files, old, args):
    path = sync.STATE.with_name("small-packs.sqlite3")
    directory = sync.CLOUD + "/_small_packs"
    if any(name.startswith(directory + "/") for name in files):
        raise ValueError("reserved archive directory")
    uri = path.as_uri() + "?mode=ro" if args.check and path.exists() else (
        ":memory:" if args.check else path.as_uri())
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if not args.check or uri == ":memory:":
            db.execute("CREATE TABLE IF NOT EXISTS volumes (path TEXT PRIMARY KEY, size INT, file_id TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS members "
                       "(path TEXT PRIMARY KEY, size INT, mtime INT, volume TEXT REFERENCES volumes(path))")
        volumes = {p: (n, 0, fid) for p, n, fid in db.execute("SELECT path,size,file_id FROM volumes")}
        archived = {p: (n, t) for p, n, t in db.execute("SELECT path,size,mtime FROM members")}
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("incomplete archive catalog")
        queue = list(batches(files, old, archived))
        result = dict(mode="small_packs", volumes=len(queue), pending=sum(map(len, queue)),
                      bytes=sum(item[2] for group in queue for item in group),
                      confirmed=0, deleted=0)
        if args.check:
            print(json.dumps(dict(result, status="preview")))
            return
        summary = sync.STATE.with_name("small-packs-summary.json")
        result.update(status="running")
        sync.write_summary(result, summary)
        try:
            token = sync.baidu.baidu_token(args.mcp_root)
            if volumes:
                sync.verify_receipts(token, volumes)
            api = sync.Cloud(token)
            if queue:
                for folder in reversed(PurePosixPath(directory).parents):
                    if str(folder) != "/":
                        api.mkdir(str(folder))
                api.mkdir(directory)
            for group in queue:
                remote, size, fid = store_volume(sync, api, directory, group)
                with db:
                    db.execute("INSERT OR REPLACE INTO volumes VALUES(?,?,?)", (remote, size, fid))
                    db.executemany("INSERT OR REPLACE INTO members VALUES(?,?,?,?)",
                                   [(p, n, t, remote) for p, _, n, t in group])
                result["confirmed"] += len(group)
                result["pending"] -= len(group)
                sync.write_summary(result, summary)
            result.update(status="verified")
        except BaseException as exc:
            result.update(status="failed", error_type=type(exc).__name__)
            raise
        finally:
            sync.write_summary(result, summary)
            print(json.dumps(result))
