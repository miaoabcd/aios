"""Render one controller-verified Telegram reply to a simulated sender on stdout."""

import argparse
import json
import os
from pathlib import Path
from typing import cast

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from core.documents import Document, string_field
from tools.telegram_ingress import TelegramRoutes, load_telegram_context
from workflows.plans import LocalPlanSubmission, ResultVerificationError, TaskNotFound

_STATUS_TEXT = {
    "received": "已收到任务请求。",
    "accepted": "计划已受理。",
    "prepare_started": "控制层已领取实现与验证任务。",
    "baseline_failed_to_reproduce": "原始测试未能确认复现问题。",
    "implementation_failed": "实现阶段失败。",
    "tests_failed": "修复后的测试未通过。",
    "verification_failed": "补丁或测试材料校验失败。",
    "ready_for_review": "复测已通过，材料已准备好供审核。",
    "review_started": "控制层已领取审核任务。",
    "review_failed": "审核调用失败。",
    "needs_reconciliation": "执行记录需要核对。",
    "evidence_unavailable": "成果材料未能通过校验，已暂缓交付。",
}


def build_reply(db: Database[Document], routes: TelegramRoutes, request_id: str) -> Document:
    """Address the original private message and read the bound run with read-only access."""
    context = load_telegram_context(db, request_id)
    # Ingress records encode the original bot, private chat and message in their immutable ID.
    _, _, chat, message = context.request_id.split("-")
    chat_id, message_id = int(chat), int(message)
    if (not 0 < chat_id < 2**52 or not 0 < message_id < 2**52
            or routes.bind_message(chat_id, message_id) != context):
        raise ValueError("Telegram request no longer matches the configured route")
    address: Document = {"chat_id": chat_id, "reply_parameters": {"message_id": message_id}}
    submission = LocalPlanSubmission(db, context, {})
    try:
        result = submission.get_task_result()
    except TaskNotFound:
        status = "received"
    except ResultVerificationError:
        status = "evidence_unavailable"
    else:
        status = string_field(result, "status")
        if status == "review_received":
            # One attachment keeps the full patch and opinion together, including multiline Unicode.
            report = {key: result[key] for key in
                      ("request_id", "run_id", "status", "patch", "patch_sha256", "tests", "review")}
            return {**address, "method": "sendDocument", "caption": f"已收到审核意见，成果材料已核验。\n任务 {context.run_id}",
                    "document": {"filename": "result.json", "content": json.dumps(report, ensure_ascii=False, indent=2)}}
    return {**address, "method": "sendMessage", "text": f"{_STATUS_TEXT[status]}\n任务 {context.run_id}"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--routes", required=True, type=Path, help="Administrator-owned bot and project bindings")
    _ = parser.add_argument("--request", required=True, help="Request ID from the trusted ingress receipt")
    args = parser.parse_args()
    uri = os.environ.get("AIOS_MONGO_URI")
    if not uri:
        parser.error("AIOS_MONGO_URI must specify a database")
    try:
        routes = TelegramRoutes.model_validate_json(cast(Path, args.routes).read_bytes())
        with MongoClient[Document](uri, serverSelectionTimeoutMS=5000) as client:
            reply = build_reply(client.get_default_database(), routes, cast(str, args.request))
    except (ValueError, KeyError, OSError, PyMongoError):
        parser.exit(1, "Cannot prepare a reply for this Telegram request.\n")
    print(json.dumps(reply, ensure_ascii=False))


if __name__ == "__main__":
    main()
