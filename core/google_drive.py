"""Google Drive v3 binary delivery and project-scoped OAuth credentials."""

import json
import mimetypes
import os
import re
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from typing import final
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, SecretStr, TypeAdapter
from pymongo.database import Database

from core.credential_vault import CredentialVault
from core.documents import (
    Document,
    document,
    is_string_list,
    load_document,
    string_field,
)
from core.emergency import check_running, private_state_dir
from core.locks import locked
from core.team_policy import PolicyModel, digest, safe_name
from core.vault_keys import VaultKeys, vault_directory

API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
TOKEN = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/drive.file"
FOLDER = "application/vnd.google-apps.folder"
FIELDS = "id,name,parents,sha256Checksum,trashed"
WAITING_FOR_DRIVE = ("needs_authorization", "needs_permission")
UNFINISHED_DELIVERIES = ("pending", "retry", *WAITING_FOR_DRIVE)
# Earlier Workers marked a 401 from the files API as terminal.
LEGACY_DRIVE_401 = {"drive_delivery.state": "blocked", "drive_delivery.error": "Google returned HTTP 401"}


# A rejection can be archived only under the editorial product policy frozen at intake.
REJECTED_ARCHIVE = {
    "mode": "editorial",
    "queue.outcome": "changes_required",
    "drive_delivery.archive_rejected": True,
}


class DriveError(ValueError):
    """Safe to display. Never include a token, upload URL or provider response body."""

    def __init__(self, message: str, *, retry: bool = False):
        super().__init__(message)
        self.retry: bool = retry


class AuthorizationExpired(DriveError):
    pass


class DrivePermissionDenied(DriveError):
    pass


def drive_id(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", value):
        raise DriveError("Invalid Google Drive file ID")
    return value


def checked(reply: httpx.Response) -> httpx.Response:
    if reply.is_success:
        return reply
    code = reply.status_code
    if code == 401:
        raise AuthorizationExpired("Google returned HTTP 401. Reconnect this project to the same Drive folder")
    retry = code in (408, 429) or 500 <= code < 600
    if code == 403:
        # Read machine reasons only. Provider text can contain private file or account details.
        try:
            error = document(load_document(reply.content)["error"])
            entries = TypeAdapter(list[Document]).validate_python(error["errors"])
            reasons = {string_field(entry, "reason") for entry in entries}
        except (KeyError, TypeError, ValueError):
            reasons = set[str]()
        if "insufficientFilePermissions" in reasons:
            raise DrivePermissionDenied("Google returned HTTP 403. Restore write access and reconnect the project folder")
        retry = bool(reasons) and reasons <= {"rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded"}
    raise DriveError(f"Google returned HTTP {code}", retry=retry)


class OAuthGrant(PolicyModel):
    client_id: str
    client_secret: str = Field(repr=False)
    refresh_token: str = Field(repr=False)

    def access(self, client: httpx.Client) -> str:
        reply = client.post(
            TOKEN, data={**self.model_dump(), "grant_type": "refresh_token"}
        )
        if reply.status_code in (400, 401):
            raise AuthorizationExpired(
                "Reconnect this project to the same Drive folder"
            )
        _ = checked(reply)
        return string_field(load_document(reply.content), "access_token")


class FolderBinding(PolicyModel):
    connection: str
    folder: str


def delivery_access(principal: str, project: str, *, shared: bool, wait: bool = True):
    return locked(private_state_dir() / ("drive-access-" + digest([principal, project]) + ".lock"), shared=shared, wait=wait)


@final
class DriveProject:
    def __init__(self, db: Database[Document], project: str, workspace: Path):
        self.db = db
        self.project = safe_name(project)
        self.key = digest([project, str(workspace.resolve())])

    def binding(self) -> FolderBinding | None:
        row = self.db.drive_projects.find_one(
            {"_id": self.key}, {"_id": 0, "connection": 1, "folder": 1}
        )
        return FolderBinding.model_validate(row) if row else None

    def pending_delivery(self, scope: Document) -> Document | None:
        row = self.db.drive_projects.find_one({"_id": self.key}, {"connection": 1, "folder": 1, "date_timezone": 1})
        if row is None:
            return None
        binding = FolderBinding(connection=string_field(row, "connection"), folder=string_field(row, "folder"))
        delivery: Document = {"binding": binding.model_dump(), "state": "pending", "next": 0}
        intake = self.db.team_requests.find_one(scope, {"schedule_day": 1, "received_at": 1, "separate_longform_folder": 1, "delivery_parent": 1, "delivery_subfolder": 1, "source_index_name": 1, "workspace_copy": 1}) or {}
        if intake.get("workspace_copy") is True:
            delivery["workspace_copy"] = True
        for field in ("delivery_parent", "delivery_subfolder", "source_index_name"):
            if field in intake:
                delivery[field] = intake[field]
        if "date_timezone" in row:
            if "schedule_day" in intake:
                day = date.fromisoformat(string_field(intake, "schedule_day"))
            else:
                stamp = float(str(intake.get("received_at", time.time())))
                day = datetime.fromtimestamp(stamp, ZoneInfo(string_field(row, "date_timezone"))).date()
            delivery["day"] = day.isoformat()
            if intake.get("separate_longform_folder") is True:
                delivery["separate_longform_folder"] = True
        return delivery

    def day_folder(self, drive: "Drive", parent: str, day: str) -> str:
        # deliver_next holds the project lock. Folder IDs survive an interrupted upload.
        name = date.fromisoformat(day).isoformat()
        key = "day:" + digest([self.key, parent, name])
        return self._ensure_folder(drive, key, name, parent, verify_name=True)

    def rejected_folder(self, drive: "Drive", parent: str) -> str:
        return self._ensure_folder(drive, "rejected:" + digest([self.key, parent]), "退稿", parent, verify_name=True)

    def product_folder(self, drive: "Drive", parent: str, name: str) -> str:
        # Keep the provider ID of a folder allocated by a previous release.
        legacy = "longform:" + digest([self.key, parent])
        key = legacy if self.db.drive_folders.find_one({"_id": legacy, "name": name}, {"_id": 1}) else "product:" + digest([self.key, parent, name])
        return self._ensure_folder(drive, key, name, parent, verify_name=True)

    def delivery_folder(self, drive: "Drive", root: str, delivery: Document) -> str:
        if "delivery_parent" in delivery:
            root = self.product_folder(drive, root, string_field(delivery, "delivery_parent"))
        parent = self.day_folder(drive, root, string_field(delivery, "day")) if "day" in delivery else root
        if "delivery_subfolder" in delivery:
            return self.product_folder(drive, parent, string_field(delivery, "delivery_subfolder"))
        if delivery.get("separate_longform_folder") is True and "day" in delivery:
            return self.longform_folder(drive, parent)
        return parent

    def longform_folder(self, drive: "Drive", day_folder: str) -> str:
        return self.product_folder(drive, day_folder, "长文")

    def lock(self):
        return locked(private_state_dir() / ("drive-" + self.key + ".lock"))

    def vault(self, connection: str) -> CredentialVault:
        return CredentialVault(
            self.db,
            VaultKeys(vault_directory()),
            "drive-delivery",
            self.project,
            self.key,
            connection,
        )

    def connect_fixed(
        self, drive: "Drive", grant: OAuthGrant, version: int, name: str, *, date_timezone: str | None = None
    ) -> FolderBinding:
        # Enrollment is rare. Serialize it across projects that may use the same personal Drive.
        with locked(private_state_dir() / "drive-folder-setup.lock"):
            owner = drive.owner_id()
            old = self.binding()
            folders = self.db.drive_folders
            child_key = "project:" + digest([owner, self.key])
            if old and not folders.find_one(
                {"_id": {"$in": [owner, child_key]}, "folder": old.folder}, {"_id": 1}
            ):
                raise DriveError(
                    "Reconnect with the Google account used to bind this project"
                )
            root = self._ensure_folder(drive, owner, name)
            child = self._ensure_folder(drive, child_key, self.project, root)
            if old and old.folder == root:
                # Admission snapshots the destination. Let earlier root-bound runs finish first.
                with locked(private_state_dir() / "actions.lock"):
                    check_running()
                    if self.db.workflow_runs.find_one(
                        {
                            "drive_delivery.binding": old.model_dump(),
                            "$and": [
                                {"$or": [
                                    {"drive_delivery.state": {"$in": (*UNFINISHED_DELIVERIES, "needs_reconciliation")}},
                                    LEGACY_DRIVE_401,
                                ]},
                                {"$or": [{"queue.state": {"$ne": "done"}}, {"queue.outcome": "completed"}, REJECTED_ARCHIVE]},
                            ],
                        },
                        {"_id": 1},
                    ):
                        _ = self.connect(old.folder, grant, version)
                        raise DriveError(
                            "Retry setup after pending deliveries to the original folder finish"
                        )
                    return self.connect(child, grant, version, date_timezone=date_timezone)
            return self.connect(child, grant, version, date_timezone=date_timezone)

    def _ensure_folder(
        self, drive: "Drive", key: str, name: str, parent: str | None = None, *, verify_name: bool = False
    ) -> str:
        folders = self.db.drive_folders
        saved: Document | None = folders.find_one({"_id": key})
        if saved is None:
            if not name.strip():
                raise DriveError("Enter a name for the delivery folder")
            # Save the ID before the remote write so retries reuse the original folder.
            saved = {
                "_id": key,
                "folder": drive.allocate(1)[0],
                "name": name.strip(),
                "created": False,
            }
            _ = folders.insert_one(saved)
        folder = string_field(saved, "folder")
        if not saved["created"]:
            drive.create_folder(folder, string_field(saved, "name"), parent or "root")
        remote_name = drive.folder_name(folder, parent)
        if verify_name and remote_name != name:
            raise DriveError(f"Restore the folder name to {name!r} before delivering")
        if not saved["created"]:
            _ = folders.update_one(
                {"_id": key, "folder": folder}, {"$set": {"created": True}}
            )
        return folder

    def connect(self, folder: str, grant: OAuthGrant, version: int, *, date_timezone: str | None = None) -> FolderBinding:
        layout = {"date_timezone": ZoneInfo(date_timezone).key} if date_timezone is not None else {}
        with self.lock():
            old = self.binding()
            # Reauthorizing the same folder also lets its interrupted deliveries resume.
            if old and old.folder == folder:
                vault = self.vault(old.connection)
                vault.replace_secret(
                    SecretStr(grant.model_dump_json()), vault.for_handler()
                )
                if layout:
                    _ = self.db.drive_projects.update_one({"_id": self.key}, {"$set": layout})
                _ = self.db.workflow_runs.update_many(
                    {
                        "project_id": self.project,
                        "drive_delivery.binding": old.model_dump(),
                        "drive_delivery.state": {"$in": WAITING_FOR_DRIVE},
                    },
                    {
                        "$set": {
                            "drive_delivery.state": "pending",
                            "drive_delivery.next": 0,
                        },
                        "$unset": {"drive_delivery.error": ""},
                    },
                )
                return old
            new = FolderBinding(connection=uuid4().hex, folder=drive_id(folder))
            vault = self.vault(new.connection)
            _ = vault.store(SecretStr(grant.model_dump_json()), version)
            _ = self.db.drive_projects.update_one(
                {"_id": self.key}, {"$set": {**new.model_dump(), **layout}}, upsert=True
            )
            if old:
                _ = self.vault(old.connection).revoke()
            return new

    def disconnect(self) -> None:
        with locked(private_state_dir() / "drive-folder-setup.lock"), self.lock():
            old = self.binding()
            if old:
                _ = self.db.drive_projects.delete_one({"_id": self.key})
                _ = self.vault(old.connection).revoke()


@final
class Drive:
    def __init__(self, client: httpx.Client, token: str):
        self.client = client
        self.headers = {"Authorization": "Bearer " + token}

    def owner_id(self) -> str:
        reply = checked(
            self.client.get(
                "https://www.googleapis.com/drive/v3/about",
                params={"fields": "user(permissionId)"},
                headers=self.headers,
            )
        )
        return drive_id(
            string_field(document(load_document(reply.content)["user"]), "permissionId")
        )

    def create_folder(self, folder: str, name: str, parent: str) -> None:
        check_running()
        reply = self.client.post(
            API,
            params={"fields": "id"},
            headers=self.headers,
            json={
                "id": drive_id(folder),
                "name": name,
                "mimeType": FOLDER,
                "parents": [drive_id(parent)],
            },
        )
        if reply.status_code != 409:
            _ = checked(reply)

    def folder_name(self, folder: str, parent: str | None = None) -> str:
        reply = checked(
            self.client.get(
                API + "/" + drive_id(folder),
                headers=self.headers,
                params={
                    "fields": "name,mimeType,parents,capabilities(canAddChildren),trashed,driveId"
                },
            )
        )
        obj = load_document(reply.content)
        if (
            obj.get("mimeType") != FOLDER
            or obj.get("trashed") is not False
            or obj.get("driveId")
            or document(obj["capabilities"]).get("canAddChildren") is not True
        ):
            raise DriveError(
                "The fixed delivery folder is no longer writable in My Drive"
            )
        if parent is not None and obj.get("parents") != [parent]:
            raise DriveError("The project folder has moved outside the delivery folder")
        return string_field(obj, "name")

    def allocate(self, count: int) -> list[str]:
        reply = checked(
            self.client.get(
                API + "/generateIds",
                headers=self.headers,
                params={"count": count, "space": "drive"},
            )
        )
        ids = load_document(reply.content).get("ids")
        if not is_string_list(ids) or len(set(ids)) != count or len(ids) != count:
            raise DriveError("Google returned an invalid file ID allocation")
        return [drive_id(item) for item in ids]

    @staticmethod
    def _session_url(value: str) -> str:
        parts = urlsplit(value)
        if (
            (parts.scheme, parts.netloc, parts.path)
            != ("https", "www.googleapis.com", "/upload/drive/v3/files")
            or not parts.query
            or parts.fragment
        ):
            raise DriveError("Invalid Google resumable upload endpoint")
        return value

    @staticmethod
    def _offset(reply: httpx.Response, size: int) -> int:
        if "Range" not in reply.headers:
            return 0
        match = re.fullmatch(r"bytes=0-(\d+)", reply.headers["Range"])
        if match is None or int(match[1]) >= size:
            raise DriveError("Invalid Google upload progress")
        return int(match[1]) + 1

    def _send_file(
        self, checkpoint: Path, ident: str, folder: str, name: str, path: Path
    ) -> None:
        size = path.stat().st_size
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        offset = 0
        try:
            location = self._session_url(checkpoint.read_text())
        except FileNotFoundError:
            location = ""
        if location:
            check_running()
            probe = self.client.put(
                location,
                content=b"",
                headers={
                    **self.headers,
                    "Content-Range": f"bytes */{size}",
                },
            )
            if probe.status_code in (200, 201):
                return
            if probe.status_code in (404, 410):
                checkpoint.unlink(missing_ok=True)
                location = ""
            elif probe.status_code == 308:
                offset = self._offset(probe, size)
                if size and offset == size:
                    return
            else:
                _ = checked(probe)
        if not location:
            check_running()
            init = self.client.post(
                UPLOAD,
                params={"fields": FIELDS, "uploadType": "resumable"},
                headers={
                    **self.headers,
                    "X-Upload-Content-Type": mime,
                    "X-Upload-Content-Length": str(size),
                },
                json={
                    "id": ident,
                    "name": name,
                    "parents": [drive_id(folder)],
                    "mimeType": mime,
                },
            )
            if init.status_code == 409:
                return
            location = self._session_url(checked(init).headers["location"])
            # The URI is a credential. Only the controller may read this checkpoint.
            checkpoint.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=checkpoint.parent, delete=False
            ) as f:
                try:
                    _ = f.write(location)
                    f.flush()
                    os.fsync(f.fileno())
                    os.replace(f.name, checkpoint)
                finally:
                    Path(f.name).unlink(missing_ok=True)
        with path.open("rb") as stream:
            while True:
                check_running()
                _ = stream.seek(offset)
                chunk = stream.read(min(size - offset, 8 * 1024 * 1024))
                if not chunk and size:
                    raise DriveError(
                        "Google upload stalled or local file changed", retry=True
                    )
                headers = {**self.headers, "Content-Type": mime}
                if size:
                    headers["Content-Range"] = (
                        f"bytes {offset}-{offset + len(chunk) - 1}/{size}"
                    )
                sent = self.client.put(location, content=chunk, headers=headers)
                if sent.status_code == 308:
                    next_offset = self._offset(sent, size)
                    if not offset < next_offset <= offset + len(chunk):
                        raise DriveError(
                            "Google upload progress needs verification", retry=True
                        )
                    offset = next_offset
                    if offset == size:
                        return
                    continue
                if sent.status_code in (404, 410):
                    checkpoint.unlink(missing_ok=True)
                    raise DriveError("Google upload session expired", retry=True)
                if sent.status_code != 409:
                    _ = checked(sent)
                return

    def markdown_version(self, ident: str) -> tuple[Document, str]:
        # Drive v2 exposes the ETag in the file body, including for binary Markdown.
        reply = checked(self.client.get("https://www.googleapis.com/drive/v2/files/" + drive_id(ident),
            params={"fields": "id,title,parents/id,labels/trashed,sha256Checksum,etag"}, headers=self.headers))
        raw = load_document(reply.content)
        parents = TypeAdapter(list[Document]).validate_python(raw.get("parents"))
        return {"id": raw["id"], "name": raw["title"], "parents": [string_field(p, "id") for p in parents],
                "trashed": document(raw["labels"])["trashed"], "sha256Checksum": raw["sha256Checksum"]}, string_field(raw, "etag")

    def replace_markdown(self, ident: str, folder: str, name: str, path: Path, sha: str, prior: Document) -> None:
        """Replace only our last verified version. Replay also accepts the exact new version."""
        ident = drive_id(ident)
        obj, etag = self.markdown_version(ident)
        before = (prior["folder"], prior["name"], prior["sha256"])
        actual = (obj.get("parents"), obj.get("name"), obj.get("sha256Checksum"))
        if obj.get("id") != ident or obj.get("trashed") is not False:
            raise DriveError("Previous post is unavailable")
        if actual == ([folder], name, sha):
            return
        if actual != ([before[0]], before[1], before[2]) or not etag:
            raise DriveError("Previous post has changed in Drive")
        params = {"uploadType": "multipart", "fields": "id"}
        if before[0] != folder:
            params.update(addParents=drive_id(folder), removeParents=drive_id(string_field(prior, "folder")))
        boundary = uuid4().hex
        body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                + json.dumps({"title": name}) + f"\r\n--{boundary}\r\nContent-Type: text/markdown\r\n\r\n").encode()
        check_running()
        _ = checked(self.client.put("https://www.googleapis.com/upload/drive/v2/files/" + ident, params=params,
            headers={**self.headers, "If-Match": etag, "Content-Type": "multipart/related; boundary=" + boundary},
            content=body + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()))
        self.upload(ident, folder, name, path, sha)

    def upload(
        self, ident: str, folder: str, name: str, path: Path, sha256: str
    ) -> None:
        url = API + "/" + drive_id(ident)
        params = {"fields": FIELDS}
        checkpoint = (
            private_state_dir()
            / "drive-uploads"
            / digest([ident, folder, name, sha256])
        )
        reply = self.client.get(url, params=params, headers=self.headers)
        if reply.status_code == 404:
            self._send_file(checkpoint, ident, folder, name, path)
            reply = self.client.get(url, params=params, headers=self.headers)
            if reply.status_code == 404:
                raise DriveError(
                    "Waiting for Google to confirm the uploaded file", retry=True
                )
        obj = load_document(checked(reply).content)
        if (
            obj.get("id") != ident
            or obj.get("parents") != [folder]
            or obj.get("name") != name
            or obj.get("trashed") is not False
            or obj.get("sha256Checksum") != sha256
        ):
            raise DriveError("Drive file differs from the verified deliverable")
        checkpoint.unlink(missing_ok=True)
