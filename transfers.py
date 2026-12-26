"""Restartable uploads. The checkpoint is valid for one path, content and upload ID."""
import hashlib
import json
import os
from pathlib import PurePosixPath
import random
import stat
import tempfile
import time

import requests

BLOCK = 4 * 1024 * 1024
PART_URL = "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2"
notify = None  # optional callable(remote, sent_bytes, size)


class TransferError(RuntimeError):
    def __init__(self, stage, code=None):
        self.stage = stage
        self.code = code if type(code) is int else None
        super().__init__(stage)


class Conflict(RuntimeError):
    pass


def _md5(data):
    # The storage API requires an MD5 for each part, not for file identity.
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _save(path, record):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def _part(api, remote, uid, index, data, expected):
    for attempt in range(3):
        try:
            args = dict(method="upload", access_token=api.token, type="tmpfile",
                        partseq=index, path=remote, uploadid=uid)
            with api.session.post(PART_URL, params=args, files={"file": ("part", data)},
                                  timeout=(25, 120), allow_redirects=False) as response:
                response.raise_for_status()
                result = response.json()
            if not isinstance(result, dict):
                raise TransferError("block_response")
            if result.get("md5") != expected:
                raise TransferError("block_digest", result.get("error_code", result.get("errno")))
            return
        except (ValueError, requests.RequestException):
            if attempt == 2:
                raise ConnectionError("part transfer interrupted") from None
            time.sleep(2 ** attempt + random.random())


def _snapshot(source, size, mtime):
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024
            or (info.st_size, info.st_mtime_ns) != (size, mtime)):
        raise TransferError("source_changed")


def send(api, source, remote, size, mtime, previous, directory):
    """Upload in order. Lost final responses are reconciled by the caller."""
    _snapshot(source, size, mtime)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal = directory / (hashlib.sha256(remote.encode()).hexdigest() + ".json")
    digest = hashlib.sha256()
    blocks = []
    with source.open("rb") as stream:
        while data := stream.read(BLOCK):
            digest.update(data)
            blocks.append(_md5(data))
    _snapshot(source, size, mtime)
    if not blocks:
        raise TransferError("empty_volume")
    fingerprint = digest.hexdigest()
    record = {}
    if journal.exists():
        try:
            record = json.loads(journal.read_text(encoding="utf-8"))
        except ValueError:
            record = {}
    # Never carry a part index into a new session, even for an unchanged file.
    replace = previous is not None
    params = dict(path=remote, size=size, isdir=0, rtype=3 if replace else 0,
                  block_list=json.dumps(blocks, separators=(",", ":")))
    if not (isinstance(record, dict) and record.get("sha256") == fingerprint
            and record.get("block") == BLOCK and record.get("path") == remote
            and record.get("replace") == replace
            and isinstance(record.get("uid"), str) and record["uid"]
            and type(record.get("next")) is int and 0 <= record["next"] <= len(blocks)):
        reply = api.request("precreate", data=dict(params, autoinit=1))
        if reply.get("errno") != 0 or not reply.get("uploadid"):
            raise TransferError("precreate", reply.get("errno"))
        record = dict(uid=str(reply["uploadid"]), sha256=fingerprint, path=remote,
                      block=BLOCK, next=0, replace=replace)
        _save(journal, record)
    uid = record["uid"]
    try:
        with source.open("rb") as stream:
            stream.seek(record["next"] * BLOCK)
            for i in range(record["next"], len(blocks)):
                data = stream.read(BLOCK)
                if _md5(data) != blocks[i]:
                    raise TransferError("source_changed")
                _part(api, remote, uid, i, data, blocks[i])
                record["next"] = i + 1
                _save(journal, record)
                if notify:
                    notify(remote, min(size, (i + 1) * BLOCK), size)
        _snapshot(source, size, mtime)
        # Re-read the destination after the potentially long transfer.
        row = api.list(str(PurePosixPath(remote).parent)).get(remote)
        if row and (previous is None or row.get("isdir") != 0
                    or (row.get("size"), str(row.get("fs_id"))) != (previous[0], previous[2])):
            raise Conflict("remote changed")
        try:
            reply = api.request("create", data=dict(params, uploadid=uid))
        except RuntimeError:
            raise ConnectionError("confirmation unavailable") from None
        if reply.get("errno") != 0 or not str(reply.get("fs_id", "")).isdigit():
            raise TransferError("finalize", reply.get("errno"))
        if reply.get("path", remote) != remote or reply.get("size", size) != size:
            raise TransferError("finalize_mismatch")
    except TransferError:
        # Expired sessions and rejected checksums must not reuse a stale cursor.
        journal.unlink(missing_ok=True)
        raise
    journal.unlink(missing_ok=True)
    return dict(status="success", fs_id=reply["fs_id"], remote_path=remote, size=size)
