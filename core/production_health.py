"""Observe the production queues without starting tasks or reading their payloads."""

import time
from collections import Counter

from pymongo.database import Database

from core.documents import Document, document
from core.google_drive import REJECTED_ARCHIVE


def heartbeat(db: Database[Document], name: str) -> None:
    _ = db.service_health.update_one(
        {"_id": name}, {"$set": {"at": time.time()}}, upsert=True
    )


def record_probes(db: Database[Document], checks: list[object]) -> dict[str, int]:
    counts = Counter(str(document(item).get("health", "unknown")) for item in checks)
    _ = db.service_health.update_one(
        {"_id": "probes"},
        {"$set": {"at": time.time(), "counts": dict(counts)}},
        upsert=True,
    )
    return dict(counts)


def production_health(db: Database[Document], *, telegram: bool) -> Document:
    now = time.time()
    expected = {"worker", "orchestrator"}
    if telegram:
        expected.add("telegram")
    active = {
        str(row["_id"])
        for row in db.service_health.find({"at": {"$gte": now - 180}}, {"_id": 1})
    }
    stale = sorted(expected - active)
    runs = db.workflow_runs
    completed: Document = {
        "kind": "team",
        "queue.state": "done",
        "$or": [{"queue.outcome": "completed"}, REJECTED_ARCHIVE],
    }
    issues = {
        "overdue_schedules": db.project_schedules.count_documents(
            {"enabled": True, "next_at": {"$lt": now - 300}}
        ),
        "expired_leases": runs.count_documents(
            {"queue.state": "running", "queue.until": {"$lt": now - 60}}
        ),
        "drive_blocked": runs.count_documents(
            {
                **completed,
                "drive_delivery.state": {
                    "$in": ["blocked", "needs_authorization", "needs_permission"]
                },
            }
        ),
        "drive_delayed": runs.count_documents(
            {
                **completed,
                "drive_delivery.state": {"$in": ["pending", "retry"]},
                "$and": [
                    {
                        "$or": [
                            {"drive_delivery.next": {"$lt": now - 900}},
                            {"drive_delivery.attempts": {"$gte": 6}},
                        ]
                    }
                ],
            }
        ),
        "video_quarantine": db.studio_jobs.count_documents(
            {"state": "releasing", "gpu_quarantine": True}
        ),
        "model_cooldown": db.model_health.count_documents(
            {"until": {"$gt": now}, "state": {"$ne": "ok"}}
        ),
    }
    if telegram:
        issues["telegram_delayed"] = db.bot_jobs.count_documents(
            {"done": {"$ne": True}, "next_check": {"$lt": now - 300}}
        )
    probes = db.service_health.find_one({"_id": "probes", "at": {"$gt": now - 1800}})
    if probes:
        counts = document(probes["counts"])
        issues["probe_failures"] = sum(
            int(str(n))
            for key, n in counts.items()
            if key not in ("ready", "waiting_policy")
        )
    return {
        "status": "degraded" if stale or any(issues.values()) else "ready",
        "stale": stale,
        "issues": issues,
        "probes": probes.get("counts") if probes else None,
    }
