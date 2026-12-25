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
from tools.telegram_ingress import TelegramRoutes, bound_telegram_message
from tools.telegram_text import intervention
from workflows.plans import LocalPlanSubmission, ResultVerificationError, TaskNotFound
from workflows.verification import VerifierError

_STATUS_TEXT = {
    "received": "已收到任务请求。",
    "accepted": "计划已受理。",
    "waiting_policy": "项目数据策略暂停了模型调用。请核对项目策略后恢复任务。",
    "waiting_budget": "已达项目限额。额度恢复后可用 /resume 和任务 ID 继续。",
    "cancel_requested": "已请求取消，正在等待执行停止确认。",
    "cancelled": "任务已取消。",
    "prepare_started": "控制层已领取实现与验证任务。",
    "baseline_failed_to_reproduce": "原始测试未能确认复现问题。",
    "implementation_failed": "实现阶段失败。",
    "tests_failed": "修复后的测试未通过。",
    "verification_failed": "补丁或测试材料校验失败。",
    "verifier_error": "验证器运行异常，已停止本次任务。",
    "ready_for_review": "复测已通过，材料已准备好供审核。",
    "review_started": "控制层已领取审核任务。",
    "review_failed": "审核调用失败。",
    "needs_reconciliation": "执行记录需要核对。",
    "evidence_unavailable": "成果材料未能通过校验，已暂缓交付。",
}

_ROLE_NAMES = {"engineer": "实现", "reviewer": "审核"}
_WORKER_REASONS = {
    "not_registered": "未注册",
    "invalid_engine": "的引擎配置无效",
    "role_not_allowed": "未获准承担该岗位",
    "home_unavailable": "的运行目录不可用",
    "cli_unavailable": "缺少可执行的 CLI",
}


def build_reply(
    db: Database[Document], routes: TelegramRoutes, request_id: str, *, raise_verification: bool = False
) -> Document:
    """Address the original private message and read the bound run with read-only access."""
    context, chat_id, message_id = bound_telegram_message(db, routes, request_id)
    address: Document = {"chat_id": chat_id, "reply_parameters": {"message_id": message_id}}
    submission = LocalPlanSubmission(db, context, {})
    try:
        result = submission.get_task_result()
    except TaskNotFound:
        text = _STATUS_TEXT["received"]
    except ResultVerificationError:
        if raise_verification:
            raise
        text = _STATUS_TEXT["evidence_unavailable"]
    except VerifierError:
        if raise_verification:
            raise
        text = "成果验证器运行异常，已暂缓交付。"
    else:
        status = string_field(result, "status")
        if status == "review_received":
            # One attachment keeps the full patch and opinion together, including multiline Unicode.
            report = {key: result[key] for key in
                      ("request_id", "run_id", "status", "patch", "patch_sha256", "tests", "review")}
            return {**address, "method": "sendDocument", "caption": f"已收到审核意见，成果材料已核验。\n任务 {context.run_id}",
                    "document": {"filename": "result.json", "content": json.dumps(report, ensure_ascii=False, indent=2)}}
        if status == "dependency_failed":
            text = f"前置任务未成功：{string_field(result, 'failed_dependency')}。"
        elif status == "worker_unavailable":
            role = _ROLE_NAMES[string_field(result, "role")]
            reason = _WORKER_REASONS[string_field(result, "reason")]
            text = f"计划未受理：指定的{role} Worker {reason}。建议核对岗位与登录后重新提交。"
        else:
            text = intervention(status, context.run_id) or _STATUS_TEXT[status]
    return {**address, "method": "sendMessage", "text": f"{text}\n任务 {context.run_id}"}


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
