# icloud-contacts-mcp

MCP server exposing iCloud Contacts over Streamable HTTP.

Apple has no REST API for Contacts, so this talks CardDAV directly
(RFC 6352) and reads/writes vCard 3.0 (RFC 6350) — the same protocol Apple's
own Contacts app and other CardDAV clients use.

## Setup

1. Enable two-factor authentication on the Apple ID (required), then
   generate an app-specific password at
   [appleid.apple.com](https://appleid.apple.com) (Sign-In and Security ->
   App-Specific Passwords). Do not use the account password.
2. `cp icloud-contacts.env.example icloud-contacts.env` and fill in
   `ICLOUD_APPLE_ID` and `ICLOUD_APP_SPECIFIC_PASSWORD`.
3. `docker compose up -d --build`

## Verify

```bash
curl -s http://localhost:5096/healthz
```

This server has no built-in authentication. If you expose it beyond
localhost, put it behind your own auth layer (reverse proxy, VPN, etc.)
before pointing an MCP client at it.

## Tools

- `icloud_contacts_get_contact`: fetch one contact by `uid` or `href`.
- `icloud_contacts_bulk_get_contacts`: fetch multiple contacts by `uid`/`href` in one call.
- `icloud_contacts_list_contacts`: list contacts in one CardDAV round trip, with `limit`/`offset` paging.
- `icloud_contacts_search_contacts`: search by name, email, phone, or notes (client-side match over the full contact list).
- `icloud_contacts_create_contact` / `icloud_contacts_bulk_create_contacts`: create contacts.
- `icloud_contacts_update_contact` / `icloud_contacts_bulk_update_contacts`: update contacts; omitted fields keep their existing values.
- `icloud_contacts_delete_contact` / `icloud_contacts_bulk_delete_contacts`: delete contacts.
- `icloud_contacts_set_contact_photo` / `icloud_contacts_delete_contact_photo`: set or clear a contact's photo, from a local file path or base64 content.
- `icloud_contacts_carddav_request`: raw CardDAV/WebDAV escape hatch for anything not wrapped above.

All bulk tools accept `continue_on_error` (default `true`) and return a
per-contact success/failure summary instead of aborting on the first error.
CardDAV has no native batch endpoints (unlike Google's People API), so bulk
tools issue one request per contact under the hood — the token savings is
in collapsing what would be N tool calls from the LLM into one.

Contact fields (used by create/update, all optional): `display_name`,
`given_name`, `family_name`, `middle_name`, `name_prefix`, `name_suffix`,
`nickname`; `emails`/`phones` (list of `{value, type}`); `addresses` (list
of `{streetAddress, city, region, postalCode, country, type}`);
`organizations` (list of `{name, department, title}`); `role`; `notes`;
`birthday` (`"YYYY-MM-DD"`, `"--MM-DD"` for no year, or `{year, month,
day}`); `urls` (list of `{value, type}`); `categories` (list of strings,
i.e. tags/labels). Photos are set separately via `set_contact_photo` since
CardDAV embeds them as base64 inside the vCard itself.

Because CardDAV always replaces the whole vCard on write, `update_contact`
fetches the current contact first and merges your fields into it — this is
what makes "omitted fields keep their existing values" true despite there
being no partial-update primitive at the protocol level.

### Photos and field selection

Every contact's photo is embedded as base64 directly in its vCard (unlike
Google, which only ever returns a lightweight photo URL), so it's usually
the single largest part of a contact record. `list_contacts`,
`search_contacts`, `get_contact`, and `bulk_get_contacts` all exclude
photos by default — pass `include_photos=true` to get them back. They also
accept `fields` (e.g. `["displayName", "phones", "emails"]`) to return only
specific fields; identifiers (`uid`, `href`, `etag`, `displayName`) are
always included so a filtered result can still be used in a follow-up
call. `list_contacts` also accepts `limit`/`offset` to page through a large
address book instead of fetching everything at once.

## Notes and limitations

- The addressbook collection URL is discovered once (3 CardDAV requests)
  and cached to `.icloud-contacts-discovery.json`; it's rediscovered
  automatically if a request against the cached URL 404s.
- Custom per-field labels iCloud stores via grouped `X-ABLabel` properties
  (e.g. a phone type of "iPhone" instead of a standard `TYPE=CELL`) aren't
  correlated back to their property; standard `TYPE=` labels (home, work,
  cell, etc.) work normally.
