#!/usr/bin/env python3
import base64
import binascii
import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer


BASE_DIR = Path(__file__).resolve().parent
SCRIPT = BASE_DIR / "scripts" / "icloud_contacts.py"
DEFAULT_TIMEOUT_SECONDS = int(os.environ.get("MCP_SCRIPT_TIMEOUT_SECONDS", "90"))

mcp = MCPServer("icloud-contacts")


def run_helper(args: list[str], timeout_seconds: int | None = None) -> Any:
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return {"ok": False, "error": "args must be a list of strings"}

    timeout = timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    try:
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=str(BASE_DIR),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        return {
            "ok": False,
            "args": args,
            "error": f"Timed out after {timeout} seconds",
            "stdout": error.stdout,
            "stderr": error.stderr,
        }

    stdout = completed.stdout.strip()
    stderr = completed.stderr.strip()
    if completed.returncode != 0:
        return {
            "ok": False,
            "args": args,
            "returncode": completed.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }

    if not stdout:
        return {"ok": True}

    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        return {"ok": True, "stdout": stdout, "stderr": stderr}


def add_optional(args: list[str], flag: str, value: Any) -> None:
    if value is not None:
        args.extend([flag, str(value)])


@mcp.tool()
def icloud_contacts_get_contact(
    uid: str | None = None,
    href: str | None = None,
    fields: list[str] | None = None,
    include_photos: bool = False,
    timeout_seconds: int | None = None,
) -> Any:
    """Get one iCloud contact by uid or href. Provide exactly one.

    fields/include_photos work like on icloud_contacts_list_contacts.
    """
    args = ["get-contact"]
    add_optional(args, "--uid", uid)
    add_optional(args, "--href", href)
    if fields is not None:
        args.extend(["--fields", json.dumps(fields)])
    if include_photos:
        args.append("--include-photos")
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_bulk_get_contacts(
    uids: list[str] | None = None,
    hrefs: list[str] | None = None,
    continue_on_error: bool = True,
    fields: list[str] | None = None,
    include_photos: bool = False,
    timeout_seconds: int | None = None,
) -> Any:
    """Get multiple iCloud contacts by uid and/or href in one call.

    fields/include_photos work like on icloud_contacts_list_contacts.
    """
    args = ["bulk-get-contacts", "--uids", json.dumps(uids or []), "--hrefs", json.dumps(hrefs or [])]
    if not continue_on_error:
        args.append("--no-continue-on-error")
    if fields is not None:
        args.extend(["--fields", json.dumps(fields)])
    if include_photos:
        args.append("--include-photos")
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_list_contacts(
    limit: int | None = None,
    offset: int = 0,
    fields: list[str] | None = None,
    include_photos: bool = False,
    timeout_seconds: int | None = None,
) -> Any:
    """List contacts in the iCloud address book, in one CardDAV round trip.

    Every field is returned by default EXCEPT photos, which are embedded as
    base64 in iCloud's vCards (unlike Google's lightweight photo URLs) and
    are typically the largest part of the response — pass
    include_photos=True to get them back. Pass fields (e.g.
    ["displayName", "phones", "emails"]) to return only specific fields
    (identifiers like uid/href/etag are always kept); combine with
    limit/offset to page through large address books. Responses over the
    size threshold are automatically written to a file instead of being
    returned inline — see the result for details when that happens.
    """
    args = ["list-contacts", "--offset", str(offset)]
    add_optional(args, "--limit", limit)
    if fields is not None:
        args.extend(["--fields", json.dumps(fields)])
    if include_photos:
        args.append("--include-photos")
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_search_contacts(
    query: str,
    limit: int = 10,
    fields: list[str] | None = None,
    include_photos: bool = False,
    timeout_seconds: int | None = None,
) -> Any:
    """Search iCloud contacts by name, email, phone, or notes (client-side substring match).

    fields/include_photos work like on icloud_contacts_list_contacts.
    """
    args = ["search-contacts", "--query", query, "--limit", str(limit)]
    if fields is not None:
        args.extend(["--fields", json.dumps(fields)])
    if include_photos:
        args.append("--include-photos")
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_create_contact(contact: dict[str, Any], timeout_seconds: int | None = None) -> Any:
    """Create an iCloud contact.

    `contact` fields (all optional): display_name, given_name, family_name,
    middle_name, name_prefix, name_suffix, nickname (str); emails/phones
    (list of {value, type}); addresses (list of {streetAddress, city,
    region, postalCode, country, type}); organizations (list of {name,
    department, title}); role (str); notes (str); birthday ("YYYY-MM-DD",
    "--MM-DD" for no year, or {year, month, day}); urls (list of {value,
    type}); categories (list of strings, i.e. tags/labels). Photos aren't
    settable here; use icloud_contacts_set_contact_photo.
    """
    return run_helper(["create-contact", "--contact", json.dumps(contact)], timeout_seconds)


@mcp.tool()
def icloud_contacts_bulk_create_contacts(
    contacts: list[dict[str, Any]],
    continue_on_error: bool = True,
    timeout_seconds: int | None = None,
) -> Any:
    """Create multiple iCloud contacts in one call.

    CardDAV has no native batch-create endpoint, so this issues one PUT per
    contact and reports per-contact success/failure. Each dict in
    `contacts` accepts the same fields as icloud_contacts_create_contact.
    """
    args = ["bulk-create-contacts", "--contacts", json.dumps(contacts)]
    if not continue_on_error:
        args.append("--no-continue-on-error")
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_update_contact(
    contact: dict[str, Any],
    uid: str | None = None,
    href: str | None = None,
    timeout_seconds: int | None = None,
) -> Any:
    """Update an iCloud contact by uid or href. Omitted fields keep their existing values.

    CardDAV replaces the whole vCard on every write, so this fetches the
    current contact first and merges in only the fields you pass.
    `contact` accepts the same fields as icloud_contacts_create_contact.
    """
    args = ["update-contact", "--contact", json.dumps(contact)]
    add_optional(args, "--uid", uid)
    add_optional(args, "--href", href)
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_bulk_update_contacts(
    updates: list[dict[str, Any]],
    continue_on_error: bool = True,
    timeout_seconds: int | None = None,
) -> Any:
    """Update multiple iCloud contacts in one call.

    Each dict in `updates` needs uid or href plus any fields to change (see
    icloud_contacts_create_contact for the full field list). Issues one PUT
    per contact and reports per-contact success/failure.
    """
    args = ["bulk-update-contacts", "--updates", json.dumps(updates)]
    if not continue_on_error:
        args.append("--no-continue-on-error")
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_delete_contact(
    uid: str | None = None,
    href: str | None = None,
    timeout_seconds: int | None = None,
) -> Any:
    """Delete an iCloud contact by uid or href."""
    args = ["delete-contact"]
    add_optional(args, "--uid", uid)
    add_optional(args, "--href", href)
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_bulk_delete_contacts(
    uids: list[str] | None = None,
    hrefs: list[str] | None = None,
    continue_on_error: bool = True,
    timeout_seconds: int | None = None,
) -> Any:
    """Delete multiple iCloud contacts by uid and/or href in one call."""
    args = ["bulk-delete-contacts", "--uids", json.dumps(uids or []), "--hrefs", json.dumps(hrefs or [])]
    if not continue_on_error:
        args.append("--no-continue-on-error")
    return run_helper(args, timeout_seconds)


def _photo_bytes_to_temp_file(photo_base64: str, temp_dir: str, suffix: str) -> str:
    temp_path = Path(temp_dir) / f"photo{suffix}"
    temp_path.write_bytes(base64.b64decode(photo_base64, validate=True))
    return str(temp_path)


@mcp.tool()
def icloud_contacts_set_contact_photo(
    uid: str | None = None,
    href: str | None = None,
    photo_path: str | None = None,
    photo_base64: str | None = None,
    photo_type: str | None = None,
    timeout_seconds: int | None = None,
) -> Any:
    """Set an iCloud contact's photo from a server-visible file path or base64 content.

    Provide exactly one of photo_path or photo_base64, and exactly one of
    uid or href to select the contact. photo_type (JPEG/PNG/GIF) is guessed
    from the file extension when omitted; pass it explicitly when using
    photo_base64 for a non-JPEG image.
    """
    if bool(photo_path) == bool(photo_base64):
        return {"ok": False, "error": "Provide exactly one of photo_path or photo_base64."}

    temporary_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        resolved_path = photo_path
        if photo_base64 is not None:
            temporary_dir = tempfile.TemporaryDirectory()
            suffix = f".{photo_type.lower()}" if photo_type else ".jpg"
            resolved_path = _photo_bytes_to_temp_file(photo_base64, temporary_dir.name, suffix)
        args = ["set-contact-photo", "--photo-path", resolved_path]
        add_optional(args, "--uid", uid)
        add_optional(args, "--href", href)
        add_optional(args, "--photo-type", photo_type)
        return run_helper(args, timeout_seconds)
    except (binascii.Error, ValueError) as error:
        return {"ok": False, "error": f"Invalid base64 content: {error}"}
    finally:
        if temporary_dir is not None:
            with contextlib.suppress(Exception):
                temporary_dir.cleanup()


@mcp.tool()
def icloud_contacts_delete_contact_photo(
    uid: str | None = None,
    href: str | None = None,
    timeout_seconds: int | None = None,
) -> Any:
    """Delete an iCloud contact's photo."""
    args = ["delete-contact-photo"]
    add_optional(args, "--uid", uid)
    add_optional(args, "--href", href)
    return run_helper(args, timeout_seconds)


@mcp.tool()
def icloud_contacts_carddav_request(
    method: str,
    url: str | None = None,
    body: str | None = None,
    depth: str | None = None,
    content_type: str = "application/xml; charset=utf-8",
    timeout_seconds: int | None = None,
) -> Any:
    """Run a raw CardDAV/WebDAV request against the account (advanced escape hatch).

    Defaults to the discovered addressbook collection URL when url is
    omitted. Useful for PROPFIND/REPORT queries this server doesn't wrap.
    """
    args = ["carddav-request", "--method", method, "--content-type", content_type]
    add_optional(args, "--url", url)
    add_optional(args, "--body", body)
    add_optional(args, "--depth", depth)
    return run_helper(args, timeout_seconds)


if __name__ == "__main__":
    transport = os.environ.get("MCP_TRANSPORT", "streamable-http")
    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(
            transport=transport,
            host=os.environ.get("MCP_HOST", "0.0.0.0"),
            port=int(os.environ.get("MCP_PORT", "8000")),
        )
