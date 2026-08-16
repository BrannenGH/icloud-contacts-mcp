#!/usr/bin/env python3
import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

ENV_FILE = Path(__file__).resolve().parent.parent / "icloud-contacts.env"
DISCOVERY_CACHE_FILE = Path(__file__).resolve().parent.parent / ".icloud-contacts-discovery.json"
DEFAULT_CARDDAV_URL = "https://contacts.icloud.com"

NS = {
    "d": "DAV:",
    "c": "urn:ietf:params:xml:ns:carddav",
}

CURRENT_USER_PRINCIPAL_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:">'
    "<d:prop><d:current-user-principal/></d:prop>"
    "</d:propfind>"
)

ADDRESSBOOK_HOME_SET_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
    "<d:prop><c:addressbook-home-set/></d:prop>"
    "</d:propfind>"
)

ADDRESSBOOK_HOME_LIST_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:">'
    "<d:prop><d:resourcetype/><d:displayname/></d:prop>"
    "</d:propfind>"
)

LIST_ALL_REPORT_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<C:addressbook-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
    "<D:prop><D:getetag/><C:address-data/></D:prop>"
    '<C:filter test="anyof"><C:prop-filter name="UID"/></C:filter>'
    "</C:addressbook-query>"
)

UID_QUERY_BODY_TEMPLATE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<C:addressbook-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
    "<D:prop><D:getetag/><C:address-data/></D:prop>"
    '<C:filter test="anyof"><C:prop-filter name="UID">'
    '<C:text-match collation="i;unicode-casemap" match-type="equals">{uid}</C:text-match>'
    "</C:prop-filter></C:filter>"
    "</C:addressbook-query>"
)


class ContactsError(Exception):
    pass


def load_env():
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def required_env(name):
    load_env()
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"Set {name} in {ENV_FILE}.")
    return value


def carddav_request(method, url, body=None, headers=None, depth=None, raise_on_error=True):
    """Issue a CardDAV/WebDAV request, manually following redirects.

    iCloud routes the well-known contacts.icloud.com host to an
    account-specific "pXX-contacts.icloud.com" pod via a 301 on the very
    first request, and urllib only auto-follows redirects for GET/HEAD/POST
    (not PROPFIND/REPORT/PUT), so redirects are handled by hand here.
    Returns (status, headers_dict, body_text, final_url).
    """
    load_env()
    apple_id = required_env("ICLOUD_APPLE_ID")
    app_password = required_env("ICLOUD_APP_SPECIFIC_PASSWORD")
    basic = base64.b64encode(f"{apple_id}:{app_password}".encode()).decode()
    request_headers = {"Authorization": f"Basic {basic}", "User-Agent": "icloud-contacts-mcp-helper/1.0"}
    if depth is not None:
        request_headers["Depth"] = str(depth)
    if body is not None:
        request_headers["Content-Type"] = "application/xml; charset=utf-8"
    if headers:
        request_headers.update(headers)
    data = body.encode("utf-8") if isinstance(body, str) else body

    current_url = url
    for _ in range(5):
        request = urllib.request.Request(current_url, data=data, method=method, headers=request_headers)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, dict(response.headers.items()), response.read().decode("utf-8", errors="replace"), current_url
        except urllib.error.HTTPError as error:
            if error.code in (301, 302, 303, 307, 308):
                location = error.headers.get("Location")
                if not location:
                    raise SystemExit(f"iCloud redirected ({error.code}) from {current_url} without a Location header.")
                current_url = urllib.parse.urljoin(current_url, location)
                continue
            text = error.read().decode("utf-8", errors="replace")
            if not raise_on_error:
                return error.code, dict(error.headers.items()), text, current_url
            print(json.dumps({"status": error.code, "url": current_url, "error": text[:2000]}, indent=2), file=sys.stderr)
            raise SystemExit(1) from error
        except urllib.error.URLError as error:
            if not raise_on_error:
                return None, {}, str(error.reason), current_url
            raise SystemExit(f"iCloud CardDAV request failed: {error.reason}") from error
    raise SystemExit("Too many redirects talking to iCloud CardDAV.")


def discover_addressbook_url():
    base = os.environ.get("ICLOUD_CARDDAV_URL", DEFAULT_CARDDAV_URL).rstrip("/")

    _, _, text, final_url = carddav_request("PROPFIND", f"{base}/", body=CURRENT_USER_PRINCIPAL_BODY, depth="0")
    root = ET.fromstring(text)
    principal_href = root.find(".//d:current-user-principal/d:href", NS)
    if principal_href is None or not principal_href.text:
        raise SystemExit(
            "Could not discover the iCloud principal URL. Check ICLOUD_APPLE_ID and "
            "ICLOUD_APP_SPECIFIC_PASSWORD (generate one at appleid.apple.com)."
        )
    principal_url = urllib.parse.urljoin(final_url, principal_href.text)

    _, _, text, final_url = carddav_request("PROPFIND", principal_url, body=ADDRESSBOOK_HOME_SET_BODY, depth="0")
    root = ET.fromstring(text)
    home_href = root.find(".//c:addressbook-home-set/d:href", NS)
    if home_href is None or not home_href.text:
        raise SystemExit("Could not discover the iCloud addressbook home.")
    home_url = urllib.parse.urljoin(final_url, home_href.text)

    _, _, text, final_url = carddav_request("PROPFIND", home_url, body=ADDRESSBOOK_HOME_LIST_BODY, depth="1")
    root = ET.fromstring(text)
    candidates = []
    for response in root.findall("d:response", NS):
        href_el = response.find("d:href", NS)
        resourcetype = response.find(".//d:resourcetype", NS)
        if href_el is None or href_el.text is None or resourcetype is None:
            continue
        if resourcetype.find("c:addressbook", NS) is not None:
            candidates.append(urllib.parse.urljoin(final_url, href_el.text))
    if not candidates:
        raise SystemExit("Could not find an addressbook collection under the iCloud addressbook home.")
    # Prefer the default "card" collection when several are shared to the account.
    return next((c for c in candidates if c.rstrip("/").endswith("/card")), candidates[0])


def get_addressbook_url(force=False):
    if not force and DISCOVERY_CACHE_FILE.exists():
        try:
            cached = json.loads(DISCOVERY_CACHE_FILE.read_text()).get("addressbook_url")
        except json.JSONDecodeError:
            cached = None
        if cached:
            return cached
    url = discover_addressbook_url()
    DISCOVERY_CACHE_FILE.write_text(json.dumps({"addressbook_url": url}) + "\n")
    DISCOVERY_CACHE_FILE.chmod(0o600)
    return url


def report_on_addressbook(body, depth="1"):
    """REPORT against the addressbook collection, retrying once with fresh discovery on a stale cached URL."""
    url = get_addressbook_url()
    status, headers, text, final_url = carddav_request("REPORT", url, body=body, depth=depth, raise_on_error=False)
    if status == 404:
        url = get_addressbook_url(force=True)
        status, headers, text, final_url = carddav_request("REPORT", url, body=body, depth=depth, raise_on_error=False)
    if status != 207:
        raise ContactsError(f"iCloud lookup failed: {status} {text[:300] if text else ''}")
    return text, final_url


def unfold_lines(text):
    lines = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        if raw_line.startswith((" ", "\t")) and lines:
            lines[-1] += raw_line[1:]
        elif raw_line.strip():
            lines.append(raw_line)
    return lines


def unescape_value(value):
    result = []
    i = 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            result.append("\n" if nxt in "nN" else nxt)
            i += 2
        else:
            result.append(value[i])
            i += 1
    return "".join(result)


def escape_value(value):
    return str(value).replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n")


def split_unescaped(value, sep):
    parts, current, i = [], [], 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value):
            current.append(value[i:i + 2])
            i += 2
            continue
        if value[i] == sep:
            parts.append("".join(current))
            current = []
            i += 1
            continue
        current.append(value[i])
        i += 1
    parts.append("".join(current))
    return parts


def parse_property_line(line):
    colon = line.find(":")
    if colon == -1:
        return None
    head, raw_value = line[:colon], line[colon + 1:]
    segments = head.split(";")
    name = segments[0]
    if "." in name:
        name = name.split(".", 1)[1]
    name = name.upper()
    params = {}
    for segment in segments[1:]:
        if "=" in segment:
            key, val = segment.split("=", 1)
            params.setdefault(key.upper(), []).extend(val.split(","))
        elif segment:
            params.setdefault("TYPE", []).append(segment)
    return name, params, raw_value


def type_label(params):
    types = params.get("TYPE")
    if not types:
        return None
    non_pref = [t for t in types if t.upper() != "PREF"]
    return (non_pref[0] if non_pref else types[0]).lower()


def parse_vcard_properties(text):
    properties = []
    for line in unfold_lines(text):
        upper = line.upper()
        if upper in ("BEGIN:VCARD", "END:VCARD") or upper.startswith("VERSION:"):
            continue
        parsed = parse_property_line(line)
        if parsed:
            properties.append(parsed)
    return properties


def normalize_vcard(text, href=None, etag=None):
    result = {
        "found": True,
        "uid": None,
        "href": href,
        "etag": etag,
        "displayName": None,
        "givenName": None,
        "familyName": None,
        "middleName": None,
        "namePrefix": None,
        "nameSuffix": None,
        "nickname": None,
        "emails": [],
        "phones": [],
        "addresses": [],
        "organizations": [],
        "notes": None,
        "birthday": None,
        "urls": [],
        "role": None,
        "categories": [],
        "photoBase64": None,
        "photoType": None,
    }
    org_name = org_department = org_title = None

    for name, params, raw_value in parse_vcard_properties(text):
        if name == "PHOTO":
            # Do not unescape to avoid corrupting image bytes.
            result["photoBase64"] = raw_value
            result["photoType"] = (params.get("TYPE") or [None])[0]
            continue
        value = unescape_value(raw_value)
        if name == "UID":
            result["uid"] = value
        elif name == "FN":
            result["displayName"] = value
        elif name == "N":
            parts = [unescape_value(p) or None for p in split_unescaped(raw_value, ";")]
            parts += [None] * (5 - len(parts))
            result["familyName"], result["givenName"], result["middleName"], result["namePrefix"], result["nameSuffix"] = parts[:5]
        elif name == "NICKNAME":
            result["nickname"] = value
        elif name == "EMAIL":
            result["emails"].append({"value": value, "type": type_label(params)})
        elif name == "TEL":
            result["phones"].append({"value": value, "type": type_label(params)})
        elif name == "ADR":
            parts = [unescape_value(p) or None for p in split_unescaped(raw_value, ";")]
            parts += [None] * (7 - len(parts))
            _po_box, _extended, street, city, region, postal, country = parts[:7]
            result["addresses"].append({
                "streetAddress": street, "city": city, "region": region,
                "postalCode": postal, "country": country, "type": type_label(params),
            })
        elif name == "ORG":
            parts = [unescape_value(p) or None for p in split_unescaped(raw_value, ";")]
            org_name = parts[0] if parts else None
            org_department = parts[1] if len(parts) > 1 else None
        elif name == "TITLE":
            org_title = value
        elif name == "ROLE":
            result["role"] = value
        elif name == "NOTE":
            result["notes"] = value
        elif name == "BDAY":
            result["birthday"] = value
        elif name == "URL":
            result["urls"].append({"value": value, "type": type_label(params)})
        elif name == "CATEGORIES":
            result["categories"] = [unescape_value(p) for p in split_unescaped(raw_value, ",")]

    if org_name or org_department or org_title:
        result["organizations"] = [{"name": org_name, "department": org_department, "title": org_title, "type": None}]

    return result


def not_found(uid=None, href=None):
    return {"found": False, "uid": uid, "href": href}


def parse_multistatus_vcards(text, base_url):
    root = ET.fromstring(text)
    contacts = []
    for response in root.findall("d:response", NS):
        href_el = response.find("d:href", NS)
        propstat = response.find("d:propstat", NS)
        if href_el is None or propstat is None:
            continue
        status_el = propstat.find("d:status", NS)
        if status_el is not None and status_el.text and " 200 " not in status_el.text:
            continue
        prop = propstat.find("d:prop", NS)
        if prop is None:
            continue
        etag_el = prop.find("d:getetag", NS)
        data_el = prop.find("c:address-data", NS)
        if data_el is None or not data_el.text:
            continue
        href = urllib.parse.urljoin(base_url, href_el.text)
        etag = etag_el.text if etag_el is not None else None
        contacts.append(normalize_vcard(data_el.text, href=href, etag=etag))
    return contacts


def fold_line(line):
    if len(line) <= 75:
        return line
    parts = [line[:75]]
    rest = line[75:]
    while rest:
        parts.append(" " + rest[:74])
        rest = rest[74:]
    return "\r\n".join(parts)


def vcard_property(name, value, type_value=None):
    if not value:
        return None
    params = f";TYPE={type_value.upper()}" if type_value else ""
    return fold_line(f"{name}{params}:{escape_value(value)}")


def birthday_value(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        month, day, year = value.get("month"), value.get("day"), value.get("year")
        if not month or not day:
            raise ContactsError("birthday object requires month and day.")
        prefix = f"{int(year):04d}" if year else "--"
        return f"{prefix}-{int(month):02d}-{int(day):02d}"
    raise ContactsError('birthday must be a "YYYY-MM-DD" string or {year, month, day} object.')


def build_vcard(data, uid):
    given, family = data.get("given_name") or "", data.get("family_name") or ""
    middle, prefix, suffix = data.get("middle_name") or "", data.get("name_prefix") or "", data.get("name_suffix") or ""
    organizations = data.get("organizations") or []

    display_name = data.get("display_name")
    if not display_name:
        name_parts = " ".join(p for p in (given, family) if p)
        display_name = name_parts or (organizations[0].get("name") if organizations else None) or "New Contact"

    lines = ["BEGIN:VCARD", "VERSION:3.0"]
    lines.append(fold_line("N:" + ";".join(escape_value(p) for p in (family, given, middle, prefix, suffix))))
    lines.append(fold_line(f"FN:{escape_value(display_name)}"))
    if data.get("nickname"):
        lines.append(fold_line(f"NICKNAME:{escape_value(data['nickname'])}"))

    for email in data.get("emails") or []:
        prop = vcard_property("EMAIL", email.get("value"), email.get("type"))
        if prop:
            lines.append(prop)
    for phone in data.get("phones") or []:
        prop = vcard_property("TEL", phone.get("value"), phone.get("type"))
        if prop:
            lines.append(prop)
    for address in data.get("addresses") or []:
        components = (address.get(k) or "" for k in ("streetAddress", "city", "region", "postalCode", "country"))
        adr_value = ";;" + ";".join(escape_value(c) for c in components)
        type_param = f";TYPE={address['type'].upper()}" if address.get("type") else ""
        lines.append(fold_line(f"ADR{type_param}:{adr_value}"))
    if organizations:
        org = organizations[0]
        if org.get("name") or org.get("department"):
            lines.append(fold_line("ORG:" + ";".join(escape_value(org.get(k) or "") for k in ("name", "department"))))
        if org.get("title"):
            lines.append(fold_line(f"TITLE:{escape_value(org['title'])}"))
    if data.get("role"):
        lines.append(fold_line(f"ROLE:{escape_value(data['role'])}"))
    if data.get("notes"):
        lines.append(fold_line(f"NOTE:{escape_value(data['notes'])}"))
    bday = birthday_value(data.get("birthday"))
    if bday:
        lines.append(f"BDAY:{bday}")
    for url in data.get("urls") or []:
        prop = vcard_property("URL", url.get("value"), url.get("type"))
        if prop:
            lines.append(prop)
    categories = data.get("categories") or []
    if categories:
        lines.append(fold_line("CATEGORIES:" + ",".join(escape_value(c) for c in categories)))
    photo_base64 = data.get("photo_base64")
    if photo_base64:
        photo_type = (data.get("photo_type") or "JPEG").upper()
        # Raw base64 (RFC 4648 alphabet only) needs no escaping, and must not
        # be run through escape_value, which could corrupt it if it ever did.
        lines.append(fold_line(f"PHOTO;ENCODING=b;TYPE={photo_type}:{photo_base64}"))

    lines.append(f"UID:{uid}")
    lines.append("END:VCARD")
    return "\r\n".join(lines) + "\r\n"


def normalized_to_write_dict(contact):
    return {
        "display_name": contact.get("displayName"),
        "given_name": contact.get("givenName"),
        "family_name": contact.get("familyName"),
        "middle_name": contact.get("middleName"),
        "name_prefix": contact.get("namePrefix"),
        "name_suffix": contact.get("nameSuffix"),
        "nickname": contact.get("nickname"),
        "emails": contact.get("emails"),
        "phones": contact.get("phones"),
        "addresses": contact.get("addresses"),
        "organizations": contact.get("organizations"),
        "role": contact.get("role"),
        "notes": contact.get("notes"),
        "birthday": contact.get("birthday"),
        "urls": contact.get("urls"),
        "categories": contact.get("categories"),
        "photo_base64": contact.get("photoBase64"),
        "photo_type": contact.get("photoType"),
    }


def merge_write_dict(base, updates):
    merged = dict(base)
    for key, value in updates.items():
        if value is not None:
            merged[key] = value
    return merged


# Fields always kept regardless of a `fields` filter, since callers need
# them to identify/re-select a contact in a follow-up call.
IDENTITY_FIELDS = {"found", "uid", "href", "etag", "displayName"}
PHOTO_FIELDS = {"photoBase64", "photoType"}


def project_contact(contact, fields=None, include_photos=False):
    """Trim a full contact dict down to what the caller asked for.

    Photos (embedded as base64 in the vCard, unlike Google's lightweight
    photo URLs) are the single biggest contributor to iCloud response size,
    so they're excluded by default even when `fields` isn't given; pass
    include_photos=True or list "photoBase64"/"photoType" in `fields` to
    get them back.
    """
    if not contact:
        return contact
    if fields is None:
        keys = set(contact.keys())
        if not include_photos:
            keys -= PHOTO_FIELDS
    else:
        keys = IDENTITY_FIELDS | set(fields)
        if include_photos:
            keys |= PHOTO_FIELDS
    return {key: value for key, value in contact.items() if key in keys}


def fetch_all_contacts():
    """Internal: every contact, full-fidelity, in one CardDAV round trip."""
    text, final_url = report_on_addressbook(LIST_ALL_REPORT_BODY)
    return parse_multistatus_vcards(text, final_url)


def list_contacts(limit=None, offset=0, fields=None, include_photos=False):
    contacts = fetch_all_contacts()
    total = len(contacts)
    page = contacts[offset:offset + limit] if limit else contacts[offset:]
    results = [project_contact(c, fields, include_photos) for c in page]
    return {"total": total, "offset": offset, "count": len(results), "results": results}


def search_contacts(query, limit=10, fields=None, include_photos=False):
    normalized_query = query.lower()

    def matches(contact):
        haystacks = [contact.get("displayName"), contact.get("givenName"), contact.get("familyName"), contact.get("notes")]
        haystacks += [e.get("value") for e in contact.get("emails") or []]
        haystacks += [p.get("value") for p in contact.get("phones") or []]
        return any(h and normalized_query in h.lower() for h in haystacks)

    # Match against full contacts (notes/emails/phones are needed regardless
    # of what the caller wants back), then project only the results returned.
    matched = [c for c in fetch_all_contacts() if matches(c)][:limit]
    results = [project_contact(c, fields, include_photos) for c in matched]
    return {"query": query, "count": len(results), "results": results}


def get_contact(uid=None, href=None):
    """Internal full-fidelity fetch. Used directly by update/delete/photo
    operations, which need every field to merge correctly on write — do not
    add fields/include_photos filtering here; project at the call site
    instead (see get_contact_view) so those internal callers are unaffected.
    """
    if href:
        status, headers, text, _ = carddav_request("GET", href, raise_on_error=False)
        if status != 200:
            return not_found(uid=uid, href=href)
        return normalize_vcard(text, href=href, etag=headers.get("ETag") or headers.get("Etag"))

    if not uid:
        raise ContactsError("Provide either uid or href.")
    text, final_url = report_on_addressbook(UID_QUERY_BODY_TEMPLATE.format(uid=xml_escape(uid)))
    matches = parse_multistatus_vcards(text, final_url)
    return matches[0] if matches else not_found(uid=uid)


def get_contact_view(uid=None, href=None, fields=None, include_photos=False):
    return project_contact(get_contact(uid=uid, href=href), fields, include_photos)


def bulk_get_contacts(uids=None, hrefs=None, continue_on_error=True, fields=None, include_photos=False):
    selectors = [{"uid": u} for u in (uids or [])] + [{"href": h} for h in (hrefs or [])]
    if not selectors:
        raise ContactsError("Provide at least one uid or href in uids/hrefs.")
    results = []
    for selector in selectors:
        try:
            contact = get_contact(uid=selector.get("uid"), href=selector.get("href"))
            results.append({
                "selector": selector,
                "succeeded": bool(contact.get("found")),
                "contact": project_contact(contact, fields, include_photos),
            })
        except Exception as error:
            results.append({"selector": selector, "succeeded": False, "error": str(error)})
        if not results[-1]["succeeded"] and not continue_on_error:
            break
    return summarize(results, selectors)


def create_contact(data):
    uid = data.get("uid") or str(uuid.uuid4())
    href = urllib.parse.urljoin(get_addressbook_url(), f"{uid}.vcf")
    vcard_text = build_vcard(data, uid)
    status, headers, text, _ = carddav_request(
        "PUT", href, body=vcard_text,
        headers={"Content-Type": "text/vcard; charset=utf-8", "If-None-Match": "*"},
        raise_on_error=False,
    )
    if status not in (200, 201, 204):
        raise ContactsError(f"iCloud create failed: {status} {text[:300] if text else ''}")
    result = normalize_vcard(vcard_text, href=href, etag=headers.get("ETag") or headers.get("Etag"))
    result["uid"] = uid
    return result


def bulk_create_contacts(contacts, continue_on_error=True):
    if not contacts:
        raise ContactsError("Provide at least one contact in contacts.")
    results = []
    for item in contacts:
        try:
            results.append({"succeeded": True, "contact": create_contact(item)})
        except Exception as error:
            results.append({"succeeded": False, "error": str(error)})
            if not continue_on_error:
                break
    return summarize(results, contacts)


def update_contact(data, uid=None, href=None):
    existing = get_contact(uid=uid, href=href)
    if not existing.get("found"):
        raise ContactsError(f"Contact not found: uid={uid!r} href={href!r}")

    merged = merge_write_dict(normalized_to_write_dict(existing), data)
    resolved_uid = existing.get("uid") or uid
    vcard_text = build_vcard(merged, resolved_uid)
    request_headers = {"Content-Type": "text/vcard; charset=utf-8"}
    if existing.get("etag"):
        request_headers["If-Match"] = existing["etag"]
    status, headers, text, _ = carddav_request("PUT", existing["href"], body=vcard_text, headers=request_headers, raise_on_error=False)
    if status not in (200, 201, 204):
        raise ContactsError(f"iCloud update failed: {status} {text[:300] if text else ''}")
    result = normalize_vcard(vcard_text, href=existing["href"], etag=headers.get("ETag") or headers.get("Etag") or existing.get("etag"))
    result["uid"] = resolved_uid
    return result


def bulk_update_contacts(updates, continue_on_error=True):
    if not updates:
        raise ContactsError("Provide at least one update in updates.")
    for update in updates:
        if not update.get("uid") and not update.get("href"):
            raise ContactsError("Each update requires uid or href.")
    results = []
    for item in updates:
        try:
            results.append({"succeeded": True, "contact": update_contact(item, uid=item.get("uid"), href=item.get("href"))})
        except Exception as error:
            results.append({"succeeded": False, "uid": item.get("uid"), "href": item.get("href"), "error": str(error)})
            if not continue_on_error:
                break
    return summarize(results, updates)


def delete_contact(uid=None, href=None):
    existing = get_contact(uid=uid, href=href)
    if not existing.get("found"):
        raise ContactsError(f"Contact not found: uid={uid!r} href={href!r}")
    request_headers = {"If-Match": existing["etag"]} if existing.get("etag") else {}
    status, _headers, text, _ = carddav_request("DELETE", existing["href"], headers=request_headers, raise_on_error=False)
    if status not in (200, 204):
        raise ContactsError(f"iCloud delete failed: {status} {text[:300] if text else ''}")
    return {"deleted": True, "uid": existing.get("uid"), "href": existing["href"]}


def bulk_delete_contacts(uids=None, hrefs=None, continue_on_error=True):
    selectors = [{"uid": u} for u in (uids or [])] + [{"href": h} for h in (hrefs or [])]
    if not selectors:
        raise ContactsError("Provide at least one uid or href in uids/hrefs.")
    results = []
    for selector in selectors:
        try:
            response = delete_contact(uid=selector.get("uid"), href=selector.get("href"))
            results.append({"selector": selector, "succeeded": True, "response": response})
        except Exception as error:
            results.append({"selector": selector, "succeeded": False, "error": str(error)})
            if not continue_on_error:
                break
    return summarize(results, selectors)


PHOTO_TYPE_BY_EXTENSION = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".gif": "GIF"}


def guess_photo_type(path):
    return PHOTO_TYPE_BY_EXTENSION.get(Path(path).suffix.lower(), "JPEG")


def set_contact_photo(photo_path, uid=None, href=None, photo_type=None):
    photo_bytes = Path(photo_path).read_bytes()
    photo_base64 = base64.b64encode(photo_bytes).decode("ascii")
    return update_contact(
        {"photo_base64": photo_base64, "photo_type": photo_type or guess_photo_type(photo_path)},
        uid=uid, href=href,
    )


def delete_contact_photo(uid=None, href=None):
    # An empty string (not None) overrides the existing photo in the merge,
    # so build_vcard's `if photo_base64:` check omits the PHOTO property.
    return update_contact({"photo_base64": "", "photo_type": None}, uid=uid, href=href)


def summarize(results, attempted_items):
    return {
        "attempted": len(attempted_items),
        "succeeded": sum(1 for r in results if r["succeeded"]),
        "failed": sum(1 for r in results if not r["succeeded"]),
        "results": results,
    }


def carddav_request_cmd(args):
    url = args.url or get_addressbook_url()
    request_headers = {"Content-Type": args.content_type} if args.body else None
    status, headers, text, final_url = carddav_request(
        args.method, url, body=args.body, headers=request_headers, depth=args.depth, raise_on_error=False
    )
    return {"status": status, "url": final_url, "headers": headers, "body": text}


def json_value(value):
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise argparse.ArgumentTypeError(f"invalid JSON: {error.msg}") from error


CONTACT_JSON_HELP = (
    "JSON object with any of: display_name, given_name, family_name, middle_name, "
    "name_prefix, name_suffix, nickname (str); emails (list of {value, type}); "
    "phones (list of {value, type}); addresses (list of {streetAddress, city, "
    "region, postalCode, country, type}); organizations (list of {name, "
    "department, title}); role (str); notes (str); birthday (\"YYYY-MM-DD\", "
    "\"--MM-DD\" for no year, or {year, month, day}); urls (list of {value, "
    "type}); categories (list of strings, i.e. tags/labels). Photos are not "
    "settable here; use set-contact-photo."
)


def main():
    parser = argparse.ArgumentParser(description="Small iCloud CardDAV contacts helper.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    get = sub.add_parser("get-contact", help="Get one contact by uid or href.")
    get.add_argument("--uid")
    get.add_argument("--href")
    get.add_argument("--fields", type=json_value, help="JSON array of field names to include; omit for all except photos.")
    get.add_argument("--include-photos", action=argparse.BooleanOptionalAction, default=False)

    bulk_get = sub.add_parser("bulk-get-contacts", help="Get multiple contacts in one call.")
    bulk_get.add_argument("--uids", type=json_value, default="[]")
    bulk_get.add_argument("--hrefs", type=json_value, default="[]")
    bulk_get.add_argument("--continue-on-error", action=argparse.BooleanOptionalAction, default=True)
    bulk_get.add_argument("--fields", type=json_value, help="JSON array of field names to include; omit for all except photos.")
    bulk_get.add_argument("--include-photos", action=argparse.BooleanOptionalAction, default=False)

    listc = sub.add_parser("list-contacts", help="List all contacts.")
    listc.add_argument("--limit", type=int)
    listc.add_argument("--offset", type=int, default=0)
    listc.add_argument("--fields", type=json_value, help="JSON array of field names to include; omit for all except photos.")
    listc.add_argument("--include-photos", action=argparse.BooleanOptionalAction, default=False)

    search = sub.add_parser("search-contacts", help="Search contacts by name, email, phone, or notes.")
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--fields", type=json_value, help="JSON array of field names to include; omit for all except photos.")
    search.add_argument("--include-photos", action=argparse.BooleanOptionalAction, default=False)

    create = sub.add_parser("create-contact", help="Create a contact.")
    create.add_argument("--contact", required=True, type=json_value, help=CONTACT_JSON_HELP)

    bulk_create = sub.add_parser("bulk-create-contacts", help="Create multiple contacts in one call.")
    bulk_create.add_argument("--contacts", required=True, type=json_value, help=f"JSON array of contact objects. Each: {CONTACT_JSON_HELP}")
    bulk_create.add_argument("--continue-on-error", action=argparse.BooleanOptionalAction, default=True)

    update = sub.add_parser("update-contact", help="Update a contact by uid or href. Omitted fields keep their existing values.")
    update.add_argument("--uid")
    update.add_argument("--href")
    update.add_argument("--contact", required=True, type=json_value, help=CONTACT_JSON_HELP)

    bulk_update = sub.add_parser("bulk-update-contacts", help="Update multiple contacts in one call.")
    bulk_update.add_argument(
        "--updates", required=True, type=json_value,
        help=f"JSON array of objects, each with uid or href plus any fields to change: {CONTACT_JSON_HELP}",
    )
    bulk_update.add_argument("--continue-on-error", action=argparse.BooleanOptionalAction, default=True)

    delete = sub.add_parser("delete-contact", help="Delete a contact by uid or href.")
    delete.add_argument("--uid")
    delete.add_argument("--href")

    bulk_delete = sub.add_parser("bulk-delete-contacts", help="Delete multiple contacts in one call.")
    bulk_delete.add_argument("--uids", type=json_value, default="[]")
    bulk_delete.add_argument("--hrefs", type=json_value, default="[]")
    bulk_delete.add_argument("--continue-on-error", action=argparse.BooleanOptionalAction, default=True)

    raw = sub.add_parser("carddav-request", help="Run a raw CardDAV/WebDAV request (advanced).")
    raw.add_argument("--method", required=True)
    raw.add_argument("--url", help="Absolute URL; defaults to the discovered addressbook collection.")
    raw.add_argument("--body")
    raw.add_argument("--depth")
    raw.add_argument("--content-type", default="application/xml; charset=utf-8")

    sub.add_parser("discover", help="Force addressbook rediscovery and print the collection URL.")

    set_photo = sub.add_parser("set-contact-photo", help="Set a contact's photo from a local file.")
    set_photo.add_argument("--uid")
    set_photo.add_argument("--href")
    set_photo.add_argument("--photo-path", required=True, help="Path to an image file readable by this process.")
    set_photo.add_argument("--photo-type", help="JPEG/PNG/GIF; guessed from the file extension when omitted.")

    delete_photo = sub.add_parser("delete-contact-photo", help="Delete a contact's photo.")
    delete_photo.add_argument("--uid")
    delete_photo.add_argument("--href")

    args = parser.parse_args()

    try:
        if args.cmd == "get-contact":
            result = get_contact_view(uid=args.uid, href=args.href, fields=args.fields, include_photos=args.include_photos)
        elif args.cmd == "bulk-get-contacts":
            result = bulk_get_contacts(args.uids, args.hrefs, args.continue_on_error, args.fields, args.include_photos)
        elif args.cmd == "list-contacts":
            result = list_contacts(args.limit, args.offset, args.fields, args.include_photos)
        elif args.cmd == "search-contacts":
            result = search_contacts(args.query, args.limit, args.fields, args.include_photos)
        elif args.cmd == "create-contact":
            result = create_contact(args.contact)
        elif args.cmd == "bulk-create-contacts":
            result = bulk_create_contacts(args.contacts, args.continue_on_error)
        elif args.cmd == "update-contact":
            result = update_contact(args.contact, uid=args.uid, href=args.href)
        elif args.cmd == "bulk-update-contacts":
            result = bulk_update_contacts(args.updates, args.continue_on_error)
        elif args.cmd == "delete-contact":
            result = delete_contact(uid=args.uid, href=args.href)
        elif args.cmd == "bulk-delete-contacts":
            result = bulk_delete_contacts(args.uids, args.hrefs, args.continue_on_error)
        elif args.cmd == "carddav-request":
            result = carddav_request_cmd(args)
        elif args.cmd == "discover":
            result = {"addressbook_url": get_addressbook_url(force=True)}
        elif args.cmd == "set-contact-photo":
            result = set_contact_photo(args.photo_path, uid=args.uid, href=args.href, photo_type=args.photo_type)
        elif args.cmd == "delete-contact-photo":
            result = delete_contact_photo(uid=args.uid, href=args.href)
    except ContactsError as error:
        print(json.dumps({"error": str(error)}, indent=2), file=sys.stderr)
        raise SystemExit(1) from error

    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
