"""Acceptance cases that cross backup, execution and external delivery state."""

import base64
import hashlib
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import ClassVar
from unittest.mock import patch

from core.documents import document, load_document
from core.emergency import (
    check_restore_files,
    mark_stopped,
    private_state_dir,
    resume,
    stop_jobs,
)
from core.locks import ResourceBusy, locked
from tests.control_runtime import ManagementFixture
from tests.management_acceptance import RestoreTarget, uri
from tools.backup_files import backup_plan, inventory
from tools.backup_runtime import RuntimeFiles
from tools.operations import (
    activate_restore,
    backup,
    manifest,
    preflight_backup,
    quarantine_restored_work,
    reconcile_drive,
    restore,
    staged_files,
    verify_tree,
)
from tools.operations import main as operations_main
from tools.services import main as service_main
from workflows.scheduling import Scheduler


class RecoveryEdgeTests(ManagementFixture):
    def test_backup_discovers_runtime_without_dropping_sibling_data(self):
        name = "runtime-test"
        project = Path(str(self.control().create(name)["directory"]))
        self.addCleanup(self.db.control_projects.delete_many, {"name": name})
        key = "agentWorks/" + name
        env = project / "settings/new-env"
        site = env / "lib/python3.10/site-packages"
        info = site / "demo-1.0.dist-info"
        info.mkdir(parents=True)
        (env / "bin").mkdir()
        _ = (env / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n")
        (env / "bin/python").symlink_to("/usr/bin/python3")
        (env / "bin/python3").symlink_to("python")
        (env / "lib64").symlink_to("lib")
        _ = (env / "bin/run-local").write_text("custom")
        _ = (env / "weights.pb").write_bytes(b"model")
        _ = (env / "LICENSE").write_text("keep me")
        encoded = base64.urlsafe_b64encode(hashlib.sha256(b"installed").digest()).decode().rstrip("=")
        _ = (info / "RECORD").write_text(f"demo-1.0.dist-info/RECORD,,\ndemo.py,sha256={encoded},9\n")
        _ = (site / "demo.py").write_text("installed")
        for rel in ("workspace/nested/.ruff_cache", "workspace/交付/.ruff_cache", "settings/ordinary"):
            cache = project / rel
            cache.mkdir(parents=True)
            _ = (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
        pycache = project / "workspace/src/__pycache__"
        pycache.mkdir(parents=True)
        _ = (pycache / "cached.pyc").write_bytes(b"compiled")
        _ = (project / "workspace/requirements.lock").write_text("demo==1.0")
        dest = self.root / "snap"
        preflight_backup(self.db, dest, {})
        rogue = env / "bin/python3.9"
        rogue.symlink_to("/etc/passwd")
        with self.assertRaisesRegex(ValueError, "relative link"):
            preflight_backup(self.db, dest, {})
        rogue.unlink()
        rogue = project / "workspace/alias"
        rogue.symlink_to("../settings/new-env/lib/python3.10/site-packages/demo.py")
        with self.assertRaisesRegex(ValueError, "points into an excluded"):
            preflight_backup(self.db, dest, {})
        rogue.unlink()
        mark_stopped()
        backup(uri(self), dest, {}, scheduled=True)
        record = load_document((dest / "manifest.json").read_bytes())
        verify_tree(dest / "data", record)
        restored = dest / "data" / key
        for entry in ("settings/new-env/pyvenv.cfg", "settings/new-env/LICENSE", "settings/new-env/weights.pb",
                      "settings/new-env/bin/run-local", "workspace/requirements.lock",
                      "workspace/交付/.ruff_cache/CACHEDIR.TAG", "settings/ordinary/CACHEDIR.TAG"):
            self.assertTrue((restored / entry).is_file(), entry)
        self.assertFalse((restored / site.relative_to(project)).exists())
        self.assertFalse((restored / "settings/new-env/bin/python").is_symlink())
        self.assertFalse((restored / "workspace/nested/.ruff_cache").exists())
        self.assertFalse((restored / "workspace/src/__pycache__").exists())
        self.assertIn("demo-1.0", str(record["python_distributions"]))
        self.assertIn("bin/python3", str(record["excluded_interpreter_links"]))
        _ = (site / "demo.py").write_text("hand edit")
        detected = RuntimeFiles()
        detected.discover(project, key, frozenset())
        self.assertFalse(detected.distributions)
        _ = (site / "demo.py").write_text("installed")
        _ = (site / "private.txt").write_text("unmanaged")
        other = self.root / "second-snap"
        backup(uri(self), other, {})
        self.assertEqual((other / "data" / key / site.relative_to(project) / "private.txt").read_text(), "unmanaged")
        (restored / "workspace/nested/.ruff_cache").mkdir()
        with self.assertRaises(ValueError):
            verify_tree(dest / "data", record)

    def test_backup_failures_reach_only_telegram_admin_and_retry(self):
        from core.control import Access, Identity
        from tools.services import run
        from tools.telegram_bot import Bot, BotRateLimited, Gateway

        ctl = self.control()
        bot = Bot("fixture", "http://127.0.0.1")
        access = Access(tokens={}, bot_id=517, telegram={"811": ctl.actor, "812": Identity(principal="ordinary")})
        gateway = Gateway(self.db, ctl.cfg, ctl.policy, access, bot)
        with patch.dict(os.environ, {"AIOS_BACKUP_FILES": str(self.root / "private-path")}), self.assertRaises(OSError):
            run("backup")
        with patch.object(bot, "call", side_effect=[BotRateLimited(0), {"message_id": 1}]) as call:
            gateway.send_backup_alerts()
            gateway.send_backup_alerts()
            gateway.send_backup_alerts()
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args.args[1]["chat_id"], 811)
            self.assertNotIn("private-path", str(call.call_args))
            self.assertIn("aios-backup.service", str(call.call_args))

    def test_health_preflight_reports_one_alert_per_incident(self):
        from tools.services import check_backup_sources

        root = private_state_dir()
        plan = self.root / "files.json"
        _ = plan.write_text("{}")
        settings = {"AIOS_BACKUP_FILES": str(plan), "AIOS_BACKUP_ROOT": str(self.root / "backups")}
        with patch.dict(os.environ, settings), patch("tools.services.preflight_backup",
                side_effect=[ValueError("bad link"), ValueError("bad link"), None, ValueError("bad link")]) as check:
            for _ in range(4):
                check_backup_sources(self.db)
            self.assertEqual(check.call_count, 4)
        self.assertEqual(len(list(root.glob("backup-preflight-*.pending"))), 2)
        self.assertFalse((root / "MAINTENANCE").exists())

    def test_exclusions_only_apply_to_declared_project_directories(self):
        plan = self.root / "backup-files.json"
        _ = plan.write_text('{"skills":"/skills"}')
        self.assertEqual(backup_plan(plan), ({"skills": Path("/skills")}, frozenset()))
        for invalid in ("/absolute", "agentWorks/p", "agentWorks/p/settings", "agentWorks/p/settings/../workspace",
                        "agentWorks/p/settings/*", "agentWorks/p/artifacts/cache", "agentWorks/p/workspace/交付",
                        "agentWorks/p/workspace/.git/objects", "agentWorks/p/browsers//Cache"):
            _ = plan.write_text(json.dumps({"exclude_directories": [invalid]}))
            with self.assertRaises(ValueError):
                _ = backup_plan(plan)
        cache = self.root / "settings/cache"
        cache.parent.mkdir()
        name = "agentWorks/p"
        excluded = frozenset({name + "/settings/cache"})
        for link in (False, True):
            if link:
                cache.symlink_to("../home")
            else:
                _ = cache.write_text("not a directory")
            with self.assertRaisesRegex(ValueError, "real directory"):
                _ = inventory(self.root, name, check_only=True, exclude=excluded)
            cache.unlink()
        cache.mkdir()
        (self.root / "retained").symlink_to("settings/cache/file")
        with self.assertRaisesRegex(ValueError, "points into an excluded"):
            _ = inventory(self.root, name, check_only=True, exclude=excluded)

    def test_filtered_snapshot_retains_business_files_and_verifies_without_filters(self):
        project = Path(str(self.control().create("snapshot-test")["directory"]))
        self.addCleanup(self.db.control_projects.delete_many, {"name": "snapshot-test"})
        env = project / "settings/runtime"
        env.mkdir(parents=True)
        (env / "python").symlink_to("/usr/bin/python3")
        note = project / "workspace/交付/runtime/report.md"
        note.parent.mkdir(parents=True)
        _ = note.write_text("verified")
        _ = (project / "settings/versions.lock").write_text("pinned")
        key = "agentWorks/" + project.name
        plan = self.root / "backup-files.json"
        _ = plan.write_text(json.dumps({"exclude_directories": [key + "/settings/runtime", key + "/settings/missing"]}))
        files, exclude = backup_plan(plan)
        dest = self.root / "snapshot"
        with self.assertRaisesRegex(ValueError, "relative link"):
            preflight_backup(self.db, dest, files)
        preflight_backup(self.db, dest, files, exclude=exclude)
        mark_stopped()
        backup(uri(self), dest, files, scheduled=True, exclude=exclude)
        with staged_files(dest, self.root / "restore") as (stage, _, record):
            self.assertEqual(record["excluded_directories"], [key + "/settings/runtime"])
            self.assertFalse((stage / key / "settings/runtime").exists())
            self.assertEqual((stage / key / note.relative_to(project)).read_text(), "verified")
            self.assertEqual((stage / key / "settings/versions.lock").read_text(), "pinned")
        (dest / "data" / key / "settings/runtime").mkdir()
        with self.assertRaisesRegex(ValueError, "mismatch"):
            verify_tree(dest / "data", record)

    def test_drive_permission_restore_and_legacy_401_recovery(self):
        rows = self.db.workflow_runs
        for name, state, error in (
            ("old-401", "blocked", "Google returned HTTP 401"),
            ("old-401-backup", "blocked", "Google returned HTTP 401"),
            ("drive-permission", "needs_permission", "Restore write access"),
            ("bad-evidence", "blocked", "Evidence mismatch"),
        ):
            _ = rows.insert_one({"_id": name, "kind": "team", "queue": {"state": "done", "outcome": "completed"},
                                 "drive_delivery": {"state": state, "error": error, "ids": [{"id": "original"}]}})
        with self.assertRaises(ValueError):
            reconcile_drive(self.db, "bad-evidence", "retry")
        reconcile_drive(self.db, "old-401", "retry")
        self.assertEqual(rows.count_documents({"_id": "old-401", "drive_delivery.state": "pending",
                                               "drive_delivery.ids.id": "original"}), 1)
        quarantine_restored_work(self.db)
        self.assertEqual(rows.count_documents({"_id": {"$in": ["old-401-backup", "drive-permission"]},
                                               "drive_delivery.state": "needs_reconciliation"}), 2)
        self.assertEqual(rows.count_documents({"_id": "bad-evidence", "drive_delivery.state": "blocked"}), 1)

    def test_health_skips_backup_and_holds_both_writer_barriers(self):
        root = private_state_dir()

        def verify_writer(name: str) -> None:
            self.assertEqual(name, "health")
            for path in ("writers.lock", "backup-schedule.lock"):
                with self.assertRaises(ResourceBusy), locked(root / path, wait=False):
                    self.fail("Active health maintenance must drain before a backup")

        with (
            patch.object(sys, "argv", ["services", "run", "health"]),
            patch("tools.services.run", side_effect=verify_writer) as work,
        ):
            for path in ("writers.lock", "backup-schedule.lock"):
                with locked(root / path):
                    service_main()
            flag = root / "MAINTENANCE"
            flag.touch()
            service_main()
            work.assert_not_called()
            flag.unlink()
            service_main()
            work.assert_called_once_with("health")

    def test_close_restored_unclaimed_and_legacy_closing_runs(self):
        ctl = self.control()
        for state in ("queued", "paused", "closing"):
            ctx = ctl.context("p", "old-" + state)
            _ = self.db.workflow_runs.insert_one(
                {
                    "_id": ctx.run_id,
                    "principal_id": ctx.principal_id,
                    "project_id": ctx.project_id,
                    "queue": {"state": state},
                    **({"decision": "cancel_requested"} if state == "closing" else {}),
                }
            )
            quarantine_restored_work(self.db)
            scheduler = Scheduler(self.db)
            self.assertEqual(scheduler.close_uncertain(ctx), "cancelled")
            self.assertEqual(scheduler.close_uncertain(ctx), "cancelled")
            self.assertIsNone(self.db.executions.find_one({"run_id": ctx.run_id}))
        ctx = ctl.context("p", "uncertain-stage")
        _ = self.db.workflow_runs.insert_one(
            {
                "_id": ctx.run_id,
                "principal_id": ctx.principal_id,
                "project_id": ctx.project_id,
                "queue": {"state": "needs_reconciliation"},
            }
        )
        _ = self.db.executions.insert_one({"run_id": ctx.run_id, "state": "started"})
        with self.assertRaisesRegex(ValueError, "active execution evidence"):
            _ = Scheduler(self.db).close_uncertain(ctx)
        self.assertIsNotNone(
            self.db.workflow_runs.find_one(
                {"_id": ctx.run_id, "queue.state": "needs_reconciliation"}
            )
        )

    def test_trusted_stop_marks_immediately_and_drains_database_work_after_backup(self):
        marked = Event()

        def mark() -> None:
            mark_stopped()
            marked.set()

        _ = self.db.team_requests.insert_one(
            {"_id": "stop-during-backup", "status": "received", "admitted": False}
        )
        with (
            patch.object(sys, "argv", ["operations", "stop"]),
            patch.dict(os.environ, {"AIOS_MONGO_URI": uri(self)}),
            patch("tools.operations.mark_stopped", side_effect=mark),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            with locked(private_state_dir() / "writers.lock"):
                result = pool.submit(operations_main)
                self.assertTrue(marked.wait(5))
                self.assertFalse(result.done())
                self.assertIsNotNone(
                    self.db.team_requests.find_one(
                        {"_id": "stop-during-backup", "status": "received"}
                    )
                )
            result.result(timeout=5)
        self.assertIsNotNone(
            self.db.team_requests.find_one(
                {"_id": "stop-during-backup", "status": "cancelled"}
            )
        )

    def test_older_backup_with_aliased_groups_can_activate_an_archived_copy(self):
        source = self.root / "business"
        source.mkdir()
        _ = (source / "sample").write_text("verified report")
        archive = self.root / "archive"
        with self.assertRaisesRegex(ValueError, "projects and additional_alias"):
            preflight_backup(
                self.db, archive, {"projects": source, "additional_alias": source}
            )
        mark_stopped()
        backup(uri(self), archive, {"projects": source})
        # Previous backups materialized a separate tree for each name at the same location.
        _ = shutil.copytree(
            archive / "data/projects", archive / "data/additional_alias"
        )
        record = load_document((archive / "manifest.json").read_bytes())
        record["format"] = 2
        del record["modes"]
        document(record["sources"])["additional_alias"] = str(source)
        record["sha256"] = manifest(archive / "data")
        _ = (archive / "manifest.json").write_text(json.dumps(record))
        RestoreTarget.setUpClass()
        self.addCleanup(RestoreTarget.doClassCleanups)
        target = RestoreTarget()
        files = self.root / "staged"
        restore(uri(target), archive, files)
        with self.assertRaisesRegex(ValueError, "staged copy"):
            activate_restore(target.db)
        _ = source.rename(self.root / "original")
        _ = (files / "projects").rename(source)
        activate_restore(target.db)
        self.assertEqual((source / "sample").read_text(), "verified report")

    def test_restore_checks_file_and_directory_modes_before_import_and_activation(self):
        mark_stopped()
        source = self.root / "scripts"
        source.mkdir(mode=0o700)
        source.chmod(0o750)
        script = source / "launch"
        _ = script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        (source / "entry").symlink_to("launch")
        archive = self.root / "snapshot"
        backup(uri(self), archive, {"projects": source})
        manifest_file = archive / "manifest.json"
        record = load_document(manifest_file.read_bytes())
        self.assertEqual(record["format"], 3)
        modes = document(record["modes"])
        self.assertEqual(modes["projects"], "0750")
        self.assertEqual(modes["projects/launch"], "0755")
        self.assertNotIn("projects/entry", modes)
        RestoreTarget.setUpClass()
        self.addCleanup(RestoreTarget.doClassCleanups)
        target = RestoreTarget()
        files = self.root / "staged"
        snapshot_script = archive / "data/projects/launch"
        snapshot_script.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "projects/launch: expected 0755, got 0644"):
            restore(uri(target), archive, files)
        self.assertFalse(target.db.list_collection_names())
        self.assertFalse((private_state_dir() / "RESTORING").exists())
        snapshot_script.chmod(0o755)
        restore(uri(target), archive, files)
        _ = source.rename(self.root / "original")
        _ = (files / "projects").rename(source)
        source.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "projects: expected 0750, got 0600"):
            activate_restore(target.db)
        source.chmod(0o750)
        script.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "projects/launch: expected 0755, got 0644"):
            activate_restore(target.db)
        with self.assertRaises(ValueError):
            resume(target.db)
        script.chmod(0o755)
        activate_restore(target.db)
        resume(target.db)

    def test_interrupted_restore_preserves_earlier_targets_and_retries_through_cli(self):
        class RetryTarget(RestoreTarget):
            database_name: ClassVar[str] = "aios_retry"

        mark_stopped()
        source = self.root / "original-report"
        _ = source.write_text("completed")
        archive = self.root / "snapshot"
        backup(uri(self), archive, {"additional_report": source})
        for fixture in (RestoreTarget, RetryTarget):
            fixture.setUpClass()
            self.addCleanup(fixture.doClassCleanups)
        failed = RestoreTarget()
        retry = RetryTarget()
        marker = private_state_dir() / "RESTORING"
        held_files = self.root / "failed-files"
        fresh_files = self.root / "retry-files"

        def interrupt(*_args: object) -> None:
            self.assertEqual(load_document(marker.read_bytes())["phase"], "importing")
            _ = failed.db.evidence.insert_one({"_id": "partial"})
            raise OSError("interrupted import")

        with (
            patch("tools.operations._database_tool", side_effect=interrupt),
            self.assertRaisesRegex(OSError, "interrupted import"),
        ):
            restore(uri(failed), archive, held_files)
        original = marker.read_bytes()
        with self.assertRaisesRegex(ValueError, "during importing"):
            activate_restore(failed.db)
        with self.assertRaisesRegex(ValueError, "fresh database"):
            restore(uri(failed), archive, fresh_files, retry_interrupted=True)
        with self.assertRaisesRegex(ValueError, "use --retry-interrupted"):
            restore(uri(retry), archive, fresh_files)
        with self.assertRaisesRegex(ValueError, "outside each held"):
            restore(uri(retry), archive, held_files / "nested" / "retry", retry_interrupted=True)
        self.assertFalse(held_files.exists())
        held_files.mkdir(mode=0o700)
        _ = (held_files / "evidence").write_text("retained")
        second_archive = self.root / "another-snapshot"
        _ = shutil.copytree(archive, second_archive)
        with self.assertRaisesRegex(ValueError, "same verified backup"):
            restore(uri(retry), second_archive, fresh_files, retry_interrupted=True)
        self.assertEqual(marker.read_bytes(), original)
        self.assertFalse(retry.db.list_collection_names())
        with (
            patch.object(sys, "argv", ["operations", "restore", str(archive), str(fresh_files), "--retry-interrupted"]),
            patch.dict(os.environ, {"AIOS_MONGO_URI": uri(retry)}),
        ):
            operations_main()
        self.assertEqual(load_document(marker.read_bytes())["phase"], "ready")
        held = list(private_state_dir().glob("restore-held-*.json"))
        self.assertEqual([p.read_bytes() for p in held], [original])
        _ = source.rename(self.root / "before")
        _ = (fresh_files / "additional_report").rename(source)
        activate_restore(retry.db)
        resume(retry.db)
        with self.assertRaises(ValueError):
            check_restore_files(failed.db)
        self.assertEqual((held_files / "evidence").read_text(), "retained")
        self.assertIsNotNone(failed.db.evidence.find_one({"_id": "partial"}))
        self.assertEqual((archive / "data/additional_report").read_text(), "completed")

    def test_ready_restore_can_be_restaged_after_files_become_unavailable(self):
        class FreshTarget(RestoreTarget):
            database_name: ClassVar[str] = "aios_restage"

        mark_stopped()
        source = self.root / "original"
        _ = source.write_text("verified")
        archive = self.root / "backup"
        backup(uri(self), archive, {"additional_report": source})
        for fixture in (RestoreTarget, FreshTarget):
            fixture.setUpClass()
            self.addCleanup(fixture.doClassCleanups)
        previous, fresh = RestoreTarget(), FreshTarget()
        files = self.root / "files"
        restore(uri(previous), archive, files)
        _ = files.rename(self.root / "unavailable")
        marker = private_state_dir() / "RESTORING"
        ready = marker.read_bytes()
        with self.assertRaisesRegex(ValueError, "staged copy"):
            activate_restore(previous.db)
        new_files = self.root / "new-files"
        with self.assertRaisesRegex(ValueError, "awaits activate-restore"):
            restore(uri(fresh), archive, new_files)
        with self.assertRaisesRegex(ValueError, "outside each held"):
            restore(uri(fresh), archive, files, retry_interrupted=True)
        legacy = load_document(ready)
        del legacy["destination"]
        _ = marker.write_text(json.dumps(legacy))
        with self.assertRaisesRegex(ValueError, "fresh private AIOS_STATE_DIR"):
            restore(uri(fresh), archive, new_files, retry_interrupted=True)
        self.assertFalse(fresh.db.list_collection_names())
        _ = marker.write_bytes(ready)
        with (
            patch.object(sys, "argv", ["operations", "restore", str(archive), str(new_files), "--retry-interrupted"]),
            patch.dict(os.environ, {"AIOS_MONGO_URI": uri(fresh)}),
        ):
            operations_main()
        self.assertEqual([p.read_bytes() for p in marker.parent.glob("restore-held-*.json")], [ready])
        _ = (new_files / "additional_report").replace(source)
        activate_restore(fresh.db)
        resume(fresh.db)
        with self.assertRaises(ValueError):
            check_restore_files(previous.db)
        self.assertEqual((self.root / "unavailable/additional_report").read_text(), "verified")
        self.assertEqual(source.read_text(), "verified")

    def test_legacy_empty_ticket_stays_held_during_a_separate_cli_restore(self):
        mark_stopped()
        archive = self.root / "snapshot"
        backup(uri(self), archive, {})
        RestoreTarget.setUpClass()
        self.addCleanup(RestoreTarget.doClassCleanups)
        target = RestoreTarget()
        marker = private_state_dir() / "RESTORING"
        marker.touch(mode=0o600)
        files = self.root / "retry-files"
        with self.assertRaisesRegex(ValueError, "fresh private AIOS_STATE_DIR"):
            restore(uri(target), archive, files, retry_interrupted=True)
        self.assertFalse(target.db.list_collection_names())
        with patch.dict(
            os.environ,
            {"AIOS_MONGO_URI": uri(target), "AIOS_STATE_DIR": str(self.root / "fresh-state")},
        ):
            for args in (["stop"], ["restore", str(archive), str(files)]):
                with patch.object(sys, "argv", ["operations", *args]):
                    operations_main()
            # The previous release's complete activation tickets lacked the phase field.
            ready = private_state_dir() / "RESTORING"
            previous_ticket = load_document(ready.read_bytes())
            del previous_ticket["phase"]
            _ = ready.write_text(json.dumps(previous_ticket))
            activate_restore(target.db)
            resume(target.db)
        self.assertEqual(marker.read_bytes(), b"")
        self.assertTrue((marker.parent / "STOPPED").exists())

    def test_restore_distinguishes_unused_drive_bindings_and_delivery_evidence(self):
        for name, outcome, attempted in (
            ("unused", "cancelled", False),
            ("failed", "changes_required", False),
            ("sent", "cancelled", True),
            ("eligible", "completed", False),
            ("rejected-edition", "changes_required", False),
        ):
            _ = self.db.workflow_runs.insert_one(
                {
                    "_id": name,
                    "kind": "team",
                    "queue": {"state": "done", "outcome": outcome},
                    **({"mode": "editorial"} if name == "rejected-edition" else {}),
                    "drive_delivery": {
                        "state": "pending",
                        "next": 0,
                        **({"archive_rejected": True} if name == "rejected-edition" else {}),
                        **({"ids": [{"id": "a"}]} if attempted else {}),
                    },
                }
            )
        for status in ("INSTALL_QUEUED", "INSTALL_APPLYING", "PREPARED"):
            _ = self.db.bot_commands.insert_one(
                {
                    "_id": status,
                    "status": status,
                    **({"send_after": 1} if status == "PREPARED" else {}),
                }
            )
        quarantine_restored_work(self.db)
        self.assertEqual(
            self.db.bot_commands.count_documents(
                {"status": "RESTORED", "send_after": {"$exists": False}}
            ),
            3,
        )
        self.assertEqual(
            self.db.workflow_runs.count_documents(
                {"drive_delivery.state": "not_delivered"}
            ),
            2,
        )
        with self.assertRaisesRegex(ValueError, "completed team"):
            reconcile_drive(self.db, "sent", "retry")
        reconcile_drive(self.db, "rejected-edition", "retry")
        self.assertIsNotNone(self.db.workflow_runs.find_one({"_id": "rejected-edition", "drive_delivery.state": "pending"}))
        reconcile_drive(self.db, "sent", "skip")
        reconcile_drive(self.db, "eligible", "retry")
        self.assertIsNotNone(
            self.db.workflow_runs.find_one(
                {"_id": "eligible", "drive_delivery.state": "pending"}
            )
        )

    def test_stop_filters_admitted_history_and_keeps_legacy_admission_evidence(self):
        _ = self.db.team_requests.insert_many(
            [
                {"_id": "history", "status": "received", "admitted": True},
                {"_id": "in-between", "status": "received", "admitted": False},
                {"_id": "legacy-intake", "status": "received"},
                {"_id": "active-intake", "status": "received", "admitted": False},
            ]
        )
        for name in ("history", "in-between"):
            _ = self.db.workflow_runs.insert_one(
                {"_id": name, "queue": {"state": "done"}}
            )
        stop_jobs(self.db)
        resume(self.db)
        self.assertEqual(
            self.db.team_requests.count_documents(
                {
                    "status": "cancelled",
                    "_id": {"$in": ["legacy-intake", "active-intake"]},
                }
            ),
            2,
        )
        self.assertEqual(
            self.db.team_requests.count_documents(
                {"status": "received", "_id": {"$in": ["history", "in-between"]}}
            ),
            2,
        )
