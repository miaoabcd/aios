"""Administer local account credentials from the trusted controller terminal."""

import argparse
import getpass
import json
import os
import sys
import warnings
from pathlib import Path

from pydantic import SecretStr, ValidationError
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from core.controller_config import Config
from core.credential_vault import CredentialVault
from core.documents import Document
from core.vault_keys import VaultKeys, vault_directory


class Arguments(argparse.Namespace):
    command: str = ""
    version: int = 0
    config: Path = Path()
    project: str = ""
    account: str = ""
    reference: str = ""


def execute(args: Arguments) -> Document:
    keys = VaultKeys(vault_directory())
    if args.command == "init-key":
        keys.create(args.version)
        return {"key_version": args.version, "created": True}
    cfg = Config.model_validate_json(args.config.read_bytes())
    binding = cfg.projects.get(args.project)
    if binding is None or binding.project_id != args.project:
        raise ValueError("Unknown project")
    uri = os.environ.get("AIOS_MONGO_URI")
    if not uri:
        raise ValueError("Set AIOS_MONGO_URI")
    with MongoClient[Document](
        uri, w=1, journal=True, serverSelectionTimeoutMS=5000
    ) as client:
        vault = CredentialVault(
            client.get_default_database(),
            keys,
            cfg.principal_id,
            binding.project_id,
            args.account,
            args.reference,
        )
        if args.command == "status":
            return vault.status()
        if args.command == "verify":
            _ = vault.for_handler()
            return {"credential_ref": args.reference, "verified": True}
        if args.command == "revoke":
            return vault.revoke()
        if args.command == "rotate":
            return vault.rotate(args.version)
        if args.command == "store":
            if not sys.stdin.isatty():
                raise ValueError("Credential entry requires an interactive terminal")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                secret = SecretStr(getpass.getpass("Credential (hidden): "))
            return vault.store(secret, args.version)
        raise ValueError("Unknown vault operation")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("init-key").add_argument("version", type=int)
    for name in ("store", "status", "verify", "rotate", "revoke"):
        cmd = commands.add_parser(name)
        _ = cmd.add_argument("--config", required=True, type=Path)
        _ = cmd.add_argument("--project", required=True)
        _ = cmd.add_argument("--account", required=True)
        _ = cmd.add_argument("--reference", required=True)
        if name in ("store", "rotate"):
            _ = cmd.add_argument("--version", required=True, type=int)
    args = parser.parse_args(namespace=Arguments())
    try:
        print(json.dumps(execute(args), ensure_ascii=False))
    except FileExistsError:
        parser.exit(1, "Key version already exists\n")
    except ValidationError:
        parser.exit(1, "Invalid controller configuration\n")
    except PyMongoError:
        parser.exit(1, "Credential database unavailable\n")
    except (getpass.GetPassWarning, EOFError, OSError):
        parser.exit(1, "Cannot access the controller file or secure terminal\n")
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    from core.emergency import writer_session

    with writer_session():
        main()
