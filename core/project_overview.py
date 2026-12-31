"""Read the project's declared purpose and live settings within one workspace binding."""

from typing import cast

from pymongo.database import Database

from core.documents import Document, document, is_document, string_field
from core.model_manager import ModelManager
from core.project_models import ProjectModels
from core.project_products import ProjectProducts
from core.project_skills import ProjectSkills
from core.project_workers import ProjectWorkers
from core.team_policy import DataClass, Management
from workflows.plans import RequestContext


def project_overview(db: Database[Document], ctx: RequestContext, policy: Management, *, model_grade: DataClass | None = None,
                     include_skill_catalog: bool = True) -> Document:
    key = ProjectWorkers.key(ctx.project_id, ctx.project)
    brief = db.project_briefs.find_one({"_id": key}, {"purpose": 1, "products": 1}) or {}
    catalog = ProjectProducts.model_validate({"products": brief.get("products", [])})
    roster = ProjectWorkers.load(db, ctx.project_id, ctx.project)
    workers: list[Document] = [
        {"id": name, "engine": agent.engine, "roles": sorted(agent.roles),
         "model": selected.model or "引擎默认", "effort": selected.effort or "继承 Worker 默认"}
        for name, agent in policy.agents.items() if agent.enabled and roster.includes(name)
        and (model_grade is None or model_grade in agent.data_classes)
        for selected in (roster.effective(name, agent),)
    ]
    settings = ProjectModels.load(db, key)
    manager = ModelManager(db, policy)
    selection = manager.selection()
    primary = selection.get("profile", policy.primary)
    masters: Document = {}
    for name in (policy.primary, policy.approved_fallback):
        if name and (settings.profiles is None or name in settings.profiles) and policy.profiles[name].enabled:
            masters["primary" if name == primary else "fallback"] = manager.profile(name).model

    # Only purpose and schedule captions designated for sharing are forwarded to models.
    # Topic text is shared in the project chat, but another task may have a lower data class.
    visible: list[Document] = [{"shared_caption": {"$type": "string"}}, {"spec.topic": {"$type": "string"}}]
    if model_grade is None:
        visible.append({"principal_id": ctx.principal_id})
    query: Document = {"workspace": key, "project_id": ctx.project_id, "$or": visible}
    if model_grade is not None:
        grades = ["public", "internal", "restricted"]
        query["spec.task.data_class"] = {"$in": grades[:grades.index(model_grade) + 1]}
    schedules: list[Document] = []
    fields = {field: 1 for field in (
        "name", "shared_caption", "principal_id", "enabled", "paused_reason", "spec.local_time", "spec.pitch_research",
        "spec.timezone", "spec.weekdays", "spec.weekly_selection", "spec.candidate_count", "spec.candidate_language", "spec.product", "spec.task.data_class", "spec.task.assignments", "spec.task.deliverable_kind", "spec.task.mode",
    )}
    if model_grade is None:
        fields.update({"spec.topic": 1, "spec.task.objective": 1})
    for row in db.project_schedules.find(query, fields).sort("name", 1).limit(101):
        spec = document(row["spec"])
        task = document(spec["task"])
        item: Document = {"name": row["name"], "time": spec["local_time"], "timezone": spec["timezone"],
                          "weekdays": spec.get("weekdays"), "enabled": row["enabled"], "pause": row.get("paused_reason"),
                          "product": spec.get("product"), "deliverable_kind": task.get("deliverable_kind", "none"),
                          "workflow": task.get("mode") or "auto", "assignments": task.get("assignments", {}), "data_class": task.get("data_class")}
        if spec.get("weekly_selection"):
            item.update(weekly_selection=True, candidate_count=spec.get("candidate_count", 3), candidate_language=spec.get("candidate_language"))
            if is_document(research := spec.get("pitch_research")):
                item.update(research_days=research["days"], research_target=research["pool_size"], research_worker=research.get("worker"))
        if caption := row.get("shared_caption"):
            item["description"] = caption
        elif model_grade is None and row["principal_id"] == ctx.principal_id and "topic" not in spec:
            item["description"] = str(task["objective"])[:300]
        if "topic" in spec and model_grade is None:
            item["topic"] = spec["topic"]
        schedules.append(item)
    drive = db.drive_projects.find_one({"_id": key}, {"date_timezone": 1})
    limits = db.project_limits.find_one({"_id": key}, {"limits": 1}) or {}
    return {
        "project": ctx.project_id, "purpose": brief.get("purpose"), "workers": workers,
        "products": [p.names[0] for p in catalog.products],
        "pitch_skills": {p.names[0]: p.pitch_skill.skill for p in catalog.products if p.pitch_skill and include_skill_catalog},
        "editorial_teams": {p.names[0]: p.editorial.model_dump(exclude_none=True, exclude=({"stage_skills", "stage_instructions", "required_polish", "post_research"} if not include_skill_catalog else {"stage_instructions"} if model_grade else None))
                            for p in catalog.products if p.editorial},
        "product_folders": {p.names[0]: p.delivery_subfolder for p in catalog.products if p.delivery_subfolder},
        "product_parents": {p.names[0]: p.delivery_parent for p in catalog.products if p.delivery_parent},
        "workspace_copies": [p.names[0] for p in catalog.products if p.workspace_copy],
        "topic_series": catalog.topic_series,
        "product_files": {p.names[0]: list(p.files) for p in catalog.products},
        "worker_pool": "继承部署池" if roster.workers is None else "项目指定",
        "planning_models": masters, "data_classes": sorted(settings.data_classes) if settings.data_classes is not None else None,
        "schedules": schedules[:100], "more_schedules": len(schedules) > 100,
        "skills": [string_field(r, "name") for r in ProjectSkills(ctx.project_id, ctx.project, ctx.artifact_root).installed()]
                  if include_skill_catalog and ctx.artifact_root else [],
        "drive": {"connected": drive is not None, "date_timezone": (drive or {}).get("date_timezone")},
        "limits": limits.get("limits", {}),
    }


def overview_text(view: Document) -> str:
    workers = cast(list[Document], view["workers"])
    schedules = cast(list[Document], view["schedules"])
    roles = {"pm": "任务规划与协调", "researcher": "研究取证", "operator": "浏览器和桌面操作", "engineer": "实现与修改", "reviewer": "独立评审",
             "qa": "测试验收", "architect": "设计与综合"}
    lines = [f"项目 {view['project']}", str(view.get("purpose") or "尚未登记项目用途。"),
             f"\nWorker（{view['worker_pool']}）"]
    for worker in workers:
        allowed = "、".join(roles.get(r, r) for r in cast(list[str], worker["roles"]))
        lines.append(f"• {worker['id']}（{worker['engine']}）可承担{allowed}。模型 {worker['model']}，推理强度 {worker['effort']}。")
    if not workers:
        lines.append("暂无可用配置。")
    products = document(view.get("product_files", {}))
    lines.append(("项目交付品及临时任务文件名：" + "、".join(f"{p}（{'、'.join(cast(list[str], names))}）" for p, names in products.items()))
                 if products else "项目交付品由任务或计划单独指定。")
    parents = document(view.get("product_parents", {}))
    folders = document(view.get("product_folders", {}))
    dated = "YYYY-MM-DD" if document(view.get("drive", {})).get("date_timezone") else None
    for product in parents | folders:
        parts = (parents.get(product), dated, folders.get(product))
        path = "/".join(str(part) for part in parts if part)
        lines.append(f"• {product}交付到 {path}/")
    if copies := view.get("workspace_copies"):
        lines.append("• 下列成品在 Drive 交付时另存至项目工作区的交付目录：" + "、".join(cast(list[str], copies)))
    for product, skill in document(view.get("pitch_skills", {})).items():
        lines.append(f"• {product}由主控使用 {skill} 策划候选题。")
    for product, team in document(view.get("editorial_teams", {})).items():
        staff = document(team)
        if is_document(scout := staff.get("post_research")):
            lines.append(f"• {product}由 {scout['worker']} 独立调研选题，交给撰稿人核实。")
        if staff.get("article_bundle"):
            layout = "使用指定子目录" if product in folders else "按标题建目录"
            lines.append(f"• {product}通过审核后{layout}，随文交付来源说明中的独立文本附件。")
        elif staff.get("article_title_filenames"):
            lines.append(f"• {product}交付文件按最终文章标题命名。")
        polish = ""
        if is_document(pin := staff.get("required_polish")):
            polish = (f"每轮由 {editor} 使用 {pin['skill']} 改写正文，审核员对照原稿审核。"
                      if (editor := pin.get("rewrite_worker")) else f"每轮送审前必须单独使用 {pin['skill']} 润色本轮正文。")
        lines.append(f"• {product}由 {staff['writer']} 撰稿，{staff['fact_checker']} 独立查证并审核。"
                     + polish
                     + (f"最多审核 {staff['review_rounds']} 轮（含初审）。" if staff.get("review_rounds") else "")
                     + (f"通过后由 {staff['designer']} 设计封面，按核准数据绘制必要的图表。" if staff.get("designer") else "")
                     + ("逐篇放行，只返修未通过的稿件；Drive 和 Telegram 仅交付最终结果。" if staff.get("review_each_post") else "")
                     + ("达到返修上限的退稿标明原因并归档。" if staff.get("archive_rejected") else ""))
    lines.append("\n定时任务")
    for plan in schedules:
        days = plan["weekdays"]
        when = "、".join("周" + "一二三四五六日"[d - 1] for d in cast(list[int], days)) if days else "每天"
        state = "启用" if plan["enabled"] else "待设置主题" if plan["pause"] == "awaiting_topic" else "暂停"
        duties = {"operator": "撰稿", "researcher": "独立事实审核", "architect": "封面与数据图"} if plan.get("workflow") == "editorial" else roles
        duty = "、".join(f"{w} 负责{duties.get(r, r)}" for r, w in document(plan["assignments"]).items()) or "按任务分配 Worker"
        lines.append(f"• {plan['name']} · {when} {plan['time']} {plan['timezone']} · {state}。工作流 {plan.get('workflow', 'auto')}。{duty}。"
                     + (f"选题前由{plan.get('research_worker') or '撰稿人'}调研近 {plan['research_days']} 天的事件，目标 {plan['research_target']} 件。" if plan.get("research_days") else "")
                     + (f"每期提出 {plan['candidate_count']} 个候选，成员选定后执行。" if plan.get("weekly_selection") else "")
                     + (f"项目成品：{plan['product']}。" if plan.get("product") else "")
                     + {"files": "交付最终文件。", "report": "交付独立文字报告。"}.get(str(plan["deliverable_kind"]), "")
                     + str(plan.get("description", "")) + (f" 主题：{plan['topic']}" if plan.get("topic") else ""))
    if not schedules:
        lines.append("暂无可见计划。")
    if view["more_schedules"]:
        lines.append("显示前 100 项。可用 /schedules 翻阅个人计划。")
    masters = document(view["planning_models"])
    drive = document(view["drive"])
    limits = document(view["limits"])
    lines.extend(["", f"主控模型：{masters.get('primary') or '未配置或项目未启用'}；备用：{masters.get('fallback') or '未配置或项目未启用'}。",
                  "资料等级：" + ("继承部署策略" if view["data_classes"] is None else "、".join(cast(list[str], view["data_classes"])) or "全部禁用"),
                  "项目技能：" + ("、".join(cast(list[str], view["skills"])) or "暂无"),
                  "Drive 交付：" + ("已连接项目目录" if drive["connected"] else "未连接")
                  + (f"，手动任务按 {drive['date_timezone']} 日期归档，定时任务按计划当地日期归档" if drive.get("date_timezone") else ""),
                  "项目限额：" + ("、".join(f"{k}={v}" for k, v in limits.items() if v is not None) or "不限额")])
    resources = view.get("resources")
    if is_document(resources):
        lines.append("工具权限：" + ("；".join(f"{k}（{v}）" for k, v in resources.items()) or "未配置浏览器或桌面"))
    return "\n".join(lines)
