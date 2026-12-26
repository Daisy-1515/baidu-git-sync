"""Offline regression checks. No account or network required."""

import asyncio
import json
from contextlib import closing
from importlib import import_module
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

syncer = import_module("Sync-ResearchGit")


class SyncTests(unittest.TestCase):
    def test_sparse_inventory_skips_absent_directories_but_includes_present_files(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            sparse = Mock(returncode=0, stdout=b"file\0absent/\0")
            full = Mock(returncode=0, stdout=b"file\0absent/tracked\0")
            with patch.object(syncer.subprocess, "run", side_effect=[sparse, sparse, full]) as run:
                self.assertEqual(syncer.git_listing(repo), ["file"])
                self.assertIn("--sparse", run.call_args.args[0])
                self.assertEqual(run.call_count, 1)
                (repo / "absent").mkdir()
                (repo / "absent" / "tracked").touch()
                self.assertEqual(syncer.git_listing(repo), ["file", "absent/tracked"])
                self.assertEqual(run.call_count, 3)
                self.assertNotIn("--sparse", run.call_args.args[0])

    def test_only_approved_checkout_gets_command_scoped_trust(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "approved"
            (repo / ".git").mkdir(parents=True)
            with (patch.object(syncer, "TRUSTED_WORKTREE", repo),
                  patch.object(syncer.subprocess, "run", return_value=Mock(
                      returncode=0, stdout=b"file\0")) as run):
                syncer.git_listing(repo)
                args = run.call_args.args[0]
                self.assertIn(f"safe.directory={repo.as_posix()}", args)
                self.assertIn("core.fsmonitor=false", args)
                self.assertNotIn("safe.directory=*", args)
                syncer.git_listing(repo.parent / "other")
                self.assertFalse(any(a.startswith("safe.directory=") for a in run.call_args.args[0]))

    def test_failed_inventory_is_diagnostic_and_never_deletes(self):
        for stderr, reason in [(b"fatal: detected dubious ownership\nsecret-value", "git_dubious_ownership"),
                               (b"not a git repository", "git_repository_unavailable"),
                               (b"", "git_ls_files_failed")]:
            with self.subTest(reason=reason), TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                (root / ".git").mkdir()
                args = Mock(summary_path=root / "summary.json", mcp_root=root, workers=1,
                            max_rounds=1, settle_seconds=0)
                with (patch.object(syncer, "ROOTS", (root,)),
                      patch.object(syncer, "repositories", return_value=[root / "nested"]),
                      patch.object(syncer.subprocess, "run", return_value=Mock(returncode=128, stderr=stderr)),
                      patch.object(syncer.Cloud, "delete", create=True) as delete,
                      patch.object(syncer.baidu, "baidu_token") as authorize,
                      patch("builtins.print")):
                    self.assertEqual(syncer.run_managed(args), 1)
                body = args.summary_path.read_text(encoding="utf-8")
                report = json.loads(body)
                self.assertEqual(report["phase"], "inventory")
                self.assertEqual(report["reason"], reason)
                self.assertEqual(report["repository"], (root / "nested").as_posix())
                self.assertEqual(report["git_exit_code"], 128)
                self.assertNotIn("secret-value", body)
                delete.assert_not_called()
                authorize.assert_not_called()
        self.assertEqual(syncer.error_details(RuntimeError("unsafe-value")), {"error_type": "RuntimeError"})

    def test_metadata_checks_all_batches_and_falls_back_for_missing_row(self):
        receipts = {f"/dir/{i}": (10, 1, str(i)) for i in range(101)}
        rows = {p: dict(path=p, fs_id=int(r[2]), size=10, isdir=0) for p, r in receipts.items()}
        cloud = Mock()
        cloud.request.side_effect = lambda method, fsids: {
            "errno": 0, "list": [rows[f"/dir/{i}"] for i in json.loads(fsids) if i != 4]}
        cloud.list.return_value = rows
        with patch.object(syncer, "Cloud", return_value=cloud):
            self.assertEqual(syncer.verify_receipts("placeholder", receipts), 101)
            self.assertEqual(cloud.request.call_count, 2)
            cloud.list.assert_called_once_with("/dir", missing_ok=True)
            for changed in ({"size": 9}, {"fs_id": 10}, {"path": "/moved"}, {"isdir": 1}):
                with self.subTest(changed=changed):
                    cloud.list.return_value = {"/dir/4": {**rows["/dir/4"], **changed}}
                    with self.assertRaisesRegex(RuntimeError, "verification failed"):
                        syncer.verify_receipts("placeholder", receipts)

    def run_rounds(self, states, attempts, max_rounds=3, upload_only=False):
        report = {"rounds": [], "cloud_verified": None}
        verify = Mock(return_value=1)
        delete = Mock()

        async def upload(*_args, managed_round, **_kwargs):
            outcome = next(attempts)
            managed_round.update(outcome)
            return set(outcome.get("stale_at_start", ()))

        with (patch.object(syncer, "sync", AsyncMock(side_effect=upload)),
              patch.object(syncer, "refresh_local_state", side_effect=states),
              patch.object(syncer, "verify_receipts", verify),
              patch.object(syncer.Cloud, "delete", delete, create=True),
              patch.object(syncer.baidu, "baidu_token", return_value="test-placeholder")):
            reason = asyncio.run(syncer.run_until_clean(
                syncer.ROOTS, Path("."), max_rounds=max_rounds, settle_seconds=0,
                worker_count=1, report=report, upload_only=upload_only,
            ))
        return reason, report, verify, delete

    def test_retry_preserves_report_and_verifies_after_convergence(self):
        pending = ({}, {"file"}, set())
        clean = ({"file": (1, 2, "3")}, set(), set())
        reason, report, verify, delete = self.run_rounds(
            [pending, clean, clean],
            iter([{"failed": 1, "conflicts": 0}, {"failed": 0, "conflicts": 0, "uploaded": 1}]),
        )
        self.assertEqual(reason, "converged")
        self.assertEqual([row["failed"] for row in report["rounds"]], [1, 0])
        self.assertEqual(report["cloud_verified"], 1)
        verify.assert_called_once()
        delete.assert_not_called()

    def test_file_changes_during_verification_requires_another_round(self):
        clean = ({}, set(), set())
        pending = ({}, {"file"}, set())
        reason, _, verify, _ = self.run_rounds(
            [clean, pending, clean, clean], iter([{"failed": 0, "conflicts": 0}] * 2),
        )
        self.assertEqual(reason, "converged")
        self.assertEqual(verify.call_count, 2)

    def test_upload_only_verifies_and_retains_old_copies(self):
        current = {"new": (1, 2, "3")}
        state = ({**current, "old": (2, 3, "4")}, set(), {"old"})
        attempt = {"failed": 0, "conflicts": 0, "stale_at_start": ["old"]}
        reason, report, verify, delete = self.run_rounds(
            [state, state], iter([attempt]), max_rounds=1, upload_only=True)
        self.assertEqual(reason, "converged")
        self.assertEqual(report["retained"], 1)
        self.assertEqual(verify.call_args.args[1], current)
        self.assertEqual(report["cloud_verified"], 1)
        delete.assert_not_called()

    def test_pending_files_prevent_deletion(self):
        state = ({}, {"new-pack"}, {"old-pack"})
        reason, _, verify, delete = self.run_rounds(
            [state, state, state], iter([{"failed": 0, "conflicts": 0}] * 3),
        )
        self.assertEqual(reason, "max_rounds")
        verify.assert_not_called()
        delete.assert_not_called()

    def test_newly_missing_file_is_not_deleted_in_the_same_round(self):
        state = ({}, set(), {"old-pack"})
        reason, _, verify, delete = self.run_rounds(
            [state], iter([{"failed": 0, "conflicts": 0}]), max_rounds=1,
        )
        self.assertEqual(reason, "max_rounds")
        verify.assert_not_called()
        delete.assert_not_called()

    def test_no_cloud_deletion_api_in_any_mode(self):
        self.assertFalse(hasattr(syncer.Cloud, "delete"))
        self.assertFalse(hasattr(syncer, "delete_synced"))
        clean = ({"old": (2, 3, "4")}, set(), {"old"})
        attempt = {"stale_at_start": ["old"], "failed": 0, "conflicts": 0}
        reason, report, _, delete = self.run_rounds(
            [clean, clean], iter([attempt]), max_rounds=1, upload_only=False,
        )
        self.assertEqual(reason, "converged")
        self.assertEqual(report["retained"], 1)
        delete.assert_not_called()

    def test_interrupt_summary_is_terminal(self):
        with TemporaryDirectory() as tmp:
            args = Mock(summary_path=Path(tmp) / "summary.json", mcp_root=Path(tmp),
                        max_rounds=1, settle_seconds=0, workers=1)
            with (patch.object(syncer, "run_until_clean", AsyncMock(side_effect=KeyboardInterrupt)),
                  patch("builtins.print")):
                self.assertEqual(syncer.run_managed(args), 130)
            report = json.loads(args.summary_path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "interrupted")
            self.assertIn("run_finished", report)

    def test_retry_reads_remote_before_repeating_write(self):
        with TemporaryDirectory() as tmp:
            local = Path(tmp) / "f"
            local.write_bytes(b"abc")
            path = "/dir/f"
            digest = syncer.baidu.digests(local)[0]
            failure = {"status": "error", "message": "文件上传失败: ReadTimeout secret123"}
            success = {"status": "success", "fs_id": 5, "size": 3, "remote_path": path}
            row = {"path": path, "size": 3, "fs_id": 6, "isdir": 0}
            for listing, expected_hash, result, calls in (
                    ({}, "", "5", 2), ({path: row}, digest, "6", 1), ({path: row}, "different", None, 1)):
                report = {"conflicts": 0}
                with (patch.object(syncer.baidu, "call", AsyncMock(side_effect=[failure, success])) as upload,
                      patch.object(syncer, "Cloud") as cloud, patch.object(asyncio, "sleep", AsyncMock()),
                      patch.object(syncer.baidu, "download_digest", return_value=expected_hash)):
                    cloud.return_value.list.return_value = listing
                    task = syncer.upload_checked(None, "test", local, path, 3, local.stat().st_mtime_ns, None, report)
                    if result:
                        self.assertEqual(asyncio.run(task), result)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "conflicts"):
                            asyncio.run(task)
                        self.assertEqual(report["conflicts"], 1)
                    self.assertEqual(upload.await_count, calls)
                    self.assertEqual(report["first_retry"]["cause"], "ReadTimeout")
                    self.assertNotIn("secret123", json.dumps(report))

    def test_numeric_provider_error_is_sanitized_and_not_immediately_retried(self):
        problem = {"status": "error", "message": '预创建文件失败: {"errno":-6,"note":"secret123"}'}
        with patch.object(syncer.baidu, "call", AsyncMock(return_value=problem)) as upload:
            with self.assertRaises(syncer.UploadError) as caught:
                asyncio.run(syncer.upload_checked(None, "test", Path("f"), "/dir/f", 3, 2, None, {}))
            self.assertEqual(upload.await_count, 1)
            details = syncer.error_details(caught.exception)
            self.assertEqual(details["provider_code"], -6)
            self.assertEqual(details["stage"], "precreate")
            self.assertNotIn("secret123", json.dumps(details))

    def test_only_rebind_a_stable_verified_copy(self):
        with TemporaryDirectory() as tmp:
            local = Path(tmp) / "f"
            local.write_bytes(b"abc")
            path = "/dir/f"
            mtime = local.stat().st_mtime_ns
            state = Path(tmp) / "state.db"
            with closing(sqlite3.connect(state)) as db, db:
                db.execute("CREATE TABLE synced (path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, file_id TEXT)")
                db.execute("INSERT INTO synced VALUES (?,3,?,'1')", (path, mtime))
            row = {"path": path, "size": 3, "fs_id": 2, "isdir": 0}
            sources = {path: (local, 3, mtime)}
            digest = syncer.baidu.digests(local)[0]
            with (patch.object(syncer, "STATE", state), patch.object(syncer, "Cloud") as cloud,
                  patch.object(syncer.baidu, "download_digest") as read, patch("builtins.print")):
                cloud.return_value.request.return_value = {"errno": 0, "list": []}
                for files, remote, final, enabled in (
                        ({}, digest, row, True), (sources, "different", row, True),
                        (sources, digest, dict(row, fs_id=3), True), (sources, digest, row, False)):
                    cloud.return_value.list.side_effect = [{path: row}, {path: row}, {path: final}]
                    read.return_value = remote
                    with self.assertRaisesRegex(RuntimeError, "verification failed"):
                        syncer.verify_receipts("test", syncer.load_receipts(), sources=files, repair_ids=enabled)
                    self.assertEqual(syncer.load_receipts()[path][2], "1")
                cloud.return_value.list.side_effect = None
                cloud.return_value.list.return_value = {path: row}
                read.return_value = digest
                receipts = syncer.load_receipts()
                self.assertEqual(syncer.verify_receipts("test", receipts, sources=sources, repair_ids=True), 1)
                self.assertEqual(receipts[path], (3, mtime, "2"))
                self.assertEqual(syncer.load_receipts(), receipts)
                cloud.return_value.delete.assert_not_called()
                cloud.return_value.mkdir.assert_not_called()

    def test_two_writers_cannot_acquire_lock(self):
        with TemporaryDirectory() as tmp:
            with patch.object(syncer, "STATE", Path(tmp) / "git-sync.sqlite3"):
                with syncer.writer_lock() as owner:
                    self.assertTrue(owner)
                    with syncer.writer_lock() as second:
                        self.assertFalse(second)
                with syncer.writer_lock() as successor:
                    self.assertTrue(successor)


if __name__ == "__main__":
    unittest.main()
