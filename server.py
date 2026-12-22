"""A basic MCP server exposing Gmail tools."""

from __future__ import annotations

import base64
import binascii
import contextlib
import email
import email.policy
import functools
import io
import mimetypes
import os
import sys
import threading
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
# Gmail API upload limit for a whole message (drafts.create / drafts.update).
MAX_MESSAGE_BYTES = 35 * 1024 * 1024

BASE_DIR = Path(__file__).resolve().parent
CREDENTIALS_FILE = Path(os.environ.get("GMAIL_CREDENTIALS_FILE", BASE_DIR / "credentials.json"))
TOKEN_FILE = Path(os.environ.get("GMAIL_TOKEN_FILE", BASE_DIR / "token.json"))

mcp = MCPServer("gmail")

# MCP SDK v2 runs sync tools on worker threads, and googleapiclient/httplib2
# clients are not thread-safe, so each thread gets its own service object.
_local = threading.local()
_creds_lock = threading.Lock()
_creds: Credentials | None = None


def get_credentials() -> Credentials:
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        if not CREDENTIALS_FILE.exists():
            raise ToolError(
                f"OAuth client file not found at {CREDENTIALS_FILE}. "
                "Download it from Google Cloud Console (see README), then run "
                "`uv run server.py auth`."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
        # stdout is the MCP transport; keep the OAuth prompt off it.
        with contextlib.redirect_stdout(sys.stderr):
            creds = flow.run_local_server(port=0)
    TOKEN_FILE.write_text(creds.to_json())
    os.chmod(TOKEN_FILE, 0o600)
    return creds


def _shared_credentials() -> Credentials:
    global _creds
    with _creds_lock:
        if _creds is None or not _creds.valid:
            _creds = get_credentials()
        return _creds


def gmail():
    service = getattr(_local, "service", None)
    if service is None:
        service = build("gmail", "v1", credentials=_shared_credentials(), cache_discovery=False)
        _local.service = service
    return service


def gmail_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Register an MCP tool, surfacing Gmail/auth failures to the client.

    MCP SDK v2 hides the text of unexpected exceptions from clients, so known
    failure types are re-raised as ToolError to keep their messages visible.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except HttpError as e:
            raise ToolError(f"Gmail API error {e.status_code}: {e.reason}") from e
        except RefreshError as e:
            raise ToolError(
                f"Gmail auth expired or revoked ({e}). Run `uv run server.py auth` again."
            ) from e

    return mcp.tool()(wrapper)


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in payload.get("headers", [])}


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data.encode()).decode("utf-8", errors="replace")


def _extract_body(payload: dict[str, Any]) -> str:
    """Prefer text/plain; fall back to text/html; recurse into multipart."""
    mime = payload.get("mimeType", "")
    data = payload.get("body", {}).get("data")
    if mime == "text/plain" and data:
        return _decode(data)
    parts = payload.get("parts", [])
    for part in parts:
        if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
            return _decode(part["body"]["data"])
    for part in parts:
        body = _extract_body(part)
        if body:
            return body
    if mime == "text/html" and data:
        return _decode(data)
    return ""


@gmail_tool
def search_emails(query: str = "", max_results: int = 10) -> list[dict[str, str]]:
    """Search emails using Gmail search syntax (e.g. 'from:alice is:unread newer_than:7d').

    Returns id, threadId, from, to, subject, date and snippet for each match.
    """
    max_results = max(1, min(max_results, 100))
    resp = gmail().users().messages().list(userId="me", q=query, maxResults=max_results).execute()
    results = []
    for m in resp.get("messages", []):
        msg = (
            gmail()
            .users()
            .messages()
            .get(
                userId="me",
                id=m["id"],
                format="metadata",
                metadataHeaders=["From", "To", "Subject", "Date"],
            )
            .execute()
        )
        h = _headers(msg.get("payload", {}))
        results.append(
            {
                "id": msg["id"],
                "threadId": msg["threadId"],
                "from": h.get("from", ""),
                "to": h.get("to", ""),
                "subject": h.get("subject", ""),
                "date": h.get("date", ""),
                "snippet": msg.get("snippet", ""),
            }
        )
    return results


@gmail_tool
def read_email(message_id: str) -> dict[str, Any]:
    """Read the full content of an email by its message id."""
    msg = gmail().users().messages().get(userId="me", id=message_id, format="full").execute()
    payload = msg.get("payload", {})
    h = _headers(payload)
    return {
        "id": msg["id"],
        "threadId": msg["threadId"],
        "labels": msg.get("labelIds", []),
        "from": h.get("from", ""),
        "to": h.get("to", ""),
        "cc": h.get("cc", ""),
        "subject": h.get("subject", ""),
        "date": h.get("date", ""),
        "body": _extract_body(payload),
    }


def _build_message(to: str, subject: str, body: str, cc: str = "", bcc: str = "") -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg.set_content(body)
    return msg


def _build_raw(to: str, subject: str, body: str, cc: str = "", bcc: str = "") -> str:
    return base64.urlsafe_b64encode(_build_message(to, subject, body, cc, bcc).as_bytes()).decode()


class InlineAttachment(BaseModel):
    filename: str = Field(description="File name shown to the recipient, e.g. 'report.pdf'.")
    content_base64: str = Field(description="File content, base64-encoded (standard or URL-safe).")
    mime_type: str | None = Field(
        default=None, description="MIME type; guessed from the filename if omitted."
    )


def _attachment_dirs() -> list[Path]:
    raw = os.environ.get("GMAIL_ATTACHMENT_DIRS", "")
    return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def _read_path_attachment(path_str: str) -> tuple[str, bytes, str | None]:
    path = Path(path_str).expanduser().resolve()
    allowed = _attachment_dirs()
    if allowed and not any(path.is_relative_to(d) for d in allowed):
        raise ToolError(f"{path} is outside the allowed GMAIL_ATTACHMENT_DIRS.")
    if not path.is_file():
        raise ToolError(f"Attachment not found or not a file: {path}")
    try:
        return path.name, path.read_bytes(), None
    except OSError as e:
        raise ToolError(f"Cannot read attachment {path}: {e.strerror}") from e


def _decode_inline_attachment(att: InlineAttachment) -> tuple[str, bytes, str | None]:
    content = att.content_base64.strip()
    content += "=" * (-len(content) % 4)
    try:
        data = base64.b64decode(content.replace("-", "+").replace("_", "/"), validate=True)
    except binascii.Error as e:
        raise ToolError(f"Invalid base64 content for {att.filename!r}: {e}") from e
    return Path(att.filename).name, data, att.mime_type


def _add_attachments(
    msg: EmailMessage,
    file_paths: list[str] | None,
    files: list[InlineAttachment] | None,
) -> list[dict[str, Any]]:
    items = [_read_path_attachment(p) for p in file_paths or []]
    items += [_decode_inline_attachment(f) for f in files or []]
    added = []
    for filename, data, mime_type in items:
        mime_type = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        maintype, _, subtype = mime_type.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=filename)
        added.append({"filename": filename, "mime_type": mime_type, "size_bytes": len(data)})
    return added


def _draft_media(msg: EmailMessage) -> MediaIoBaseUpload:
    data = msg.as_bytes()
    if len(data) > MAX_MESSAGE_BYTES:
        raise ToolError(
            f"Draft would be {len(data) / 1_048_576:.1f} MB; Gmail's limit is "
            f"{MAX_MESSAGE_BYTES / 1_048_576:.0f} MB including encoding overhead."
        )
    return MediaIoBaseUpload(io.BytesIO(data), mimetype="message/rfc822")


@gmail_tool
def send_email(to: str, subject: str, body: str, cc: str = "", bcc: str = "") -> dict[str, str]:
    """Send a plain-text email. Multiple recipients may be comma-separated."""
    sent = (
        gmail()
        .users()
        .messages()
        .send(userId="me", body={"raw": _build_raw(to, subject, body, cc, bcc)})
        .execute()
    )
    return {"id": sent["id"], "threadId": sent["threadId"], "status": "sent"}


@gmail_tool
def create_draft(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    file_paths: list[str] | None = None,
    files: list[InlineAttachment] | None = None,
) -> dict[str, Any]:
    """Create a plain-text draft email without sending it.

    Optionally attach documents via local `file_paths` (on the server's machine)
    and/or inline `files` (base64 content).
    """
    msg = _build_message(to, subject, body, cc, bcc)
    attachments = _add_attachments(msg, file_paths, files)
    draft = (
        gmail()
        .users()
        .drafts()
        .create(userId="me", body={"message": {}}, media_body=_draft_media(msg))
        .execute()
    )
    return {
        "draftId": draft["id"],
        "messageId": draft["message"]["id"],
        "attachments": attachments,
        "status": "draft created",
    }


@gmail_tool
def list_drafts(query: str = "", max_results: int = 10) -> list[dict[str, str]]:
    """List drafts (optionally filtered with Gmail search syntax) to find draft IDs."""
    max_results = max(1, min(max_results, 100))
    resp = gmail().users().drafts().list(userId="me", q=query, maxResults=max_results).execute()
    results = []
    for d in resp.get("drafts", []):
        draft = gmail().users().drafts().get(userId="me", id=d["id"], format="metadata").execute()
        message = draft.get("message", {})
        h = _headers(message.get("payload", {}))
        results.append(
            {
                "draftId": draft["id"],
                "messageId": message.get("id", ""),
                "to": h.get("to", ""),
                "subject": h.get("subject", ""),
                "snippet": message.get("snippet", ""),
            }
        )
    return results


@gmail_tool
def add_attachments_to_draft(
    draft_id: str,
    file_paths: list[str] | None = None,
    files: list[InlineAttachment] | None = None,
) -> dict[str, Any]:
    """Attach documents to an existing draft, keeping its recipients, body and thread.

    Provide local `file_paths` (on the server's machine) and/or inline `files`
    (base64 content). Use list_drafts to find the draft_id.
    """
    if not file_paths and not files:
        raise ToolError("Provide at least one of file_paths or files.")
    draft = gmail().users().drafts().get(userId="me", id=draft_id, format="raw").execute()
    existing = draft["message"]
    msg = email.message_from_bytes(
        base64.urlsafe_b64decode(existing["raw"]), policy=email.policy.default
    )
    attachments = _add_attachments(msg, file_paths, files)
    metadata: dict[str, Any] = {"id": draft_id, "message": {}}
    if existing.get("threadId"):
        metadata["message"]["threadId"] = existing["threadId"]
    updated = (
        gmail()
        .users()
        .drafts()
        .update(userId="me", id=draft_id, body=metadata, media_body=_draft_media(msg))
        .execute()
    )
    return {
        "draftId": updated["id"],
        "messageId": updated["message"]["id"],
        "attachments": attachments,
        "status": "attachments added",
    }


@gmail_tool
def list_labels() -> list[dict[str, str]]:
    """List all Gmail labels (system and user-defined)."""
    resp = gmail().users().labels().list(userId="me").execute()
    return [{"id": l["id"], "name": l["name"], "type": l.get("type", "")} for l in resp.get("labels", [])]


@gmail_tool
def modify_labels(
    message_id: str,
    add_labels: list[str] | None = None,
    remove_labels: list[str] | None = None,
) -> dict[str, Any]:
    """Add/remove label IDs on a message.

    Examples: remove ['UNREAD'] to mark as read; remove ['INBOX'] to archive;
    add ['STARRED'] to star.
    """
    msg = (
        gmail()
        .users()
        .messages()
        .modify(
            userId="me",
            id=message_id,
            body={"addLabelIds": add_labels or [], "removeLabelIds": remove_labels or []},
        )
        .execute()
    )
    return {"id": msg["id"], "labels": msg.get("labelIds", [])}


@gmail_tool
def trash_email(message_id: str) -> dict[str, str]:
    """Move an email to the trash."""
    msg = gmail().users().messages().trash(userId="me", id=message_id).execute()
    return {"id": msg["id"], "status": "trashed"}


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        try:
            get_credentials()
        except ToolError as e:
            sys.exit(str(e))
        print(f"Authenticated. Token saved to {TOKEN_FILE}", file=sys.stderr)
        return
    mcp.run()


if __name__ == "__main__":
    main()
