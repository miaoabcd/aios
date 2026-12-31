"""Project membership, supported installation sources and worker-visible packages."""

import hashlib
import io
import json
import os
import shutil
import zipfile
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import application
from core.control import Access, Control, Identity
from core.documents import Document, load_document
from core.project_products import ProjectProduct
from core.project_skills import (
    MAX_PACKAGE,
    Package,
    ProjectSkills,
    SkillError,
    active_skills,
)
from core.project_workers import ProjectWorkers
from core.team_policy import TeamRequest
from tests.control_runtime import ManagementFixture, platform
from tests.team_runtime import CollaborationFixture
from tools.skill_sources import github_package
from tools.telegram_bot import Bot, Gateway
from workflows.collaboration import Collaboration

GUIDE = b"---\nname: report-style\ndescription: Style reports\n---\nUse the project template.\n"


def archive(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for name, body in files.items():
            out.writestr(name, body)
    return buf.getvalue()


class PackageTests(TestCase):
    def test_validation_and_immutable_github_folder(self):
        with self.assertRaises(SkillError):
            _ = Package.read(
                GUIDE.replace(b"report-style", b"safety-policy"), archive=False
            )
        for name in (
            "../outside",
            "/outside",
            "dir/../bad",
            "sub\\name",
            "SKILL.md/child",
        ):
            with self.subTest(name=name), self.assertRaises(SkillError):
                _ = Package.read(archive({"SKILL.md": GUIDE, name: b"x"}), archive=True)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as out:
            out.writestr("SKILL.md", GUIDE)
            script = zipfile.ZipInfo("scripts/render")
            script.external_attr = 0o100755 << 16
            out.writestr(script, b"#!/bin/sh\nexit 0\n")
        self.assertEqual(
            Package.read(buf.getvalue(), archive=True).executables, {"scripts/render"}
        )
        sha = "a" * 40
        tree = {
            "truncated": False,
            "tree": [
                {
                    "path": "SKILL.md",
                    "type": "blob",
                    "mode": "100644",
                    "size": len(GUIDE),
                }
            ],
        }
        with patch(
            "tools.skill_sources.download",
            side_effect=[sha.encode(), json.dumps(tree).encode(), GUIDE],
        ) as fetch:
            package = github_package(
                "https://github.com/example/research/blob/main/skills/reports/SKILL.md"
            )
            self.assertIn(sha, package.source)
            self.assertEqual(package.files, {"SKILL.md": GUIDE})
            self.assertIn(sha + ":skills/reports", str(fetch.call_args_list[1]))
            self.assertIn(
                "raw.githubusercontent.com/example/research/" + sha,
                str(fetch.call_args_list[2]),
            )
        with (
            patch("tools.skill_sources.download") as fetch,
            self.assertRaises(SkillError),
        ):
            try:
                _ = github_package("https://example.com/unknown/skill")
            finally:
                fetch.assert_not_called()


class SkillControlTests(ManagementFixture):
    def test_members_install_share_revoke_and_remove(self):
        admin = self.control()
        user = Identity(principal="skill-reader", projects=frozenset({"p"}))
        peer = Identity(principal="skill-peer", projects=frozenset({"p"}))
        outsider = Identity(principal="skill-outsider")
        service = Identity(
            principal="skill-service", projects=frozenset({"p"}), service=True
        )
        roles = [user, peer, outsider, service, admin.actor]
        access = Access(
            tokens={
                hashlib.sha256((i.principal * 8).encode()).hexdigest(): i for i in roles
            },
            telegram={"672": user, "673": outsider},
            bot_id=9672,
        )
        self.addCleanup(
            lambda: self.db.project_assignments.delete_many(
                {"principal": user.principal}
            )
        )
        route = "/projects/p/skills"

        def headers(i: Identity) -> dict[str, str]:
            return {"Authorization": "Bearer " + i.principal * 8}

        with (
            TestClient(application(self.db, admin.cfg, admin.policy, access)) as client,
            platform() as (origin, _, replies),
        ):
            for denied in (service, outsider):
                self.assertEqual(
                    client.post(
                        route + "/upload?kind=markdown",
                        headers=headers(denied),
                        content=GUIDE,
                    ).status_code,
                    403,
                )
                with patch("api.main.github_package") as fetch:
                    self.assertEqual(
                        client.post(
                            route + "/github",
                            headers=headers(denied),
                            json={"url": "https://github.com/org/repo"},
                        ).status_code,
                        403,
                    )
                    fetch.assert_not_called()
            url = route + "/upload?kind=markdown"
            response = client.post(url, headers=headers(user), content=GUIDE)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                load_document(response.content)["installed_by"], user.principal
            )
            self.assertEqual(
                client.post(url, headers=headers(peer), content=GUIDE).content,
                response.content,
            )
            self.assertEqual(
                client.post(
                    url, headers=headers(peer), content=GUIDE + b"changed"
                ).status_code,
                422,
            )
            self.assertEqual(
                client.delete(
                    route + "/report-style", headers=headers(peer)
                ).status_code,
                403,
            )
            self.assertIn("report-style", client.get(route, headers=headers(peer)).text)
            bot = Bot("fixture", origin)
            gateway = Gateway(self.db, admin.cfg, admin.policy, access, bot)

            def send(chat: int, number: int, fields: Document):
                gateway.message(
                    {
                        "message": {
                            "chat": {"id": chat, "type": "private"},
                            "from": {"id": chat, "is_bot": False},
                            "message_id": number,
                            **fields,
                        }
                    }
                )

            send(672, 1, {"text": "/skills"})
            self.assertIn("report-style", str(replies[-1]["text"]))
            send(673, 1, {"text": "/skills"})
            self.assertIn("browser-use", str(replies[-1]["text"]))
            self.assertIn("当前没有已分配的项目", str(replies[-1]["text"]))
            self.assertNotIn("report-style", str(replies[-1]["text"]))
            send(672, 2, {"text": "/skill_remove report-style"})
            self.assertNotIn(
                "report-style", client.get(route, headers=headers(peer)).text
            )
            send(672, 3, {"text": "/skills"})
            self.assertIn("项目技能：暂无", str(replies[-1]["text"]))
            upload: Document = {
                "document": {"file_id": "fixture", "file_name": "SKILL.md"},
                "caption": "/skill_install",
            }
            bot_call = bot.call

            def file_info(method: str, fields: Document) -> object:
                if method == "getFile":
                    self.assertEqual(fields, {"file_id": "fixture"})
                    return {"file_path": "documents/file_7.md"}
                return bot_call(method, fields)

            with (
                patch.object(bot, "call", side_effect=file_info),
                patch("tools.telegram_bot.download", return_value=GUIDE) as fetch,
            ):
                send(673, 3, upload)
                fetch.assert_not_called()
                send(672, 4, upload)
                fetch.assert_not_called()
                self.assertTrue(gateway.install_next())
                gateway.refresh()
                fetch.assert_called_once_with(
                    origin + "/file/botfixture/documents/file_7.md", MAX_PACKAGE
                )
            with patch(
                "api.main.github_package",
                return_value=Package.read(GUIDE, archive=False),
            ):
                self.assertEqual(
                    client.post(
                        route + "/github",
                        headers=headers(user),
                        json={"url": "https://github.com/org/repo"},
                    ).status_code,
                    200,
                )
            _ = admin.assign("p", user.principal, False, access)
            # Redeliver the pending response to the original /skills after revocation.
            _ = self.db.bot_deliveries.delete_one({"_id": "9672/9672/672/1"})
            send(672, 1, {"text": "/skills"})
            self.assertIn("当前没有已分配的项目", str(replies[-1]["text"]))
            self.assertNotIn("report-style", str(replies[-1]["text"]))
            self.assertEqual(client.get(route, headers=headers(user)).status_code, 403)
            self.assertEqual(
                client.delete(
                    route + "/report-style", headers=headers(user)
                ).status_code,
                403,
            )
            self.assertEqual(
                client.delete(
                    route + "/report-style", headers=headers(admin.actor)
                ).status_code,
                200,
            )


class WorkerSkillTests(CollaborationFixture):
    def test_required_stage_version_checks_the_mounted_bytes(self):
        library = ProjectSkills("p", self.root / "src", self.root / "artifacts")
        package = Package.read(GUIDE, archive=False)
        pins = {package.name:package.checksum()}
        with self.assertRaises(SkillError), library.activate(list(pins), required=pins):
            self.fail("mandatory package was missing")
        _ = library.install(package, "operator")
        with library.activate(list(pins), required=pins):
            snapshot = active_skills.get()
            assert snapshot
            self.assertEqual(snapshot.checksums, pins)
        with self.assertRaises(SkillError), library.activate(list(pins), required={package.name:"0" * 64}):
            self.fail("wrong version")
        with self.assertRaises(ValueError):
            _ = ProjectProduct.model_validate({"names":["test"], "instructions":"write", "files":["report.md"],
                                                "required_stage_skills":[{"skill":package.name, "sha256":package.checksum()}]})


    def test_pin_stays_with_intake_and_resume_uses_original_version(self):
        from workflows.scheduling import Scheduler

        cfg = self.cfg
        ctx = cfg.context("p", "pin-restore")
        team = Collaboration(self.db, ctx, self.policy())
        library = ProjectSkills("p", ctx.project, ctx.artifact_root)
        package = Package.read(GUIDE, archive=False)
        product = ProjectProduct.model_validate({
            "names":["source pack"], "instructions":"Research only.", "files":["sources.md"],
            "stage_skills":{"researcher":[package.name]},
            "required_stage_skills":[{"skill":package.name,"sha256":package.checksum()}],
        })
        _ = self.db.project_briefs.insert_one({"_id": ProjectWorkers.key("p",ctx.project),
                                               "products":[product.model_dump(mode="json")]})
        req = team.intent(TeamRequest(objective="prepare a source pack", deliverable_kind="files",mode="single",
                                     single_role="researcher", assignments={"researcher":"codex"}))
        self.assertEqual(team.registry.probe("codex", "researcher", self.root / "probe")["health"],"ready")
        _ = team.submit(req,{})
        self.assertEqual(self.dispatch(team), "paused")
        self.assertIn("skill_error",team.status())
        _ = library.install(package,"operator")
        self.assertEqual(Scheduler(self.db,capacity=self.capacity).control(team.ctx, "resume"),"queued")
        self.assertEqual(self.dispatch(team), "completed")
        self.assertEqual(team.proof("researcher-1")["project_skill_versions"], {package.name:package.checksum()})

    def test_bound_worker_reads_only_its_project_skill(self):
        cfg = self.cfg
        policy = self.policy()
        ctx = cfg.context("p", "with-skill")
        actor = Identity(principal=ctx.principal_id, projects=frozenset({"p"}))
        ctl = Control(self.db, cfg, policy, actor)
        package = Package.read(
            archive(
                {
                    "report-style/SKILL.md": GUIDE,
                    "report-style/references/table.txt": b"Table-837",
                }
            ),
            archive=True,
        )
        with patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "skill-state")}):
            _ = ctl.install_skill("p", package)
        other = ProjectSkills("p", self.root / "other-workspace", ctx.artifact_root)
        with ctl.skill_library("p").activate(), other.activate():
            self.assertIsNone(active_skills.get())
        # A real isolated worker process inspects both its prompt and read-only mount.
        native = self.root / "bin/codex"
        fixture = native.read_text()
        inspect = """answer["text"] = "unassigned"
    if "project_skills" in material:
        guide = material["project_skills"]["report-style"]
        asset = pathlib.Path(guide["directory"]) / "references/table.txt"
        assert not os.access(asset, os.W_OK)
        assert guide["references"]["references/table.txt"] == asset.read_text()
        assert "Use the project template." in guide["instructions"]
        answer["text"] = asset.read_text()
    else:
        assert not pathlib.Path("/opt/project-skills").exists()
    answer=json.dumps(answer)"""
        _ = native.write_text(
            fixture.replace("    answer=json.dumps(answer)", "    " + inspect)
        )
        team = Collaboration(self.db, ctx, policy)
        self.assertEqual(
            team.registry.probe("codex", "researcher", self.root / "probe")["health"],
            "ready",
        )
        request = TeamRequest(
            objective="Describe the template",
            mode="single",
            single_role="researcher",
            assignments={"researcher": "codex"},
        )
        _ = team.submit(request, {})
        self.assertEqual(self.dispatch(team), "completed")
        self.assertEqual(team.proof("researcher-1")["text"], "Table-837")
        self.assertEqual(team.proof("researcher-1")["project_skill_versions"], {package.name:package.checksum()})
        product = ProjectProduct(names=("source pack",), instructions="Research only.", files=("sources.md",), stage_skills={})
        _ = self.db.project_briefs.insert_one({"_id": ProjectWorkers.key("p", ctx.project),
                                               "products": [product.model_dump(mode="json")]})
        source_team = Collaboration(self.db, cfg.context("p", "research-only"), policy)
        source_request = source_team.intent(request.model_copy(update={"objective": "prepare a source pack", "deliverable_kind": "files"}))
        _ = source_team.submit(source_request, {})
        self.assertEqual(self.dispatch(source_team), "completed")
        self.assertEqual(source_team.proof("researcher-1")["text"], "unassigned")
        second_workspace = self.root / "other-workspace"
        _ = shutil.copytree(ctx.project, second_workspace)
        separate = Collaboration(
            self.db,
            ctx.model_copy(
                update={"project": second_workspace, "request_id": "isolated-workspace"}
            ),
            policy,
        )
        _ = separate.submit(request, {})
        self.assertEqual(self.dispatch(separate), "completed")
        self.assertEqual(separate.proof("researcher-1")["text"], "unassigned")
        with patch.dict(os.environ, {"AIOS_STATE_DIR": str(self.root / "skill-state")}):
            ctl.remove_skill("p", "report-style")
        fresh = Collaboration(self.db, cfg.context("p", "after-remove"), policy)
        _ = fresh.submit(request, {})
        self.assertEqual(self.dispatch(fresh), "completed")
        self.assertEqual(fresh.proof("researcher-1")["text"], "unassigned")
