"""Acceptance cases that cross backup, execution and external delivery state."""

import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from core.documents import document, load_document
from core.emergency import mark_stopped, private_state_dir, resume, stop_jobs
from core.locks import ResourceBusy, locked
from tests.control_runtime import ManagementFixture
from tests.management_acceptance import RestoreTarget, uri
from tools.operations import (
    activate_restore,
    backup,
    manifest,
    preflight_backup,
    quarantine_restored_work,
    reconcile_drive,
    restore,
)
from tools.operations import main as operations_main
from tools.services import main as service_main
from workflows.scheduling import Scheduler


class RecoveryEdgeTests(ManagementFixture):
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

    def test_restore_distinguishes_unused_drive_bindings_and_delivery_evidence(self):
        for name, outcome, attempted in (
            ("unused", "cancelled", False),
            ("failed", "changes_required", False),
            ("sent", "cancelled", True),
            ("eligible", "completed", False),
        ):
            _ = self.db.workflow_runs.insert_one(
                {
                    "_id": name,
                    "kind": "team",
                    "queue": {"state": "done", "outcome": outcome},
                    "drive_delivery": {
                        "state": "pending",
                        "next": 0,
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
