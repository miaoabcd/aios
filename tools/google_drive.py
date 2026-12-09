"""Bind an AIOS project to a personal Google Drive folder from the controller terminal."""

import argparse
import base64
import hashlib
import os
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError
from typing_extensions import override

from core.control import private_file
from core.controller_config import Config
from core.documents import Document, document, load_document, string_field
from core.emergency import writer_session
from core.google_drive import (
    SCOPE,
    TOKEN,
    Drive,
    DriveError,
    DriveProject,
    OAuthGrant,
    checked,
)
from core.team_policy import digest
from core.vault_keys import VaultKeys, vault_directory


class Arguments(argparse.Namespace):
    project: str = ""
    workspace: Path | None = None
    action: str = ""
    client_file: Path = Path()
    port: int = 8765
    key_version: int = 1
    folder_name: str = "AIOS 交付"
    from_project: str = ""
    date_timezone: str | None = None


def authorize(client_id: str, port: int) -> tuple[str, str, str]:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    result: list[str] = []

    class Callback(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            target = urlsplit(self.path)
            query = parse_qs(target.query)
            if target.path != "/callback" or query.get("state") != [state]:
                self.send_error(400)
                return
            code = query.get("code", [""])
            result.append(code[0] if len(code) == 1 and "error" not in query else "")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            _ = self.wfile.write(
                b"Return to the AIOS terminal for the connection result."
            )

    with HTTPServer(("127.0.0.1", port), Callback) as server:
        server.timeout = 1
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        params = {
            "client_id": client_id,
            "redirect_uri": redirect,
            "scope": SCOPE,
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        print(
            "Open this URL in your own browser to authorize Google Drive delivery:\n"
            + "https://accounts.google.com/o/oauth2/v2/auth?"
            + urlencode(params),
            flush=True,
        )
        end = time.monotonic() + 600
        while not result and time.monotonic() < end:
            server.handle_request()
    if not result or not result[0]:
        raise DriveError("Google Drive authorization expired or was cancelled")
    return result[0], redirect, verifier


def project_for(db: Database[Document], args: Arguments) -> DriveProject:
    config = Config.model_validate_json(
        Path(os.environ["AIOS_CONTROL_CONFIG"]).read_bytes()
    )
    paths = {
        Path(string_field(document(row["binding"]), "project")).resolve()
        for row in db.control_projects.find(
            {"name": args.project}, {"binding.project": 1}
        )
    }
    if configured := config.projects.get(args.project):
        paths.add(configured.project.resolve())
    if args.workspace:
        paths &= {args.workspace.resolve(strict=True)}
    if len(paths) != 1:
        raise ValueError(
            "Select a registered project; use --workspace to distinguish projects with the same name"
        )
    return DriveProject(db, args.project, paths.pop())


def connect_from(source: DriveProject, target: DriveProject, client: httpx.Client, args: Arguments) -> None:
    if source.key == target.key:
        raise DriveError("Select a different enrolled source project")
    with source.lock():
        binding = source.binding()
        if binding is None:
            raise DriveError("The selected source project has no Drive binding")
        grant = OAuthGrant.model_validate_json(source.vault(binding.connection).for_handler().get_secret_value())
    drive = Drive(client, grant.access(client))
    owner = drive.owner_id()
    root = source.db.drive_folders.find_one({"_id": owner, "created": True})
    if root is None:
        raise DriveError("No fixed delivery root for this Google account")
    parent = string_field(root, "folder")
    _ = drive.folder_name(parent)
    if binding.folder != parent and source.db.drive_folders.find_one(
        {"_id": "project:" + digest([owner, source.key]), "folder": binding.folder, "created": True}, {"_id": 1}
    ) is None:
        raise DriveError("Source binding does not belong to this fixed delivery root")
    _ = target.connect_fixed(drive, grant, args.key_version, string_field(root, "name"), date_timezone=args.date_timezone)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--project", required=True)
    _ = parser.add_argument("--workspace", type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    connect = commands.add_parser("connect")
    grant_source = connect.add_mutually_exclusive_group(required=True)
    _ = grant_source.add_argument("--client-file", type=Path)
    _ = grant_source.add_argument("--from-project", help="Reuse this enrolled project's Google account and fixed root")
    _ = connect.add_argument("--date-timezone", help="Archive new deliveries by date using this IANA time zone")
    _ = connect.add_argument("--port", type=int, default=8765)
    _ = connect.add_argument("--key-version", type=int, default=1)
    _ = connect.add_argument(
        "--folder-name",
        default=Arguments.folder_name,
        help="Name for the shared delivery folder on first connection (default: %(default)s)",
    )
    _ = commands.add_parser("status")
    _ = commands.add_parser("disconnect")
    args = parser.parse_args(namespace=Arguments())
    try:
        if args.date_timezone is not None:
            _ = ZoneInfo(args.date_timezone)
        with (
            writer_session(),
            MongoClient[Document](
                os.environ["AIOS_MONGO_URI"],
                journal=True,
                serverSelectionTimeoutMS=5000,
            ) as mongo,
        ):
            project = project_for(mongo.get_default_database(), args)
            if args.action == "disconnect":
                project.disconnect()
            elif args.action == "connect" and args.from_project:
                with httpx.Client(timeout=30) as client:
                    connect_from(project_for(mongo.get_default_database(), Arguments(project=args.from_project)), project, client, args)
            elif args.action == "connect":
                installed = document(
                    load_document(private_file(args.client_file.absolute()))[
                        "installed"
                    ]
                )
                client_id = string_field(installed, "client_id")
                secret = string_field(installed, "client_secret")
                keys = VaultKeys(vault_directory())
                try:
                    _ = keys.cipher(args.key_version)
                except FileNotFoundError:
                    try:
                        keys.create(args.key_version)
                    except FileExistsError:
                        _ = keys.cipher(args.key_version)
                code, redirect, verifier = authorize(client_id, args.port)
                with httpx.Client(timeout=30) as client:
                    response = checked(
                        client.post(
                            TOKEN,
                            data={
                                "client_id": client_id,
                                "client_secret": secret,
                                "code": code,
                                "code_verifier": verifier,
                                "redirect_uri": redirect,
                                "grant_type": "authorization_code",
                            },
                        )
                    )
                    data = load_document(response.content)
                    if data.get("scope") != SCOPE:
                        raise DriveError("Expected only the Google Drive file scope")
                    drive = Drive(client, string_field(data, "access_token"))
                    grant = OAuthGrant(
                        client_id=client_id,
                        client_secret=secret,
                        refresh_token=string_field(data, "refresh_token"),
                    )
                    _ = project.connect_fixed(
                        drive, grant, args.key_version, args.folder_name, date_timezone=args.date_timezone
                    )
            binding = project.binding()
            print(
                "https://drive.google.com/drive/folders/" + binding.folder
                if binding
                else "Google Drive delivery disabled"
            )
    except DriveError as exc:
        parser.exit(1, f"{exc}\n")
    except ZoneInfoNotFoundError:
        parser.exit(1, "Unknown IANA time zone\n")
    except (KeyError, OSError, TypeError, ValueError, httpx.HTTPError, PyMongoError):
        parser.exit(
            1,
            "Drive setup failed. Check the controller environment, project, private desktop OAuth JSON and Google connection.\n",
        )


if __name__ == "__main__":
    main()
