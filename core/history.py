"""Bounded, restartable upgrades of controller query indexes and historical attribution."""

from datetime import datetime, timezone

from pymongo import UpdateOne
from pymongo.database import Database

from core.documents import Document, document, string_field
from core.model_manager import PROBE
from core.project_budget import charge_id

BATCH = 256
_SCOPE = [("principal_id", 1), ("project_id", 1)]


class UsageHistoryPending(RuntimeError):
    """Legacy probe attribution is incomplete."""


def ensure_indexes(db: Database[Document]) -> None:
    if db.controller_upgrades.find_one({"_id": "history-indexes-v3"}):
        return
    _ensure_history_v2(db)
    _ = db.project_memory.create_index([*_SCOPE, ("version", -1)])
    _ = db.project_memory.create_index([*_SCOPE, ("source", 1)])
    _ = db.agent_messages.create_index(
        [*_SCOPE, ("run_id", 1), ("recipient", 1), ("consumed", 1), ("_id", 1)]
    )
    for name in ("approvals", "platform_actions"):
        _ = db[name].create_index(
            [*_SCOPE, ("status", 1), ("expires_at", 1), ("reference", 1)]
        )
    site = [("queue.state", 1), ("queue.site.status", 1), ("queue.site.reference", 1)]
    for keys in (site, [*_SCOPE, *site]):
        _ = db.workflow_runs.create_index(
            keys, partialFilterExpression={"queue.state": "waiting_site"}
        )
    _ = db.controller_upgrades.update_one(
        {"_id": "history-indexes-v3"}, {"$set": {"installed": True}}, upsert=True
    )


def _ensure_history_v2(db: Database[Document]) -> None:
    if db.controller_upgrades.find_one({"_id": "history-indexes-v2"}):
        return
    _ = db.workflow_runs.create_index(
        [*_SCOPE, ("queue.state", 1), ("queue.created", -1)]
    )
    _ = db.team_requests.create_index(
        [
            *_SCOPE,
            ("admitted", 1),
            ("status", 1),
            ("received_at", -1),
            ("storage_order", -1),
        ]
    )
    _ = db.team_requests.create_index("admitted")
    _ = db.project_charges.create_index("project")
    _ = db.model_budgets.create_index("pending")
    _ = db.model_budgets.create_index("unknown")
    _ = db.model_budgets.create_index("meter_adjustment", sparse=True)
    _ = db.model_usage.create_index("metering", sparse=True)
    _ = db.model_usage.create_index("project_refund_checked", partialFilterExpression={"status": "NOT_SENT"})
    _ = db.model_usage.create_index(
        [("selection_reason", 1), ("budget", 1), ("legacy_budget_after", 1)]
    )
    _ = db.model_usage.create_index([*_SCOPE, ("started", -1), ("_id", -1)])
    _ = db.model_usage.create_index([("budget", 1), ("started", -1), ("_id", -1)])
    _ = db.model_usage.create_index(
        [("budget", 1), ("selection_reason", 1), ("started", -1)]
    )
    _ = db.model_usage.create_index(
        [
            ("principal_id", 1),
            ("scope_checked", 1),
            ("selection_reason", 1),
            ("run_id", 1),
        ]
    )
    for name in ("executions", "account_audit_logs", "approvals", "platform_actions"):
        _ = db[name].create_index("created_at")
        _ = db[name].create_index(
            [*_SCOPE, ("created_at", -1), ("storage_order", -1), ("_id", -1)]
        )
        _ = db[name].create_index(
            [
                *_SCOPE,
                ("run_id", 1),
                ("created_at", -1),
                ("storage_order", -1),
                ("_id", -1),
            ]
        )
    _ = db.controller_upgrades.update_one(
        {"_id": "history-indexes-v2"}, {"$set": {"installed": True}}, upsert=True
    )


def claim_probes(db: Database[Document], limit: int = BATCH) -> int:
    """Check one page of probes against at most 32 distinct budget keys per pass."""
    missing = {"selection_reason": PROBE, "budget": {"$exists": False}}
    first = db.model_usage.find_one(
        missing, {"legacy_budget_after": 1}, sort=[("legacy_budget_after", 1)]
    )
    if first is None:
        return 0
    after = first.get("legacy_budget_after")
    page = {**missing, "legacy_budget_after": after}
    calls = [row["_id"] for row in db.model_usage.find(page, {"_id": 1}).limit(limit)]
    remaining = set(calls)
    for _ in range(32):
        key_match: Document = {"project": {"$gt": after}} if after is not None else {}
        budget = db.project_charges.find_one(
            key_match, {"project": 1}, sort=[("project", 1)]
        )
        if budget is None:
            _ = db.model_usage.update_many(
                {**page, "_id": {"$in": list(remaining)}},
                {"$set": {"budget": None}, "$unset": {"legacy_budget_after": ""}},
            )
            break
        after = string_field(budget, "project")
        charges = {charge_id(after, f"master/{call}"): call for call in remaining}
        found = [
            charges[string_field(row, "_id")]
            for row in db.project_charges.find(
                {"_id": {"$in": list(charges)}}, {"_id": 1}
            )
        ]
        if found:
            _ = db.model_usage.update_many(
                {**page, "_id": {"$in": found}},
                {"$set": {"budget": after}, "$unset": {"legacy_budget_after": ""}},
            )
            remaining.difference_update(found)
        if not remaining:
            break
    else:
        _ = db.model_usage.update_many(
            {**page, "_id": {"$in": list(remaining)}},
            {"$set": {"legacy_budget_after": after}},
        )
    return len(calls)


def maintain(db: Database[Document], *, batches: int | None = None) -> int:
    ensure_indexes(db)
    changed = 0
    while batches is None or batches > 0:
        count = claim_probes(db)
        legacy = {"admitted": {"$exists": False}}
        requests = list(
            db.team_requests.find(legacy, {"_id": 1}, show_record_id=True).limit(BATCH)
        )
        if requests:
            ids = [row["_id"] for row in requests]
            admitted = {
                row["_id"]
                for row in db.workflow_runs.find({"_id": {"$in": ids}}, {"_id": 1})
            }
            _ = db.team_requests.bulk_write(
                [
                    UpdateOne(
                        {**legacy, "_id": row["_id"]},
                        {
                            "$set": {
                                "admitted": row["_id"] in admitted,
                                "received_at": 0,
                                "storage_order": row.get("$recordId", 0),
                            }
                        },
                    )
                    for row in requests
                ],
                ordered=False,
            )
            count += len(requests)
        # Repair a process exit after the run insert and before its intake flag update.
        promoted = [
            row["_id"]
            for row in db.team_requests.aggregate(
                [
                    {"$match": {"admitted": False}},
                    {
                        "$lookup": {
                            "from": "workflow_runs",
                            "localField": "_id",
                            "foreignField": "_id",
                            "pipeline": [{"$project": {"_id": 1}}],
                            "as": "run",
                        }
                    },
                    {"$match": {"run.0": {"$exists": True}}},
                    {"$limit": BATCH},
                    {"$project": {"_id": 1}},
                ]
            )
        ]
        if promoted:
            count += db.team_requests.update_many(
                {"_id": {"$in": promoted}, "admitted": False},
                {"$set": {"admitted": True}},
            ).modified_count
        calls = {
            "selection_reason": {"$ne": PROBE},
            "principal_id": {"$exists": False},
            "scope_checked": {"$ne": True},
        }
        records = list(db.model_usage.find(calls, {"run_id": 1}).limit(BATCH))
        if records:
            ids = [row.get("run_id") for row in records]
            fields = {"principal_id": 1, "project_id": 1}
            scopes = {
                row["_id"]: {k: row[k] for k in fields if k in row}
                for name in ("workflow_runs", "team_requests")
                for row in db[name].find({"_id": {"$in": ids}}, fields)
            }
            _ = db.model_usage.bulk_write(
                [
                    UpdateOne(
                        {**calls, "_id": row["_id"]},
                        {
                            "$set": {
                                **scopes.get(row.get("run_id"), {}),
                                "scope_checked": True,
                            }
                        },
                    )
                    for row in records
                ],
                ordered=False,
            )
            count += len(records)
        for name in ("executions", "approvals", "platform_actions"):
            missing_time = {"created_at": {"$exists": False}}
            events = list(
                db[name]
                .find(
                    missing_time,
                    {
                        "run_id": 1,
                        "expires_at": 1,
                        "ttl_seconds": 1,
                        "project_id": 1,
                        "principal_id": 1,
                    },
                    show_record_id=True,
                )
                .limit(BATCH)
            )
            if not events:
                continue
            runs = {
                row["_id"]: row
                for row in db.workflow_runs.find(
                    {"_id": {"$in": [item.get("run_id") for item in events]}},
                    {"queue.created": 1, "principal_id": 1, "project_id": 1},
                )
            }
            operations: list[UpdateOne] = []
            for row in events:
                expires, ttl = row.get("expires_at"), row.get("ttl_seconds")
                run: Document = runs.get(row.get("run_id"), {})
                when = (
                    expires.replace(tzinfo=timezone.utc).timestamp() - ttl
                    if isinstance(expires, datetime) and isinstance(ttl, int)
                    else document(run.get("queue", {})).get("created", 0)
                )
                values: Document = {
                    "created_at": when,
                    "storage_order": row.get("$recordId", 0),
                }
                if name == "executions":
                    values.update(
                        {
                            k: run[k]
                            for k in ("principal_id", "project_id")
                            if k in run and k not in row
                        }
                    )
                operations.append(
                    UpdateOne({"_id": row["_id"], **missing_time}, {"$set": values})
                )
            count += db[name].bulk_write(operations, ordered=False).modified_count
        changed += count
        if not count:
            break
        if batches is not None:
            batches -= 1
    return changed
