"""Trusted terminal entry for account enrollment, website login and deterministic reconciliation."""

import argparse
import json
import os
from pathlib import Path

from pymongo import MongoClient
from pymongo.database import Database

from core.accounts import Accounts, AccountSpec
from core.controller_config import BrowserBinding, Config
from core.documents import Document, document, is_document
from core.emergency import writer_session
from core.team_policy import Management, Role
from workflows.publishing import Publishing


class Arguments(argparse.Namespace):
    config: Path = Path()
    policy: Path = Path()
    project: str = ""
    request: str = "control"
    command: str = ""
    account: str = ""
    role: Role = "operator"
    registration: Path = Path()
    reference: str = ""
    post_id: str | None = None
    confirmed_absent: bool = False


def dedicated_display(cfg: Config, db: Database[Document], display: str) -> None:
    display = display.split(".")[0]
    if not display.startswith(":") or not display[1:].isdigit():
        raise ValueError("Login requires a dedicated local administrator display")
    number = int(display[1:])
    if any(
        key == f"desktop:{number}"
        or isinstance(item, BrowserBinding)
        and item.display == number
        for bindings in cfg.project_tools.values()
        for key, item in bindings.items()
    ):
        raise ValueError("A worker-accessible display cannot be used for account login")
    for row in db.control_projects.find({"project_tools": {"$exists": True}}, {"project_tools": 1}):
        for key, settings in document(row["project_tools"]).items():
            if key == f"desktop:{number}" or (
                key.startswith("browser:") and is_document(settings) and str(settings.get("display")) == str(number)
            ):
                raise ValueError("A worker-accessible display cannot be used for account login")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("config", "policy"):
        _ = parser.add_argument("--" + flag, type=Path, required=True)
    _ = parser.add_argument("--project", required=True)
    _ = parser.add_argument("--request", default="control")
    subs = parser.add_subparsers(dest="command", required=True)
    _ = subs.add_parser("register").add_argument("registration", type=Path)
    for command in ("status", "authorize", "website-login", "revoke", "read"):
        sub = subs.add_parser(command)
        _ = sub.add_argument("account")
        if command == "read":
            _ = sub.add_argument(
                "--role",
                choices=(
                    "pm",
                    "architect",
                    "engineer",
                    "qa",
                    "reviewer",
                    "researcher",
                    "operator",
                ),
                default="operator",
            )
    for command in ("publish", "reconcile"):
        sub = subs.add_parser(command)
        _ = sub.add_argument("reference")
        if command == "reconcile":
            choice = sub.add_mutually_exclusive_group()
            _ = choice.add_argument("--post-id")
            _ = choice.add_argument("--confirmed-absent", action="store_true")
    args = parser.parse_args(namespace=Arguments())
    cfg = Config.model_validate_json(args.config.read_bytes())
    policy = Management.model_validate_json(args.policy.read_bytes())
    with (
        writer_session(),
        MongoClient[Document](
            os.environ["AIOS_MONGO_URI"],
            w=1,
            journal=True,
            serverSelectionTimeoutMS=5000,
        ) as mongo,
    ):
        handler = Publishing(
            Accounts(
                mongo.get_default_database(),
                cfg.context(args.project, args.request),
                policy,
            )
        )
        if args.command == "register":
            row = handler.accounts.register(
                AccountSpec.model_validate_json(args.registration.read_bytes())
            )
        elif args.command == "status":
            row = handler.accounts.info(args.account)
        elif args.command == "read":
            row = handler.read(args.account, args.role)
        elif args.command == "revoke":
            row = handler.revoke(args.account)
        elif args.command in ("authorize", "website-login"):
            if args.command == "website-login":
                dedicated_display(cfg, mongo.get_default_database(), os.environ.get("DISPLAY", ""))
            row = handler.authorize(args.account, login=args.command == "website-login")
        elif args.command == "publish":
            row = handler.publish(args.reference)
        else:
            row = handler.reconcile(
                args.reference, args.post_id, confirmed_absent=args.confirmed_absent
            )
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
