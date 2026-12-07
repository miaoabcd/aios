"""Receive one trusted Telegram Bot API update from stdin for the local fix pipeline."""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Annotated, ClassVar, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from core.documents import Document, string_field
from core.identifiers import Objective
from core.project_budget import ProjectBudget
from workflows.plans import (
    LocalPlanSubmission,
    ProjectBinding,
    RequestContext,
)

_OBJECTIVE = TypeAdapter(Objective, config=ConfigDict(hide_input_in_errors=True))


TelegramId = Annotated[int, Field(gt=0, lt=2**52)]


class TelegramRoutes(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    bot_id: TelegramId
    users: dict[Annotated[str, Field(pattern=r"^[1-9][0-9]*$")], ProjectBinding]

    def bind_message(self, chat_id: int, message_id: int) -> RequestContext:
        project = self.users.get(str(chat_id))
        if project is None:
            raise ValueError("Sender is outside the configured private chat")
        context = RequestContext.model_validate({**project.model_dump(), "principal_id": f"telegram-{chat_id}",
                                                 "request_id": f"tg-{self.bot_id}-{chat_id}-{message_id}"})
        context.validate_paths()
        return context


class _Sender(BaseModel):
    id: TelegramId
    is_bot: bool


class _PrivateChat(BaseModel):
    id: TelegramId
    type: Literal["private"]


class _Message(BaseModel):
    message_id: TelegramId
    text: str
    chat: _PrivateChat
    sender: _Sender = Field(alias="from")
    sender_chat: object = None
    business_connection_id: object = None


class _Update(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", hide_input_in_errors=True)
    update_id: TelegramId
    message: _Message


def receive_update(db: Database[Document], routes: TelegramRoutes, update: object) -> dict[str, str]:
    """Bind a private /fix or apply an authorized /stop to its original run."""
    message = _Update.model_validate(update, strict=True).message
    user_id = message.sender.id
    chat_id = message.chat.id
    message_id = message.message_id
    if (message.sender.is_bot or chat_id != user_id
            or {"sender_chat", "business_connection_id"} & message.model_fields_set):
        raise ValueError("Sender is outside the configured private chat")
    context = routes.bind_message(chat_id, message_id)
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2 or parts[0] not in ("/fix", "/stop"):
        raise ValueError("Expected /fix <task> or /stop <run_id>")
    if parts[0] == "/stop":
        run_id = parts[1].strip()
        run = db["workflow_runs"].find_one({"_id": run_id, "principal_id": context.principal_id,
                                            "project_id": context.project_id, "submission.status": "accepted"},
                                           {"request_id": 1})
        if run is None:
            raise ValueError("Unknown task for this private chat")
        target, target_chat, _ = bound_telegram_message(db, routes, string_field(run, "request_id"))
        if target_chat != chat_id or target.run_id != run_id:
            raise ValueError("Unknown task for this private chat")
        _record_message(db, context, {"source": "telegram_stop", "target_run_id": run_id})
        return LocalPlanSubmission(db, target, {}).cancel(run_id)
    from core.emergency import check_running

    check_running()
    objective = _OBJECTIVE.validate_python(parts[1].strip())
    ProjectBudget(db, context.project_id, context.project, context.artifact_root).reserve(context.run_id + "/admission")
    _record_message(db, context, {"source": "telegram", "objective": objective})
    return {"status": "received", "request_id": context.request_id, "project_id": context.project_id,
            "run_id": context.run_id, "objective": objective}


def _record_message(db: Database[Document], context: RequestContext, fields: Document) -> None:
    key = {"_id": context.request_id}
    record: Document = {**key, "context": context.model_dump(mode="json"), **fields}
    requests = db["user_requests"]
    try:
        _ = requests.insert_one(record)
    except DuplicateKeyError:
        if requests.find_one(key, dict.fromkeys(record, 1)) != record:
            raise ValueError("This message already has a different binding or objective") from None


def load_telegram_context(db: Database[Document], request_id: str) -> RequestContext:
    """Open the recorded binding for a controller-launched MCP session."""
    record = db["user_requests"].find_one({"_id": request_id, "source": "telegram"}, {"context": 1})
    if record is None:
        raise ValueError("Unknown Telegram request")
    context = RequestContext.model_validate_json(json.dumps(record["context"]))
    if context.request_id != request_id:
        raise ValueError("Inconsistent Telegram request binding")
    return context


def bound_telegram_message(db: Database[Document], routes: TelegramRoutes, request_id: str) -> tuple[RequestContext, int, int]:
    context = load_telegram_context(db, request_id)
    _, _, chat, message = context.request_id.split("-")
    chat_id, message_id = int(chat), int(message)
    if (not 0 < chat_id < 2**52 or not 0 < message_id < 2**52
            or routes.bind_message(chat_id, message_id) != context):
        raise ValueError("Telegram request no longer matches the configured route")
    return context, chat_id, message_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--routes", required=True, type=Path, help="Administrator-owned bot and user/project bindings")
    args = parser.parse_args()
    uri = os.environ.get("AIOS_MONGO_URI")
    if not uri:
        parser.error("AIOS_MONGO_URI must specify a database")
    try:
        routes = TelegramRoutes.model_validate_json(cast(Path, args.routes).read_bytes())
        with MongoClient[Document](uri, serverSelectionTimeoutMS=5000, w=1, journal=True) as client:
            receipt = receive_update(client.get_default_database(), routes, cast(object, json.load(sys.stdin)))
    except PyMongoError:
        parser.error("Cannot confirm receipt in MongoDB. Retry the same update.")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    from core.emergency import writer_session

    with writer_session():
        main()
