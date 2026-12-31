"""Authenticated Personal AI OS management API and same-origin dashboard."""

import asyncio
import base64
import hashlib
import json
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from core.account_oauth import begin, finish
from core.accounts import AccountSpec
from core.approvals import PublishDraft
from core.browser_access import SitePermissionsBusy
from core.control import Access, Control, private_file
from core.controller_config import Config, DesktopBinding
from core.documents import Document, string_field
from core.emergency import mark_stopped, resume, stopped
from core.history import UsageHistoryPending
from core.identifiers import Name
from core.locks import ResourceBusy
from core.model_manager import ModelManager, WaitingMaster
from core.project_budget import ProjectLimitReached, ProjectLimits
from core.project_models import ProjectDataDenied, ProjectModels
from core.project_permissions import (
    PermissionEdit,
    PermissionView,
    RevisionChanged,
    SiteCapacity,
)
from core.project_products import ProductConflict, ProjectProducts
from core.project_schedules import DailySchedule, ScheduleConflict, schedule, schedules
from core.project_skills import MAX_PACKAGE, Package, SkillError, global_names
from core.project_workers import ProjectWorkers
from core.studio import MAX_UPLOAD, Desk, StudioError, summary
from core.team_policy import (
    Management,
    ModelCallLimit,
    PolicyModel,
    Proposal,
    TeamRequest,
)
from tools.desktop_control import Viewers, screenshot
from tools.skill_sources import github_package
from tools.web_login import WebLogins
from workflows.plans import ResultVerificationError, StoreUnavailable
from workflows.verification import RecoveryError


class CliModelEdit(PolicyModel):
    model: Name


class NewProject(PolicyModel):
    name: Name


class GitHubSkill(PolicyModel):
    url: Annotated[str, Field(min_length=1, max_length=2048)]


class ProjectAssignment(PolicyModel):
    assigned: bool


class Task(PolicyModel):
    project: Name
    request: Name
    task: TeamRequest


class Decision(PolicyModel):
    action_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class DraftInput(PolicyModel):
    request: Name
    reference: Name
    draft: PublishDraft
    sources: list[str]


class WorkerEvidence(PolicyModel):
    request: Name
    stage: Name


class Review(PolicyModel):
    draft_hash: str
    accept: bool


class Reconciliation(PolicyModel):
    post_id: Name | None = None
    confirmed_absent: bool = False


DASHBOARD_DIR = Path(__file__).resolve().parents[1] / "dashboard/dist"


def application(
    db: Database[Document],
    cfg: Config,
    policy: Management,
    access: Access,
    client: MongoClient[Document] | None = None,
) -> FastAPI:
    viewers = Viewers()
    logins = WebLogins()
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        try:
            yield
        finally:
            logins.close()
            viewers.close()
            if client is not None:
                client.close()

    app = FastAPI(
        title="Personal AI OS",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def session(authorization: Annotated[str | None, Header()] = None) -> Control:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Authentication required")
        try:
            actor = access.authenticate(authorization.removeprefix("Bearer "))
        except PermissionError:
            raise HTTPException(401, "Authentication required") from None
        return Control(db, cfg, policy, actor)

    @app.exception_handler(UsageHistoryPending)
    async def usage_pending(_: Request, exc: UsageHistoryPending) -> JSONResponse:
        return JSONResponse({"code": "usage_upgrade_pending", "detail": str(exc)}, status_code=503)

    @app.exception_handler(ProjectDataDenied)
    async def data_denied(_: Request, exc: ProjectDataDenied) -> JSONResponse:
        return JSONResponse({"code": "project_data_denied", "detail": str(exc)}, status_code=403)

    @app.exception_handler(PermissionError)
    async def denied(_: Request, _exc: PermissionError) -> JSONResponse:
        return JSONResponse({"detail": "Access denied"}, status_code=403)

    @app.exception_handler(SiteCapacity)
    async def site_capacity(_: Request, exc: SiteCapacity) -> JSONResponse:
        return JSONResponse({"code": "site_capacity", "detail": str(exc)}, status_code=409)

    @app.exception_handler(SitePermissionsBusy)
    async def site_busy(_: Request, exc: SitePermissionsBusy) -> JSONResponse:
        return JSONResponse({"code": "site_permissions_busy", "detail": str(exc)}, status_code=423)

    @app.exception_handler(ProductConflict)
    async def product_conflict(_: Request, exc: ProductConflict) -> JSONResponse:
        return JSONResponse({"code": "project_product_conflict", "detail": str(exc)}, status_code=422)

    @app.exception_handler(ScheduleConflict)
    async def schedule_conflict(_: Request, exc: ScheduleConflict) -> JSONResponse:
        return JSONResponse({"code": "schedule_conflict", "detail": str(exc)}, status_code=409)

    @app.exception_handler(SkillError)
    async def invalid_skill(_: Request, exc: SkillError) -> JSONResponse:
        return JSONResponse({"code": "invalid_skill", "detail": str(exc)}, status_code=422)

    @app.exception_handler(ValueError)
    @app.exception_handler(RecoveryError)
    async def conflict(_: Request, _exc: Exception) -> JSONResponse:
        # Validation and provider messages may carry input; expose only fixed errors.
        return JSONResponse(
            {"detail": "Action unavailable or state changed"}, status_code=409
        )

    @app.exception_handler(ResultVerificationError)
    async def unverified(_: Request, _exc: ResultVerificationError) -> JSONResponse:
        # Its own code, so a client never mistakes another refusal for failed evidence.
        return JSONResponse(
            {"detail": "Task result could not be verified", "code": "result_unverified"},
            status_code=409,
        )

    @app.exception_handler(PyMongoError)
    @app.exception_handler(StoreUnavailable)
    async def database_error(_: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "Control database unavailable"}, status_code=503)

    @app.exception_handler(ProjectLimitReached)
    async def budget_exhausted(_: Request, exc: ProjectLimitReached) -> JSONResponse:
        return JSONResponse(
            {"detail": "Project limit reached", "limit": exc.resource}, status_code=429
        )

    @app.get("/health")
    def health(control: Annotated[Control, Depends(session)]) -> Document:
        _ = control.db.command("ping")
        return {
            "status": "stopped" if stopped() else "ready",
            "admin": control.actor.admin and not control.actor.service,
            "principal": control.actor.principal,
        }

    @app.get("/health/production")
    def production(control: Annotated[Control, Depends(session)]) -> Document:
        from core.production_health import production_health

        control.admin()
        if stopped():
            return {"status":"stopped", "stale":[], "issues":{}}
        return production_health(control.db, telegram=bool(access.bot_id))

    @app.get("/projects")
    def projects(control: Annotated[Control, Depends(session)]) -> list[str]:
        return control.projects()

    @app.post("/projects")
    def create(
        body: NewProject, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.create(body.name)

    @app.get("/projects/{project}/members")
    def members(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        return control.members(project, access)

    @app.put("/projects/{project}/members/{principal}")
    def assign(
        project: str,
        principal: str,
        body: ProjectAssignment,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        return control.assign(project, principal, body.assigned, access)

    @app.get("/projects/{project}")
    def project_info(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        config = control.config(project)
        return {
            "project_id": project,
            "tasks": control.task_count(project),
            "resources": sorted(config.project_tools.get(project, {})),
        }

    @app.get("/projects/{project}/skills")
    def skills(project: str, control: Annotated[Control, Depends(session)]) -> Document:
        return {
            "global": global_names(),
            "installed": control.skill_library(project).installed(),
        }

    @app.exception_handler(StudioError)
    async def studio_error(_: Request, exc: StudioError) -> JSONResponse:
        return JSONResponse({"code": "studio_error", "detail": str(exc)}, status_code=409)

    @app.get("/projects/{project}/studio")
    def studio_board(project: str, control: Annotated[Control, Depends(session)]) -> Document:
        return Desk(control, project).board()

    @app.post("/projects/{project}/studio/{request_id}")
    async def studio_job(project: str, request_id: Name, request: Request,
                         control: Annotated[Control, Depends(session)], upload: bool = False,
                         upload_kind: Literal["analyze", "asset"] = "analyze") -> Document:
        desk = await asyncio.to_thread(Desk, control, project)
        if not desk.enabled:
            raise PermissionError("Studio not enabled")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > (MAX_UPLOAD if upload else 16384):
                raise StudioError("附件或文字超过上限。")
            data.extend(chunk)
        command = upload_kind if upload else data.decode()
        row = await asyncio.to_thread(desk.submit, command, "web/" + request_id,
                                      payload=bytes(data) if upload else None)
        return summary(row)

    @app.post("/projects/{project}/skills/upload")
    async def upload_skill(
        project: str,
        kind: Literal["markdown", "zip"],
        request: Request,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        _ = await asyncio.to_thread(control.skill_library, project)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_PACKAGE:
                raise SkillError("上传文件最大为 8 MiB。")
            data.extend(chunk)
        package = await asyncio.to_thread(
            Package.read, bytes(data), archive=kind == "zip"
        )
        return await asyncio.to_thread(control.install_skill, project, package)

    @app.post("/projects/{project}/skills/github")
    def github_skill(
        project: str, body: GitHubSkill, control: Annotated[Control, Depends(session)]
    ) -> Document:
        _ = control.skill_library(project)
        return control.install_skill(project, github_package(body.url))

    @app.delete("/projects/{project}/skills/{name}")
    def remove_skill(
        project: str, name: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        control.remove_skill(project, name)
        return {"removed": name}

    @app.get("/projects/{project}/model-policy")
    def project_models(project: str, control: Annotated[Control, Depends(session)]) -> Document:
        return control.planning_policy(project)

    @app.put("/projects/{project}/model-policy")
    def set_project_models(
        project: str, body: ProjectModels, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.planning_policy(project, body)

    @app.get("/projects/{project}/products")
    def get_products(project: str, control: Annotated[Control, Depends(session)]) -> ProjectProducts:
        return control.products(project)

    @app.put("/projects/{project}/products")
    def put_products(project: str, body: ProjectProducts, control: Annotated[Control, Depends(session)]) -> ProjectProducts:
        return control.products(project, body)

    @app.get("/projects/{project}/workers")
    def project_workers(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.workers(project)

    @app.put("/projects/{project}/workers")
    def configure_workers(
        project: str,
        body: ProjectWorkers,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        return control.workers(project, body)

    @app.get("/projects/{project}/permissions")
    def permissions(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> PermissionView:
        return control.permissions(project)

    @app.get("/projects/{project}/limits")
    def limits(project: str, control: Annotated[Control, Depends(session)]) -> Document:
        return control.limits(project)

    @app.put("/projects/{project}/limits")
    def configure_limits(
        project: str, body: ProjectLimits, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.limits(project, body)

    @app.put("/projects/{project}/permissions")
    def update_permissions(
        project: str,
        body: PermissionEdit,
        control: Annotated[Control, Depends(session)],
    ) -> PermissionView:
        try:
            return control.permissions(project, body)
        except RevisionChanged:
            raise HTTPException(412, "Reload the project permissions") from None
        except ResourceBusy:
            raise HTTPException(423, "Project GUI permissions are in use") from None

    @app.get("/projects/{project}/schedules")
    def list_schedules(project: str, control: Annotated[Control, Depends(session)], after: str = "", shared: bool = False) -> Document:
        items, cursor = schedules(control, project, after, shared=shared)
        return {"items": items, "next": cursor}

    @app.get("/projects/{project}/schedules/{name}")
    def get_schedule(project: str, name: Name, control: Annotated[Control, Depends(session)], shared: bool = False) -> Document:
        return schedule(control, project, name, shared=shared)

    @app.put("/projects/{project}/schedules/{name}")
    def save_schedule(project: str, name: Name, body: DailySchedule, control: Annotated[Control, Depends(session)],
                      create_only: bool = False, revision: str | None = None, shared: bool = False) -> Document:
        return schedule(control, project, name, body, create_only=create_only, revision=revision, shared=shared)

    @app.post("/projects/{project}/schedules/{name}/{command}")
    def switch_schedule(project: str, name: Name, command: Literal["pause", "resume"],
                        control: Annotated[Control, Depends(session)], revision: str | None = None, shared: bool = False) -> Document:
        return schedule(control, project, name, command, revision=revision, shared=shared)

    @app.delete("/projects/{project}/schedules/{name}")
    def delete_schedule(project: str, name: Name, control: Annotated[Control, Depends(session)],
                        revision: str | None = None, shared: bool = False) -> Document:
        return schedule(control, project, name, "delete", revision=revision, shared=shared)

    @app.post("/tasks")
    def submit(body: Task, control: Annotated[Control, Depends(session)]) -> Document:
        control.human()
        return control.submit(body.project, body.request, body.task)

    @app.post("/plans")
    def plan(body: Task, control: Annotated[Control, Depends(session)]) -> Document:
        if not control.actor.service:
            raise PermissionError()
        return control.submit(body.project, body.request, body.task, planned=True)

    @app.get("/tasks")
    def tasks(
        project: str,
        control: Annotated[Control, Depends(session)],
        response: Response,
    ) -> list[Document]:
        rows, older = control.task_list(project, summary=True)
        if older:
            # Each kind of history that holds more than the number listed.
            response.headers["X-Tasks-Truncated"] = ", ".join(
                f"{kind}={listed}" for kind, listed in older.items()
            )
        return rows

    @app.get("/tasks/{run}/stages")
    def stages(
        project: str, run: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        return control.stages(project, run)

    @app.get("/tasks/{run}")
    def status(
        project: str, run: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.task(project, run, "status")

    @app.get("/tasks/{run}/result")
    def result(
        project: str, run: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        try:
            return control.task(project, run, "result")
        except RecoveryError:
            # Reading a result raises this only when its stored evidence does not hold.
            raise ResultVerificationError("Task result evidence failed") from None

    @app.post("/tasks/{run}/posts/{slot}/retry")
    def retry_post(project: str, run: str, slot: str, request: Name, control: Annotated[Control, Depends(session)]) -> Document:
        _ = control.retry_post(project, run, slot, request)
        return {"run_id": run, "slot": slot}

    @app.post("/tasks/{run}/{command}")
    def operate(
        project: str,
        run: str,
        command: Literal["cancel", "pause", "resume", "run"],
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.human()
        return control.task(project, run, command)

    @app.get("/agents")
    def agents(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        return control.inventory(project)

    @app.get("/sessions")
    def sessions(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        return list(
            db.sessions.find(
                control.scope(project),
                {"_id": 0, "role": 1, "worker": 1, "run_id": 1, "fence": 1},
            ).limit(250)
        )

    @app.get("/desktops")
    def desktops(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[str]:
        return [
            k
            for k, v in control.config(project).project_tools.get(project, {}).items()
            if isinstance(v, DesktopBinding)
        ]

    @app.post("/desktops/{key}/{command}")
    def desktop_control(
        project: str,
        key: str,
        command: Literal["takeover", "release", "screenshot"],
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        if command == "screenshot":
            return {"png": base64.b64encode(screenshot(control, project, key)).decode()}
        return (
            viewers.take(control, project, key)
            if command == "takeover"
            else viewers.release(control, project, key)
        )

    @app.get("/approvals")
    def approvals(
        project: str, response: Response, control: Annotated[Control, Depends(session)],
        after: str | None = None, limit: int = 100, summary: bool = False,
    ) -> list[Document]:
        control.human()
        items, cursor = control.pending_page(project, after=after, limit=limit, summary=summary)
        if cursor is not None:
            response.headers["X-Next-Cursor"] = cursor
        return items

    @app.get("/approvals/count")
    def approval_count(project: str, control: Annotated[Control, Depends(session)]) -> Document:
        control.human()
        return control.pending_count(project)

    @app.get("/approvals/{ref}")
    def approval(
        project: str, ref: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        control.human()
        return control.approval(project, ref).show()

    @app.get("/approvals/{ref}/attachments/{index}")
    def attachment(
        project: str,
        ref: str,
        index: int,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.human()
        return control.approval(project, ref).attachment(index)

    @app.post("/approvals/{ref}/{command}")
    def decide(
        project: str,
        ref: str,
        command: Literal["approve", "reject", "invalidate"],
        body: Decision,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.human()
        return control.approval(project, ref).decide(command, body.action_hash)

    @app.get("/events")
    def events(
        project: str, control: Annotated[Control, Depends(session)],
        run: str | None = None, offset: int = 0, limit: int = 100,
    ) -> list[Document]:
        return control.events(project, run, offset=offset, limit=limit)

    @app.get("/events/stream")
    async def stream(
        project: str, request: Request, control: Annotated[Control, Depends(session)]
    ) -> StreamingResponse:
        _ = control.scope(project)

        async def watch() -> AsyncIterator[str]:
            previous = ""
            while not await request.is_disconnected():
                try:
                    current = json.dumps(
                        await asyncio.to_thread(control.events, project), ensure_ascii=False
                    )
                except PermissionError:
                    return
                yield (
                    "data: " + current + "\n\n"
                    if current != previous
                    else ": heartbeat\n\n"
                )
                previous = current
                await asyncio.sleep(2)

        return StreamingResponse(
            watch(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/models")
    def models(project: str, control: Annotated[Control, Depends(session)]) -> Document:
        _ = control.scope(project)
        profiles: list[Document] = []
        manager = ModelManager(db, policy)
        selection = manager.selection()
        for name in policy.profiles:
            profile = manager.profile(name)
            health = db.model_health.find_one(
                {"_id": manager.health_key(name, profile)},
                {"_id": 0, "state": 1, "checked": 1},
            ) or {"state": "unprobed"}
            profiles.append(
                {
                    "id": name,
                    "model": profile.model,
                    "auth": profile.auth,
                    "provider": profile.provider,
                    "enabled": profile.enabled,
                    "health": health,
                    "selectable": name in (policy.primary, policy.approved_fallback),
                }
            )
        result: Document = {
            "primary": policy.primary,
            "fallback": policy.approved_fallback,
            "selected": selection.get("profile", policy.primary),
            "profiles": profiles,
        }
        if control.actor.admin and not control.actor.service:
            limits: list[Document] = []
            for group, profile in {
                p.quota_group: p for p in policy.profiles.values()
            }.items():
                usage = (
                    db.model_budgets.find_one(
                        {"_id": manager.daily_group_key(group)}, {"calls": 1}
                    )
                    or {}
                )
                limits.append(
                    {
                        "group": group,
                        "max_calls": manager.call_limit(profile),
                        "calls": usage.get("calls", 0),
                    }
                )
            result["call_limits"] = limits
        return result

    @app.put("/admin/model-groups/{group}/call-limit")
    def set_model_call_limit(
        group: Name,
        project: str,
        body: ModelCallLimit,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.admin()
        _ = control.scope(project)
        if not any(p.quota_group == group for p in policy.profiles.values()):
            raise HTTPException(404, "Unknown model quota group")
        _ = db.model_group_limits.update_one(
            {"_id": group},
            {
                "$set": {
                    "max_calls": body.max_calls,
                    "updated_by": control.actor.principal,
                }
            },
            upsert=True,
        )
        return {"group": group, "max_calls": body.max_calls}

    @app.put("/admin/models/{name}/{client}-model")
    def set_cli_model(
        name: str,
        client: Literal["claude", "codex"],
        project: str,
        body: CliModelEdit,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.admin()
        team = control.team(project, "model-check-" + os.urandom(8).hex())
        registered = policy.profiles.get(name)
        if (
            not registered
            or name not in (policy.primary, policy.approved_fallback)
            or registered.auth != client + "_cli"
            or not registered.enabled
        ):
            raise ValueError("Expected an approved native planning profile")
        try:
            _ = team.manager.decide(
                team.ctx.run_id,
                "public",
                {"objective": "Classify a greeting as question/single."},
                Proposal,
                probe=name,
                candidate=body.model,
            )
        except WaitingMaster:
            raise HTTPException(409, "Candidate model did not pass its probe") from None
        _ = db.model_selection.update_one(
            {"_id": team.manager.model_override_key(name)},
            {"$set": {"model": body.model, "selected_by": control.actor.principal}},
            upsert=True,
        )
        return {"profile": name, "model": body.model}

    @app.post("/admin/models/{name}/select")
    def select_model(
        name: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        control.admin()
        if (
            name not in (policy.primary, policy.approved_fallback)
            or not policy.profiles[name].enabled
        ):
            raise ValueError("Profile is outside the configured fallback policy")
        manager = ModelManager(db, policy)
        if not db.model_health.find_one(
            {
                "_id": manager.health_key(name, manager.profile(name)),
                "state": "ok",
                "checked": {"$gte": time.time() - policy.health_seconds},
            }
        ):
            raise ValueError("A fresh successful model probe is required")
        _ = db.model_selection.update_one(
            {"_id": manager.selection_key()},
            {"$set": {"profile": name, "selected_by": control.actor.principal}},
            upsert=True,
        )
        return {"selected": name}

    @app.get("/usage/summary")
    def usage_summary(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.usage(project)

    @app.get("/usage")
    def usage(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        # The most recent calls and stages. Totals come from /usage/summary.
        master = list(db.model_usage.aggregate([
            *control.model_call_pipeline(project, recent=500),
            {"$project": {"_id": 0, "run_id": 1, "selection_reason": 1, "profile": 1,
                          "tokens": 1, "usage_source": 1, "quota_group": 1, "status": 1, "duration": 1}},
        ]))
        workers = list(
            db.executions.find(
                control.scope(project),
                {
                    "_id": 0,
                    "run_id": 1,
                    "stage": 1,
                    "role": 1,
                    "worker": 1,
                    "state": 1,
                    "evidence.worker_id": 1,
                    "evidence.engine": 1,
                    "evidence.role": 1,
                },
            )
            .sort([("created_at", -1), ("storage_order", -1), ("_id", -1)])
            .limit(500)
        )
        return [{"source": "master", **item} for item in master] + [
            {"source": "worker", "usage_source": "unknown", "tokens": None, **item}
            for item in workers
        ]

    @app.post("/admin/stop")
    def stop(control: Annotated[Control, Depends(session)]) -> Document:
        control.admin()
        mark_stopped()
        logins.close()
        viewers.close()
        return control.stop()

    @app.post("/admin/resume")
    def reopen(control: Annotated[Control, Depends(session)]) -> Document:
        control.admin()
        resume(db)
        return {"stopped": False}

    @app.get("/accounts")
    def accounts(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        handler = control.publishing(project).accounts
        return [
            handler.info(string_field(row, "_id"))
            for row in db.accounts.find(handler.scope, {"_id": 1})
        ]

    @app.post("/accounts")
    def register(
        project: str, body: AccountSpec, control: Annotated[Control, Depends(session)]
    ) -> Document:
        control.admin()
        return control.publishing(project).accounts.register(body)

    @app.get("/accounts/{account}/status")
    def account_status(
        project: str, account: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.publishing(project).accounts.info(account)

    @app.post("/accounts/{account}/{command}")
    def account_operation(
        project: str,
        account: str,
        command: Literal["authorize", "finish-login", "revoke"],
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        if command == "finish-login":
            return logins.finish(control, project, account)
        control.admin()
        handler = control.publishing(project)
        spec = handler.spec(account)
        if command == "authorize" and spec.platform == "generic_website":
            return logins.start(control, project, account)
        if command == "revoke" and spec.platform == "generic_website":
            return logins.revoke(control, project, account)
        if command == "authorize" and spec.oauth_client_id:
            with handler.accounts.lease(account):
                return begin(handler.accounts, spec)
        return (
            handler.authorize(account)
            if command == "authorize"
            else handler.revoke(account)
        )

    @app.get("/oauth/callback")
    def callback(state: str, code: str) -> Document:
        row = db.oauth_requests.find_one(
            {"_id": hashlib.sha256(state.encode()).hexdigest(), "status": "WAITING"}
        )
        if not row:
            raise ValueError("Invalid authorization state")
        principal = string_field(row, "principal_id")
        project = string_field(row, "project_id")
        actor = next(
            (
                v
                for v in access.tokens.values()
                if v.principal == principal and v.admin and not v.service
            ),
            None,
        )
        if actor is None:
            raise PermissionError()
        handler = Control(db, cfg, policy, actor).publishing(project)
        spec = handler.spec(string_field(row, "account"))
        return finish(handler.accounts, spec, state, code, handler.vault(spec))

    @app.get("/drafts")
    def drafts(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        return list(
            db.content_drafts.find(
                control.scope(project),
                {
                    "_id": 1,
                    "request_id": 1,
                    "snapshot": 1,
                    "persona": 1,
                    "status": 1,
                    "draft_hash": 1,
                    "sources": 1,
                },
            ).limit(250)
        )

    @app.post("/drafts")
    def draft(
        project: str, body: DraftInput, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.publishing(project, body.request).draft(
            body.reference, body.draft.model_dump_json().encode(), body.sources
        )

    @app.post("/drafts/{ref}/from-research")
    def research_draft(
        project: str,
        request: str,
        ref: str,
        body: WorkerEvidence,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        proof = control.team(project, body.request).proof(body.stage)
        if proof.get("role") != "researcher":
            raise ValueError("Researcher evidence required")
        proposal = DraftInput.model_validate_json(string_field(proof, "text"))
        if proposal.reference != ref or proposal.request != request:
            raise ValueError("Researcher draft bound to a different action")
        return control.publishing(project, request).draft(
            ref,
            proposal.draft.model_dump_json().encode(),
            [*proposal.sources, string_field(proof, "execution_id")],
        )

    @app.post("/drafts/{ref}/from-review")
    def reviewed(
        project: str,
        request: str,
        ref: str,
        body: WorkerEvidence,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        proof = control.team(project, body.request).proof(body.stage)
        if proof.get("role") != "reviewer" or proof.get("verdict") != "pass":
            raise ValueError("Passing reviewer evidence required")
        decision = Review.model_validate_json(string_field(proof, "text"))
        return control.publishing(project, request).review(
            ref, decision.draft_hash, decision.accept
        )

    @app.post("/drafts/{ref}/review")
    def review(
        project: str,
        request: str,
        ref: str,
        body: Review,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.human()
        return control.publishing(project, request).review(
            ref, body.draft_hash, body.accept
        )

    @app.post("/drafts/{ref}/request-approval")
    def request_approval(
        project: str,
        request: str,
        ref: str,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        return control.publishing(project, request).request(ref)

    @app.get("/platform-actions/{ref}")
    def action(
        project: str, ref: str, control: Annotated[Control, Depends(session)]
    ) -> Document:
        return control.approval(project, "platform:" + ref).show()

    @app.post("/platform-actions/{ref}/publish")
    def publish(
        project: str,
        request: str,
        ref: str,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.human()
        return control.publishing(project, request).publish(ref)

    @app.post("/platform-actions/{ref}/reconcile")
    def reconcile(
        project: str,
        request: str,
        ref: str,
        body: Reconciliation,
        control: Annotated[Control, Depends(session)],
    ) -> Document:
        control.admin()
        return control.publishing(project, request).reconcile(
            ref, body.post_id, confirmed_absent=body.confirmed_absent
        )

    @app.get("/publications")
    def publications(
        project: str, control: Annotated[Control, Depends(session)]
    ) -> list[Document]:
        return list(
            db.publications.find(
                control.scope(project),
                {"_id": 1, "external_post_id": 1, "account_id": 1, "published_at": 1},
            ).limit(250)
        )

    if DASHBOARD_DIR.is_dir():
        app.mount("/", StaticFiles(directory=DASHBOARD_DIR, html=True), name="dashboard")
    return app


def factory() -> FastAPI:
    cfg = Config.model_validate_json(
        Path(os.environ["AIOS_CONTROL_CONFIG"]).read_bytes()
    )
    policy = Management.model_validate_json(
        Path(os.environ["AIOS_TEAM_POLICY"]).read_bytes()
    )
    access = Access.model_validate_json(
        private_file(Path(os.environ["AIOS_ACCESS_FILE"]))
    )
    mongo = MongoClient[Document](
        os.environ["AIOS_MONGO_URI"], w=1, journal=True, serverSelectionTimeoutMS=5000
    )
    return application(mongo.get_default_database(), cfg, policy, access, mongo)
