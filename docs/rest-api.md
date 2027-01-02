<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# REST API

For things that don't speak MCP: scripts, scheduled jobs, phone shortcuts, Home Assistant. They send and get plain JSON.

**It can still change** until the beta ends. After that, whatever would break a script gets a new address, `/api/v2`.

## Turning it on

Set `AWARENESS_REST_ENABLED=true`. It also needs `AWARENESS_AUTH_REQUIRED=true`, so that only someone with a key gets in.

Give each script its own key, so you can cancel one without touching the others: see [named keys](auth-setup.md#mcp-awareness-token). The key can do all that an agent can do with your entries, through this API and through MCP. Keep it where you keep passwords.

**A key stops working after 90 days** unless you choose another time when you make it, for example with `--expires 365d`. The script then gets a 401 until you give it a new key.

## Calls

The address starts like the one your agents use, with `/api/v1` in place of `/mcp`. If yours is `https://example.com/my-secret/mcp`, use `https://example.com/my-secret/api/v1`.

| Call | What it does | Needs | Same as the tool |
|---|---|---|---|
| `POST /notes` | Saves something for good | `source`, `tags`, `description` | `remember` |
| `POST /context` | Saves something for a while, 30 days unless you set `expires_days` | `source`, `tags`, `description` | `add_context` |
| `POST /reminders` | Adds a reminder or something to do | `source`, `tags`, `goal` | `remind` |
| `POST /status` | Says how a system is doing | `source`, `tags`, `metrics` | `report_status` |
| `POST /alerts` | Reports a problem, or that it's over (`"resolved": true`). If there's no such alert, nothing is saved, and `action` is `nothing_to_resolve` | `source`, `tags`, `alert_id`, `level`, `alert_type`, `message` | `report_alert` |
| `GET /alerts` | Lists the open alerts | | `get_alerts` |
| `GET /reminders` | Lists the reminders, or only one with `entry_id` | | `get_intentions` |
| `GET /briefing` | What needs attention now | | `get_briefing` |

The most useful fields you can add:

| Field | For | What it does |
|---|---|---|
| `deliver_at` | reminders | When to bring it up, like `2027-01-15T09:00:00-06:00`. **Without it, it's a to-do that never comes up by itself** |
| `urgency` | reminders | `low`, `normal` or `high` |
| `constraints` | reminders | Anything to keep in mind, like "under $50" |
| `related_ids` | notes, context, reminders | A list of the IDs of entries this one is linked to. Every save answers with the new entry's `id` |
| `content` | notes | The full text, or any JSON. `description` is then its summary |
| `logical_key` | notes | A name for the note. Sending the same `source` and `logical_key` again replaces it instead of adding another |
| `expires_days` | context | How many days to keep it |
| `ttl_sec` | status | Report again within this many seconds, or the system shows as out of date. 120 unless you set it |
| `details`, `diagnostics`, `metric` | alerts | More about the problem, and what it's about, like `cpu_pct` |
| `source`, `since`, `limit`, `offset`, `mode` | `GET /alerts` | Which alerts to list, and how many: 100 at once unless you set `limit`, and never more than 200. If `has_more` is true in the reply, there are more: ask again with an `offset` that is the reply's `offset` plus its `limit`. `mode=list` is shorter |
| `state`, `source`, `tags`, `limit`, `offset`, `mode` | `GET /reminders` | Which reminders to list, and how many, as for alerts. `state` is `pending`, `fired` (due), `active`, `completed`, `snoozed` or `cancelled`; without it, you get all of them, finished ones too. `tags` is a list: `tags=["home"]` |

In an alert, `level` is `warning` or `critical`, and `alert_type` is `threshold`, `structural` or `baseline`.

With `POST`, send a JSON object and the header `Content-Type: application/json`. With `GET`, put them in the address: `/alerts?source=nas&limit=5`. A `+` in a time has to be written as `%2B` there; a time ending in `Z` has none.

Like the tool, `GET /briefing` also marks reminders that are due as delivered. It lists at most 5 of them, with at most 100 characters of each one's `goal` (600 for notices from the server itself), and `goal_cut` if there's more. For all of it: `/reminders?entry_id=<id>`. It lists at most 20 sources, the worst first, with up to 200 characters of each one's worst alert, and counts the others in `sources_note`.

## Examples

Save a note:

```bash
curl https://example.com/my-secret/api/v1/notes \
  -H "Authorization: Bearer $AWARENESS_KEY" \
  -H "Content-Type: application/json" \
  -d '{"source": "nas", "tags": ["nas"], "description": "Replaced the disk in bay 2"}'
```

```json
{"status":"ok","id":"a0a52cfa-bd9b-41cb-813d-cd1787af44ce"}
```

A reminder for a certain time, sent to `/reminders`:

```json
{"source": "home", "tags": ["home"], "goal": "Change the furnace filter", "deliver_at": "2027-01-15T09:00:00-06:00"}
```

Report a problem to `/alerts`. When it's over, send the same with `"resolved": true`:

```json
{
  "source": "nas",
  "tags": ["nas"],
  "alert_id": "disk-space",
  "level": "warning",
  "alert_type": "threshold",
  "message": "The disk is 91% full"
}
```

**Home Assistant**, in `configuration.yaml`, with `awareness_auth: "Bearer awareness_…"` in `secrets.yaml`:

```yaml
rest_command:
  awareness_note:
    url: https://example.com/my-secret/api/v1/notes
    method: post
    headers:
      authorization: !secret awareness_auth
    content_type: "application/json"
    payload: '{"source": "home", "tags": ["homeassistant"], "description": {{ text | tojson }}}'
```

An automation then calls `rest_command.awareness_note` with `text`.

**A shortcut on an iPhone:** add the action *Get Contents of URL*. Set the method to POST, add the header `Authorization` with `Bearer` and your key, and choose JSON as the request body. Add `source` and `description` as text and `tags` as an array. The key is stored in the shortcut, so don't share it.

## Errors

```json
{"status":"error","error":{"code":"invalid_parameter","message":"Unknown: tag. Known: …","retryable":false}}
```

| Status | What it means |
|---|---|
| 400 | Something in the request is wrong; `message` says what |
| 401 | No key, or one that has expired, was canceled or is wrong |
| 403 | You signed in, but this server has no user for you |
| 404 | No such address, or the API is off |
| 405, 415 | The wrong method, or not sent as JSON |
| 409 | It clashes with an entry you already have |
| 413 | More than 4 MB |
| 429 | Too many requests at once, or too many keys that don't work: wait, then try again |
| 500 | Something broke on the server; its log says what |
| 503 | The server can't do it right now. Try again if `retryable` is true or missing. If it's false, the entry may have been saved: check first, or you could have it twice. A note with a `logical_key` can always be sent again |

Some replies come from before the API and look different: those of the sign-in check are `{"error": "…"}`, and a wrong address can be plain text. Go by the status.
