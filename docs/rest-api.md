<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# REST API

For things that don't speak MCP: scripts, scheduled jobs, phone shortcuts, Home Assistant. They send and get plain JSON.

**It can still change** until the beta ends. After that, whatever would break a script gets a new address, `/api/v2`.

## Turning it on

Set `AWARENESS_REST_ENABLED=true`. It also needs `AWARENESS_AUTH_REQUIRED=true`, so that only someone with a key gets in.

Give each script its own key, so you can cancel one without touching the others: see [named keys](auth-setup.md#mcp-awareness-token). The key can do all that an agent can do with your entries, through this API and through MCP. Keep it where you keep passwords.

## Calls

The address starts like the one your agents use, with `/api/v1` in place of `/mcp`. If yours is `https://example.com/my-secret/mcp`, use `https://example.com/my-secret/api/v1`.

| Call | What it does | Needs | Same as the tool |
|---|---|---|---|
| `POST /notes` | Saves something for good | `source`, `tags`, `description` | `remember` |
| `POST /context` | Saves something for a while, 30 days unless you set `expires_days` | `source`, `tags`, `description` | `add_context` |
| `POST /reminders` | Adds a reminder or something to do | `source`, `tags`, `goal` | `remind` |
| `POST /status` | Says how a system is doing | `source`, `tags`, `metrics` | `report_status` |
| `POST /alerts` | Reports a problem, or that it's over | `source`, `tags`, `alert_id`, `level`, `alert_type`, `message` | `report_alert` |
| `GET /alerts` | Lists the open alerts | | `get_alerts` |
| `GET /briefing` | What needs attention now | | `get_briefing` |

The other fields are the tool's own. With `POST`, send a JSON object and the header `Content-Type: application/json`. With `GET`, put them in the address: `/alerts?source=nas&limit=5`.

Like the tool, `GET /briefing` also marks reminders that are due as delivered.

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

Report a problem. When it's over, send the same with `"resolved": true`:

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
| 401 | No key, or one that doesn't work |
| 404 | No such address |
| 405, 415 | The wrong method, or not sent as JSON |
| 409 | It clashes with an entry you already have |
| 413 | More than 4 MB |
| 429 | Too many requests at once, or too many keys that don't work: wait, then try again |
| 500 | Something broke on the server; its log says what |
| 503 | The server can't do it right now: try again |

401, 429 and some 503 replies come from the sign-in check, before the API, and look different: `{"error": "…"}`. Go by the status.
