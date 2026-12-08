"""Maintain query indexes and reconcile interrupted planning-model reservations."""

import argparse
import json
import os
from typing import cast

from pymongo import MongoClient

from core.documents import Document
from core.emergency import writer_session
from core.history import maintain
from core.model_manager import reconcile_reservations, recover_model_budgets


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    migrate = commands.add_parser(
        "migrate", help="Resume bounded history migration until complete"
    )
    _ = migrate.add_argument("--batches", type=int)
    _ = commands.add_parser(
        "quota",
        help="Recover known outcomes and list interrupted calls and unreported token usage",
    )
    settle = commands.add_parser(
        "settle",
        help="Record verified token usage for a call or a legacy aggregate",
    )
    _ = settle.add_argument("--group", required=True)
    which = settle.add_mutually_exclusive_group(required=True)
    _ = which.add_argument("--call")
    _ = which.add_argument("--legacy-pending", type=int)
    _ = which.add_argument("--legacy-unknown", type=int)
    _ = settle.add_argument("--tokens", type=int, required=True)
    args = cli.parse_args()
    with (
        writer_session(),
        MongoClient[Document](os.environ["AIOS_MONGO_URI"], w=1, journal=True) as mongo,
    ):
        db = mongo.get_default_database()
        action = cast(str, args.action)
        if action == "migrate":
            batches = cast(int | None, args.batches)
            if batches is not None and batches < 1:
                cli.error("--batches must be positive")
            print(json.dumps({"updated": maintain(db, batches=batches)}))
        elif action == "quota":
            print(json.dumps(recover_model_budgets(db)))
        else:
            print(
                json.dumps(
                    reconcile_reservations(
                        db,
                        cast(str, args.group),
                        call=cast(str | None, args.call),
                        tokens=cast(int, args.tokens),
                        legacy_pending=cast(int | None, args.legacy_pending),
                        legacy_unknown=cast(int | None, args.legacy_unknown),
                    )
                )
            )


if __name__ == "__main__":
    main()
