"""End-to-end offline tests, using temporary Git worktrees and a memory cloud."""
import asyncio
from contextlib import ExitStack, closing
import hashlib
import importlib
import io
import json
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
import zipfile

import small_packs
import transfers

sync = importlib.import_module("Sync-ResearchGit")


class FakeCloud:
    token = "offline"

    def __init__(self):
        self.rows = {}
        self.data = {}
        self.writes = []
        self.ident = 0

    def list(self, folder, **kwargs):
        return {p: row.copy() for p, row in self.rows.items()
                if str(PurePosixPath(p).parent) == folder}

    def mkdir(self, path):
        if path not in self.rows:
            self.rows[path] = dict(isdir=1, path=path, size=0, fs_id=0)

    def request(self, method, *, fsids):
        assert method == "filemetas"
        ids = json.loads(fsids)
        return {"errno": 0, "list": [r for r in self.rows.values() if r["fs_id"] in ids]}

    def put(self, path, data):
        self.ident += 1
        self.writes.append(path)
        self.rows[path] = dict(path=path, isdir=0, size=len(data), fs_id=self.ident)
        self.data[str(self.ident)] = data
        return dict(status="success", fs_id=self.ident, remote_path=path, size=len(data))

    async def upload(self, client, method, params, timeout):
        assert method == "upload_file"
        source = Path(params["local_file_path"])
        return self.put(params["remote_path"] + "/" + source.name, source.read_bytes())

    def readback(self, token, fid, size):
        data = self.data[str(fid)]
        assert len(data) == size
        return hashlib.sha256(data).hexdigest()


class ManualTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.tmp / "project"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.source = self.repo / "文稿.md"
        self.source.write_bytes(b"original note")
        self.path = "/backup/project/" + self.source.name
        self.api = FakeCloud()
        stack.enter_context(patch.multiple(sync, ROOTS=(self.repo,), CLOUD="/backup",
                                           STATE=self.tmp / "receipts.sqlite3",
                                           SUMMARY=self.tmp / "summary.json",
                                           INCLUDE_METADATA=False, Cloud=Mock(return_value=self.api)))
        stack.enter_context(patch.multiple(
            sync.baidu, baidu_token=Mock(return_value="offline"), check_quota=Mock(),
            call=AsyncMock(side_effect=self.api.upload), download_digest=Mock(side_effect=self.api.readback),
            connect=AsyncMock(return_value=None)))
        stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("network")))
        stack.enter_context(patch("builtins.print"))
        self.args = Mock(mcp_root=self.tmp, workers=2, max_rounds=3, settle_seconds=0,
                         summary_path=sync.SUMMARY, upload_only=True, check=False)

    def run_sync(self, code=0):
        actual = sync.run_managed(self.args)
        report = json.loads(sync.SUMMARY.read_text(encoding="utf8"))
        self.assertEqual(actual, code, report)
        return report

    def test_roundtrip_preserves_unmanaged_and_excluded_files(self):
        (self.repo / ".gitignore").write_text("ignored*\n", encoding="utf8")
        (self.repo / "ignored.data").write_bytes(b"local")
        self.api.put("/backup/project/handmade", b"mine")
        self.assertEqual(self.run_sync()["total_uploaded"], 2)
        self.assertEqual(self.run_sync()["total_uploaded"], 0)
        self.assertEqual(len(self.api.writes), 3)
        self.assertNotIn("/backup/project/ignored.data", self.api.rows)
        self.source.unlink()
        self.assertEqual(self.run_sync()["retained"], 1)
        self.assertIn(self.path, self.api.rows)
        self.assertIn("/backup/project/handmade", self.api.rows)

    def test_missing_remote_is_requeued_then_uploaded(self):
        self.run_sync()
        del self.api.rows[self.path]
        report = self.run_sync()
        self.assertEqual(report["rounds"][0]["requeued"], 1)
        self.assertEqual(self.api.writes, [self.path, self.path])
        self.assertEqual(report["cloud_verified"], 1)

    def test_missing_folder_cannot_trigger_mass_repair(self):
        self.run_sync()
        before = sync.load_receipts()
        self.api.rows.clear()
        self.assertEqual(self.run_sync(1)["missing"], 1)
        self.assertEqual(sync.load_receipts(), before)
        self.assertEqual(len(self.api.writes), 1)

    def test_remote_edit_stays_intact(self):
        self.run_sync()
        self.api.put(self.path, b"different 123")
        self.assertEqual(self.run_sync(1)["changed"], 1)
        self.assertEqual(len(self.api.writes), 2)
        self.source.write_bytes(b"also changed")
        self.assertEqual(self.run_sync(1)["stop_reason"], "cloud_conflict")
        self.assertEqual(len(self.api.writes), 2)

    def test_timed_out_ack_recovered_without_second_write(self):
        async def lost(*args, **kwargs):
            await self.api.upload(*args, **kwargs)
            raise TimeoutError("hidden")

        sync.baidu.call.side_effect = lost
        with patch.object(asyncio, "sleep", AsyncMock()):
            report = self.run_sync()
        self.assertEqual(report["rounds"][0]["retries"], 1)
        self.assertNotIn("hidden", str(report))
        self.assertEqual(len(self.api.writes), 1)

    def test_incomplete_page_never_means_empty(self):
        self.run_sync()
        old = sync.load_receipts()
        del self.api.rows[self.path]
        with patch.object(self.api, "list", side_effect=RuntimeError("network")):
            self.run_sync(1)
        self.assertEqual(sync.load_receipts(), old)
        self.assertEqual(len(self.api.writes), 1)

    def test_empty_source_stops_before_authorization(self):
        self.source.unlink()
        self.assertEqual(self.run_sync(1)["reason"], "empty_source")
        sync.baidu.baidu_token.assert_not_called()

    def test_git_repack_does_not_count_as_mass_loss(self):
        receipts = {f"/backup/project/nested/.git/objects/{n}": (1, 1, "1") for n in range(150)}
        receipts[self.path] = (1, 1, "42")
        sync.guard_inventory({self.path: None}, receipts, sync.ROOTS)

    def test_abnormal_drop_and_large_repair_stopped(self):
        receipts = {f"/backup/project/{n}": (1, 1, "1") for n in range(101)}
        with self.assertRaises(sync.InventoryError):
            sync.guard_inventory({self.path: None}, receipts, sync.ROOTS)
        self.assertFalse(sync.queue_missing("offline", receipts, set(receipts)))

    def test_default_and_check_are_offline_no_receipt(self):
        for flags in ([], ["--check", "--upload-only"], ["--pack-small", "--check"]):
            with patch.object(sys, "argv", ["sync", *flags]):
                sync.main()
        sync.baidu.baidu_token.assert_not_called()
        self.assertFalse(list(self.tmp.rglob("*.sqlite3")))
        self.assertEqual(self.api.writes, [])

    def test_verify_does_not_upload_and_reports_pending(self):
        with patch.object(sys, "argv", ["sync", "--verify"]), self.assertRaises(SystemExit) as ex:
            sync.main()
        self.assertEqual(ex.exception.code, 2)
        sync.baidu.call.assert_not_called()

    def test_resume_after_committed_files(self):
        (self.repo / "a.bin").write_bytes(b"ok")
        self.args.max_rounds = 1

        async def one_bad(client, method, params, timeout):
            if params["local_file_path"].endswith(".md"):
                return {"message": "irrelevant", "errno": -1}
            return await self.api.upload(client, method, params, timeout)

        sync.baidu.call.side_effect = one_bad
        self.assertEqual(self.run_sync(2)["pending"], 1)
        sync.baidu.call.side_effect = self.api.upload
        self.assertEqual(self.run_sync()["total_uploaded"], 1)
        self.assertEqual(len(self.api.writes), 2)

    def test_local_update_requires_fresh_remote_identity(self):
        self.run_sync()
        self.source.write_bytes(b"new contents")
        original = self.api.list
        def race(folder, **kw):
            old = original(folder, **kw)
            if folder == "/backup/project" and len(self.api.writes)==1:
                self.api.put(self.path, b"edited in another app")
            return old
        with patch.object(self.api,"list",side_effect=race):
            self.assertEqual(self.run_sync(1)["total_conflicts"],1)
        self.assertEqual(len(self.api.writes), 2)

    def test_member_replaced_during_pack_cannot_be_confirmed(self):
        files = sync.collect(sync.ROOTS)[0]
        batch = next(small_packs.batches(files, {}, {}))
        self.source.write_bytes(b"long replacement after scan")
        with self.assertRaises(transfers.TransferError):
            small_packs.write_volume(self.tmp, sync.CLOUD, batch)

    def test_source_alias_is_normalized_without_following_links(self):
        alias = Path(tempfile.gettempdir()) / self.tmp.name / self.repo.name
        self.assertEqual(sync.canonical_root(alias), self.repo)
        with patch.object(sync, "is_link", return_value=True), self.assertRaises(ValueError):
            sync.canonical_root(alias)
        with (patch.object(sys, "argv", ["sync", "--root", str(alias), "--remote", "/demo", "--check"]),
              patch.object(sync, "STATE", self.tmp / "empty.sqlite3"),
              patch.object(sync, "SUMMARY", self.tmp / "empty.json")):
            sync.main()
        sync.baidu.baidu_token.assert_not_called()

    def test_empty_or_ambiguous_remote_rejected_before_writes(self):
        for folder in ("/", "/../root", "//other"):
            with (patch.object(sys, "argv", ["sync", "--remote", folder, "--upload-only"]),
                  patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit)):
                sync.main()
        sync.baidu.baidu_token.assert_not_called()

    def test_archive_increment_and_restore(self):
        (self.repo / "a.txt").write_bytes(b"x")
        (self.repo / "big").write_bytes(b"b" * small_packs.MAX_FILE)

        def put(api, local, remote, *_):
            return api.put(remote, local.read_bytes())

        def archive():
            small_packs.run(sync, sync.collect(sync.ROOTS)[0], {}, self.args)

        with patch.object(transfers, "send", side_effect=put):
            archive()
            archive()
            self.assertEqual(len(self.api.writes), 1)
            content = self.api.data["1"]
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                items = json.loads(z.read(small_packs.MANIFEST))
                self.assertEqual(len(items), 2)
                for row in items:
                    self.assertEqual(hashlib.sha256(z.read(row["path"])).hexdigest(), row["sha256"])
                    self.assertEqual(z.read(row["path"]), (self.tmp / row["path"]).read_bytes())
            self.source.write_bytes(b"updated")
            archive()
            self.assertEqual(len(self.api.writes), 2)
            with zipfile.ZipFile(io.BytesIO(self.api.data["2"])) as z:
                self.assertEqual(len(json.loads(z.read(small_packs.MANIFEST))), 1)
            self.assertFalse(sync.STATE.exists())

    def test_bad_zip_never_gets_a_receipt(self):
        def put(api, local, remote, *_):
            return api.put(remote, local.read_bytes())

        sync.baidu.download_digest.side_effect = lambda *_: "wrong"
        with patch.object(transfers, "send", side_effect=put), self.assertRaises(transfers.Conflict):
            small_packs.run(sync, sync.collect(sync.ROOTS)[0], {}, self.args)
        with closing(sqlite3.connect(self.tmp / "small-packs.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM members").fetchone()[0], 0)

    def test_part_resume_and_changed_content_reset(self):
        for change, want in ((False, [1, 2]), (True, [0, 1, 2])):
            folder = self.tmp / str(change)
            local = self.tmp / "data"
            local.write_bytes(b"abcdef")
            api = Mock()
            api.list.return_value = {}
            api.request.side_effect = lambda method, **kw: (
                dict(errno=0, uploadid="session") if method == "precreate" else dict(errno=0, fs_id=55))

            def send():
                return transfers.send(api, local, "/backup/data", 6, local.stat().st_mtime_ns, None, folder)

            with patch.object(transfers, "BLOCK", 2), patch.object(transfers, "_part") as part:
                part.side_effect = [None, ConnectionError()]
                with self.assertRaises(ConnectionError):
                    send()
                if change:
                    local.write_bytes(b"ghijkl")
                part.reset_mock()
                part.side_effect = None
                self.assertEqual(send()["fs_id"], 55)
                self.assertEqual([c.args[3] for c in part.call_args_list], want)
                self.assertFalse(list(folder.glob("*.json")))

    def test_large_file_confirmation_requires_intact_destination(self):
        local = self.tmp / "data"
        local.write_bytes(b"abcdef")
        api = Mock()
        api.list.return_value = {self.path: dict(fs_id=78, size=5, isdir=0)}
        api.request.return_value = dict(errno=0, uploadid="kept")
        with patch.object(transfers, "BLOCK", 2), patch.object(transfers, "_part"):
            with self.assertRaises(transfers.Conflict):
                transfers.send(api, local, self.path, 6, local.stat().st_mtime_ns,
                               (5, 1, "77"), self.tmp / "parts")
        self.assertEqual([c.args[0] for c in api.request.call_args_list], ["precreate"])

    def test_part_md5_must_match(self):
        api = MagicMock()
        result = api.session.post.return_value.__enter__.return_value
        result.json.return_value = {"md5": "bad"}
        with self.assertRaises(transfers.TransferError):
            transfers._part(api, self.path, "session", 0, b"block", "other")


if __name__ == "__main__":
    unittest.main()
