"""Planning quota recovery on a standalone with real atomic ledger writes."""

from unittest.mock import patch

from pymongo.database import Database

from core.documents import Document, document, string_field
from core.model_manager import (
    ModelManager,
    WaitingMaster,
    reconcile_reservations,
    recover_model_budgets,
)
from core.project_budget import (
    ProjectBudget,
    ProjectLimitReached,
    ProjectLimits,
    refund_model_charge,
)
from core.team_policy import Management, Proposal
from tests.control_runtime import ManagementFixture

RESPONSE = {
    "choices": [{"message": {"content": '{"kind":"question","mode":"single"}'}}]
}


class ModelQuotaRecoveryTests(ManagementFixture):
    def manager(self, budget: ProjectBudget | None = None) -> ModelManager:
        policy = Management.model_validate(
            {
                "version": "fixture",
                "agents": {},
                "primary": "primary",
                "profiles": {
                    "primary": {
                        "provider": "loopback",
                        "model": "fixture",
                        "auth": "local",
                        "endpoint": "http://127.0.0.1:31000",
                        "quota_group": self.root.name,
                        "classes": ["public"],
                        "token_budget": 1000,
                    },
                },
            }
        )
        return ModelManager(self.db, policy, budget, principal="admin")

    def test_missing_tokens_can_be_settled_after_interrupted_manual_adjustment(self):
        manager = self.manager()
        group = manager.daily_group_key(self.root.name)
        with patch.object(
            manager, "_call", return_value=(RESPONSE, None, "fixture")
        ) as provider:
            _ = manager.decide("unknown-" + self.root.name, "public", {}, Proposal)
            with self.assertRaises(WaitingMaster):
                _ = manager.decide("held", "public", {}, Proposal)
            self.assertEqual(provider.call_count, 1)
        unknown = [r for r in recover_model_budgets(self.db) if r["group"] == group]
        self.assertEqual(len(unknown), 1)
        self.assertEqual(unknown[0]["state"], "unknown_usage")
        call = string_field(unknown[0], "call")
        with (
            patch(
                "core.model_manager._finish_meter_adjustment",
                side_effect=RuntimeError("interrupted"),
            ),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            _ = reconcile_reservations(self.db, group, call=call, tokens=19)

        # Even with no outstanding reservations and unknown=0, maintenance finishes the receipt.
        _ = recover_model_budgets(self.db, list_unknown=False)
        self.assertEqual(
            reconcile_reservations(self.db, group, call=call, tokens=19), []
        )
        with self.assertRaises(ValueError):
            _ = reconcile_reservations(self.db, group, call=call, tokens=18)
        self.assertIsNotNone(
            self.db.model_usage.find_one(
                {"_id": call, "status": "ok", "tokens": 19, "usage_source": "operator"}
            )
        )
        self.assertIsNotNone(
            self.db.model_budgets.find_one(
                {"_id": group, "pending": 0, "unknown": 0, "tokens": 19, "calls": 1}
            )
        )
        with patch.object(manager, "_call", return_value=(RESPONSE, 7, "fixture")):
            _ = manager.decide("released", "public", {}, Proposal)
        self.assertIsNotNone(
            self.db.model_budgets.find_one({"_id": group, "tokens": 26, "calls": 2})
        )

    def test_legacy_unknown_settlement_excludes_identified_calls(self):
        manager = self.manager()
        group = manager.daily_group_key(self.root.name)
        with patch.object(manager, "_call", return_value=(RESPONSE, None, "fixture")):
            _ = manager.decide("missing-meter", "public", {}, Proposal)
        _ = self.db.model_budgets.update_one(
            {"_id": group}, {"$inc": {"unknown": 2, "calls": 2}}
        )
        rows = reconcile_reservations(self.db, group)
        self.assertIn({"group": group, "legacy_unknown": 2}, rows)
        with self.assertRaisesRegex(ValueError, "count changed"):
            _ = reconcile_reservations(self.db, group, legacy_unknown=3, tokens=11)
        for _ in range(2):
            _ = reconcile_reservations(self.db, group, legacy_unknown=2, tokens=11)
        self.assertIsNotNone(
            self.db.model_budgets.find_one({"_id": group, "unknown": 1, "tokens": 11})
        )
        with self.assertRaises(WaitingMaster):
            _ = manager.decide("unresolved", "public", {}, Proposal)
        call = string_field(next(row for row in rows if "call" in row), "call")
        self.assertEqual(
            reconcile_reservations(self.db, group, call=call, tokens=0), []
        )

    def test_unsent_project_credit_survives_later_charges_midnight_and_retry(self):
        budget = ProjectBudget(self.db, "p", self.root, self.root / "out")
        _ = budget.configure(ProjectLimits(daily_calls=1, daily_events=2))
        manager = self.manager(budget)
        group = manager.daily_group_key(self.root.name)
        reserve = budget.reserve

        def interrupt(operation: str, *, call: bool = False) -> None:
            reserve(operation, call=call)
            raise RuntimeError("stopped before send")

        with patch("core.project_budget.utc_day", return_value="2026-12-01"):
            with (
                patch.object(budget, "reserve", side_effect=interrupt),
                patch.object(
                    manager,
                    "_call",
                    side_effect=AssertionError("unexpected provider call"),
                ),
                self.assertRaisesRegex(RuntimeError, "stopped before send"),
            ):
                _ = manager.decide("pre-send", "public", {}, Proposal)
            budget.reserve("later-event")
            with self.assertRaises(ProjectLimitReached):
                budget.reserve("would-block", call=True)

        with patch("core.project_budget.utc_day", return_value="2026-12-02"):
            budget.reserve("today", call=True)

            def credit_then_interrupt(db: Database[Document], charge: str) -> None:
                refund_model_charge(db, charge)
                raise RuntimeError("interrupted after credit")

            with (
                patch(
                    "core.model_manager.refund_model_charge",
                    side_effect=credit_then_interrupt,
                ),
                self.assertRaisesRegex(RuntimeError, "after credit"),
            ):
                _ = recover_model_budgets(self.db)
            _ = recover_model_budgets(self.db)
            _ = recover_model_budgets(self.db)
            self.assertEqual(
                (budget.status()["calls"], budget.status()["events"]), (1, 1)
            )
        with patch("core.project_budget.utc_day", return_value="2026-12-01"):
            self.assertEqual(
                (budget.status()["calls"], budget.status()["events"]), (0, 1)
            )
            with patch.object(manager, "_call", return_value=(RESPONSE, 1, "fixture")):
                _ = manager.decide("recovered", "public", {}, Proposal)
            self.assertEqual(
                (budget.status()["calls"], budget.status()["events"]), (1, 2)
            )
        self.assertIsNotNone(
            self.db.model_budgets.find_one(
                {"_id": group, "calls": 1, "pending": 0, "tokens": 1}
            )
        )

    def test_legacy_unsent_hold_and_prior_not_sent_receipt_recover_project(self):
        budget = ProjectBudget(self.db, "legacy", self.root, self.root)
        _ = budget.configure(ProjectLimits(daily_calls=3))
        group = ModelManager.daily_group_key(self.root.name)
        old_call = self.root.name + "-known"
        held_call = self.root.name + "-reserved"
        for call in (old_call, held_call):
            budget.reserve(f"master/{call}", call=True)
        _ = self.db.model_usage.insert_one({"_id": old_call, "status": "NOT_SENT"})
        holds: Document = {held_call: {"state": "reserved", "run_id": "legacy"}}
        _ = self.db.model_budgets.insert_one(
            {"_id": group, "pending": 1, "calls": 1, "holds": holds}
        )
        for _ in range(2):
            _ = recover_model_budgets(self.db)
        settled = document(self.db.model_usage.find_one({"_id": old_call}))
        self.assertIs(settled["project_refund_checked"], True)
        self.assertEqual(budget.status()["events"], 0)
        self.assertEqual(budget.status()["calls"], 0)
        self.assertEqual(
            reconcile_reservations(self.db, group, call=held_call, tokens=0), []
        )
