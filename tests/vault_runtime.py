"""Local vault acceptance with synthetic secrets, authenticated MongoDB and a native Worker mount."""

import json
import os
import pty
import secrets
import select
import shutil
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import quote

from pydantic import SecretStr
from pymongo import MongoClient
from pymongo.errors import ServerSelectionTimeoutError

from core.credential_vault import CredentialVault
from core.documents import Document, load_document
from core.team_policy import Agent
from core.vault_keys import VaultKeys
from tests.mongo_recovery import DB, AuthenticatedMongoTestCase
from workers.native_runtime import native_runtime


class VaultTests(AuthenticatedMongoTestCase):
    @property
    def keys(self) -> VaultKeys:
        return VaultKeys(self.root / "controller" / ".config" / "aios" / "vault")

    def vault(self, account: str = "A", ref: str = "token") -> CredentialVault:
        return CredentialVault(
            self.db, self.keys, "local-admin", self.root.name, account, ref
        )

    def uri_with_auth(self) -> str:
        return (
            "mongodb://controller:"
            + quote(self.password, safe="")
            + "@"
            + self.uri.removeprefix("mongodb://")
            + DB
            + "?authSource="
            + DB
        )

    def test_account_binding_tamper_rotation_and_revocation(self):
        self.keys.create(1)
        self.keys.create(2)
        a, b = self.vault(), self.vault("B")
        secret = SecretStr(secrets.token_urlsafe(24))
        _ = a.store(secret, 1)
        _ = b.store(SecretStr("B fixture"), 1)
        row = self.db.credentials.find_one(a.scope)
        assert row is not None
        self.assertNotIn(secret.get_secret_value(), repr(row))
        self.assertNotIn("encrypted_payload", a.status())
        with self.assertRaises(ValueError):
            _ = a.store(SecretStr("replacement"), 2)
        for principal, project in (("other", self.root.name), ("local-admin", "other")):
            other = CredentialVault(
                self.db, self.keys, principal, project, "A", "token"
            )
            with self.assertRaises(ValueError):
                _ = other.for_handler()
        _ = self.db.credentials.update_one(
            b.scope, {"$set": {"encrypted_payload": row["encrypted_payload"]}}
        )
        with self.assertRaisesRegex(ValueError, "binding"):
            _ = b.for_handler()
        rotated = a.rotate(2)
        self.assertEqual(a.rotate(2), rotated)
        self.assertEqual(rotated["revision"], 2)
        self.assertEqual(a.for_handler(), secret)
        with self.assertRaises(ValueError):
            _ = a.rotate(1)
        # An old ciphertext from the same account cannot be substituted at a new revision.
        _ = self.db.credentials.update_one(
            a.scope, {"$set": {"encrypted_payload": row["encrypted_payload"]}}
        )
        with self.assertRaises(ValueError):
            _ = a.for_handler()
        revoked = a.revoke()
        self.assertEqual(a.revoke(), revoked)
        self.assertEqual(revoked["status"], "REVOKED")
        self.assertIsNone(
            self.db.credentials.find_one(
                {**a.scope, "encrypted_payload": {"$exists": True}}
            )
        )
        with self.assertRaises(ValueError):
            _ = a.for_handler()
        with self.assertRaises(ValueError):
            _ = a.store(secret, 2)

    def test_unavailable_database_refuses_credentials(self):
        self.keys.create(1)
        _ = self.vault().store(SecretStr("fixture-only"), 1)
        socket = quote(str(self.root / "unavailable.sock"), safe="")
        with MongoClient[Document](
            "mongodb://" + socket + "/", serverSelectionTimeoutMS=200
        ) as offline:
            vault = CredentialVault(
                offline[DB], self.keys, "local-admin", self.root.name, "A", "token"
            )
            with self.assertRaises(ServerSelectionTimeoutError):
                _ = vault.for_handler()
            with self.assertRaises(ServerSelectionTimeoutError):
                _ = vault.store(SecretStr("fixture-only"), 1)

    def test_key_creation_permissions_and_rotation_race(self):
        with ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(self.keys.create, 1) for _ in range(2)]
        self.assertCountEqual(
            [type(call.exception()) for call in attempts], [type(None), FileExistsError]
        )
        self.keys.create(2)
        key = self.keys.root / "v1.key"
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.keys.root.stat().st_mode), 0o700)
        token = SecretStr("test-only")
        a = self.vault()
        _ = a.store(token, 1)
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            _ = a.for_handler()
        key.chmod(0o600)
        with self.assertRaises(FileNotFoundError):
            _ = a.rotate(3)
        self.assertEqual(a.for_handler(), token)
        with ThreadPoolExecutor(2) as pool:
            rotate = pool.submit(a.rotate, 2)
            revoke = pool.submit(a.revoke)
        self.assertEqual(revoke.result()["status"], "REVOKED")
        self.assertIsInstance(rotate.exception(), (type(None), ValueError))
        self.assertEqual(a.status()["status"], "REVOKED")
        with self.assertRaises(ValueError):
            _ = a.for_handler()

    def test_restore_from_mongo_dump_and_separate_key_backup(self):
        self.keys.create(1)
        a = self.vault()
        secret = SecretStr(secrets.token_urlsafe(32))
        _ = a.store(secret, 1)
        cfg = self.root / "db.yaml"
        cfg.touch(mode=0o600)
        _ = cfg.write_text(json.dumps({"uri": self.uri_with_auth()}))
        archive = self.root / "credentials.archive"
        archive_flag = "--archive=" + str(archive)
        dump = subprocess.run(
            [
                "mongodump",
                "--config",
                str(cfg),
                "--db",
                DB,
                "--collection",
                "credentials",
                "--query",
                json.dumps({"_id": a.scope["_id"]}),
                archive_flag,
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(dump.returncode, 0)
        self.assertNotIn(secret.get_secret_value().encode(), archive.read_bytes())
        key = self.keys.root / "v1.key"
        backup = self.root / "offline"
        backup.mkdir(mode=0o700)
        _ = shutil.copy2(key, backup / key.name)
        key.unlink()
        _ = self.db.credentials.delete_one(a.scope)
        restore = subprocess.run(
            [
                "mongorestore",
                "--config",
                str(cfg),
                "--nsInclude",
                DB + ".credentials",
                archive_flag,
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(restore.returncode, 0)
        self.assertEqual(a.status()["status"], "ACTIVE")
        with self.assertRaises(FileNotFoundError):
            _ = a.for_handler()
        _ = shutil.copy2(backup / key.name, key)
        self.assertEqual(self.vault().for_handler(), secret)

    def test_trusted_cli_hidden_entry_and_restart(self):
        self.keys.create(1)
        cfg = self.root / "config.json"
        project = self.root.name
        _ = cfg.write_text(
            json.dumps(
                {
                    "principal_id": "local-admin",
                    "workers": {},
                    "projects": {
                        project: {
                            "project_id": project,
                            "project": str(self.root / "project"),
                            "worker_path": "/usr/bin",
                            "artifact_root": str(self.root / "artifacts"),
                        }
                    },
                }
            )
        )
        prefix = [sys.executable, "-B", "-m", "tools.vault"]
        flags = [
            "--config",
            str(cfg),
            "--project",
            project,
            "--account",
            "A",
            "--reference",
            "token",
        ]
        env = {
            **os.environ,
            "HOME": str(self.root / "controller"),
            "AIOS_MONGO_URI": self.uri_with_auth(),
        }
        cmd = [*prefix, "store", *flags, "--version", "1"]
        secret = secrets.token_urlsafe(32).encode()
        via_pipe = subprocess.run(
            cmd, input=secret, env=env, capture_output=True, timeout=15, check=False
        )
        self.assertNotEqual(via_pipe.returncode, 0)
        self.assertNotIn(secret, via_pipe.stderr)
        master, slave = pty.openpty()
        try:
            with subprocess.Popen(
                cmd,
                env=env,
                stdin=slave,
                stderr=slave,
                stdout=subprocess.PIPE,
                start_new_session=True,
            ) as proc:
                try:
                    self.assertTrue(select.select([master], [], [], 15)[0])
                    prompt = os.read(master, 1024)
                    self.assertIn(b"hidden", prompt)
                    _ = os.write(master, secret + b"\n")
                    out, _ = proc.communicate(timeout=15)
                    terminal = (
                        os.read(master, 4096)
                        if select.select([master], [], [], 0)[0]
                        else b""
                    )
                    self.assertNotIn(secret, terminal + out)
                    self.assertEqual(proc.returncode, 0)
                    self.assertEqual(load_document(out)["status"], "ACTIVE")
                finally:
                    proc.kill()
        finally:
            os.close(slave)
            os.close(master)
        restarted = subprocess.run(
            [*prefix, "verify", *flags],
            env=env,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertEqual(
            load_document(restarted.stdout),
            {"credential_ref": "token", "verified": True},
        )
        self.assertEqual(self.vault().for_handler().get_secret_value().encode(), secret)

    def test_native_worker_cannot_read_vault_or_controller_database(self):
        self.keys.create(1)
        worker = self.root / "worker"
        workspace = self.root / "job"
        worker.mkdir()
        workspace.mkdir()
        bindir = self.root / "bin"
        bindir.mkdir()
        exe = bindir / "codex"
        key = self.keys.root / "v1.key"
        _ = exe.write_text(
            "#!/usr/bin/python3\nimport os,pathlib\n"
            + f"assert not pathlib.Path({str(key)!r}).exists()\n"
            + "assert 'AIOS_MONGO_URI' not in os.environ\nprint('isolated')\n"
        )
        exe.chmod(0o700)
        agent = Agent.model_validate(
            {"engine": "codex", "roles": ["researcher"], "home": worker}
        )
        with patch.dict(
            os.environ,
            {
                "HOME": str(self.root / "controller"),
                "AIOS_MONGO_URI": self.uri_with_auth(),
            },
        ):
            with native_runtime(agent, workspace, str(bindir), None, 10) as (
                wrap,
                _tools,
            ):
                probe = subprocess.run(
                    wrap(["codex"]), capture_output=True, timeout=15, check=False
                )
                self.assertEqual(probe.returncode, 0, probe.stderr)
                self.assertEqual(probe.stdout.strip(), b"isolated")
            with (
                self.assertRaisesRegex(ValueError, "overlaps"),
                native_runtime(agent, self.keys.root.parent, str(bindir), None, 10),
            ):
                self.fail("Overlapping workspace accepted")
