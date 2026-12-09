"""Human administrator commands for the current project's GUI permissions."""

from pydantic import TypeAdapter

from core.control import Control
from core.documents import Document, is_document
from core.emergency import EmergencyStop
from core.locks import ResourceBusy
from core.project_permissions import (
    BrowserSites,
    PermissionEdit,
    Permissions,
    PermissionView,
    RevisionChanged,
    https_origin,
)
from core.resources import DesktopApp

USAGE = (
    "/permissions allow <资源> <值> 或 /permissions deny <资源> <值>\n"
    "桌面应用填 editor 或 writer。浏览器填 local 或完整的 HTTPS 来源。"
)
STALE = "项目权限已变更，请重新发送 /permissions 查看后再修改。"


def _change(view: PermissionView, args: str) -> PermissionEdit | str:
    parts = args.split()
    if len(parts) != 3 or parts[0] not in ("allow", "deny"):
        return USAGE
    action, key, value = parts
    allow = action == "allow"
    browsers = dict(view.permissions.browsers)
    desktops = dict(view.permissions.desktops)
    if key in desktops:
        try:
            app = TypeAdapter(DesktopApp).validate_python(value)
        except ValueError:
            return "桌面应用可填写 editor 或 writer。"
        apps = set(desktops[key])
        if allow:
            apps.add(app)
        else:
            apps.discard(app)
        desktops[key] = tuple(sorted(apps))
    elif key in browsers:
        sites = browsers[key]
        if value == "local":
            if key not in view.local_sites:
                return "这个浏览器没有登记本地站点。"
            browsers[key] = BrowserSites(local=allow, origins=sites.origins, public_web=sites.public_web)
        else:
            try:
                origin = https_origin(value)
            except ValueError:
                return "请填写公网 HTTPS 来源，仅包含主机和可选端口。"
            origins = list(sites.origins)
            if allow and origin not in origins:
                origins.append(origin)
            elif not allow and origin in origins:
                origins.remove(origin)
            try:
                browsers[key] = BrowserSites(local=sites.local, origins=tuple(origins), public_web=sites.public_web)
            except ValueError:
                return "浏览器的网站数量已达到上限，可先移除一个来源。"
    else:
        return "资源未在当前项目登记，请发送 /permissions 查看资源名称。"
    return PermissionEdit(
        revision=view.revision,
        permissions=Permissions(browsers=browsers, desktops=desktops),
    )


def _summary(project: str, view: PermissionView, *, edited: bool) -> str:
    lines = [f"项目 {project} 的权限" + ("已保存" if edited else "")]
    for key, apps in sorted(view.permissions.desktops.items()):
        lines.append(f"{key}  允许的应用  {', '.join(apps) or '无'}")
    for key, sites in sorted(view.permissions.browsers.items()):
        local = (
            ("允许" if sites.local else "关闭") if key in view.local_sites else "未登记"
        )
        lines.extend([f"{key}  本地站点  {local}", "允许的 HTTPS 网站"])
        if sites.public_web:
            lines.append("公网 HTTPS 自动放行")
        lines.extend(sites.origins or ("无",))
    if view.permissions.desktops or view.permissions.browsers:
        lines.extend(["", USAGE])
    else:
        lines.append("项目尚未登记浏览器或桌面资源。")
    return "\n".join(lines)


def manage_permissions(
    ctl: Control, project: str, pref_id: str, delivery: str, prefs: Document, args: str
) -> str:
    view = ctl.permissions(project)
    if args:
        seen = prefs.get("permission_view")
        if (
            not is_document(seen)
            or seen.get("project") != project
            or not ctl.db.bot_deliveries.find_one(
                {
                    "_id": seen.get("delivery"),
                    "status": "SENT",
                    "receipt_only": {"$ne": True},
                },
                {"_id": 1},
            )
        ):
            return "请先发送 /permissions 查看当前项目的权限。"
        if seen.get("revision") != view.revision:
            return STALE
        change = _change(view, args)
        if isinstance(change, str):
            return change
        try:
            view = ctl.permissions(project, change)
        except RevisionChanged:
            return STALE
        except ResourceBusy:
            return "项目权限正在使用，请在浏览器、桌面会话或接管结束后重试。"
        except EmergencyStop:
            return "控制器已停止或正在维护，暂时无法保存权限。"
    _ = ctl.db.bot_preferences.update_one(
        {"_id": pref_id},
        {
            "$set": {
                "permission_view": {
                    "project": project,
                    "revision": view.revision,
                    "delivery": delivery,
                }
            }
        },
        upsert=True,
    )
    return _summary(project, view, edited=bool(args))
