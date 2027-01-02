<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Authentication Setup

Awareness accepts three kinds of credentials, which can be used together:

- **Named keys** — one for each agent, script or service, made [on the site](#agents-and-their-keys) or with the CLI. Each can be revoked on its own
- **Self-signed JWT** — unnamed tokens made with the CLI, which can't be revoked. Use a named key instead where you can
- **OAuth 2.1** — external provider (WorkOS, Auth0, Cloudflare Access, Keycloak) for people, and for apps that sign in as them, like Claude Desktop

Single-user deployments behind a Cloudflare tunnel + WAF don't need either — secret path auth is sufficient. Enable authentication when you need multi-user isolation.

## Quick start

### 1. Choose your auth mode

| Mode | Use case | Setup |
|------|----------|-------|
| CLI only | Scripts, edge providers, single admin | Generate secret + named keys via CLI |
| OAuth only | Interactive AI clients, multi-user | Configure external provider |
| Both (recommended) | Full deployment | OAuth for people and their chat apps, a named key for each agent and script |

With sign-in on, the server starts only if `AWARENESS_JWT_SECRET` or `AWARENESS_OAUTH_ISSUER` is set, even if you use only named keys.

### 2. Set environment variables

```bash
# Enable auth (required for both modes)
AWARENESS_AUTH_REQUIRED=true

# Self-signed JWT (optional if using OAuth)
AWARENESS_JWT_SECRET=<your-secret>        # generate with: mcp-awareness-secret
AWARENESS_JWT_ALGORITHM=HS256             # default

# OAuth provider (optional if using self-signed only)
AWARENESS_OAUTH_ISSUER=https://your-provider.example.com
AWARENESS_OAUTH_AUDIENCE=                 # optional — expected aud claim
AWARENESS_OAUTH_JWKS_URI=                 # optional — defaults to {issuer}/.well-known/jwks.json
AWARENESS_OAUTH_USER_CLAIM=sub            # JWT claim used as owner_id
AWARENESS_OAUTH_AUTO_PROVISION=false      # auto-create users on first login
AWARENESS_OAUTH_REQUIRE_VERIFIED_EMAIL=true  # use only emails the provider says are verified

# Owner context
AWARENESS_DEFAULT_OWNER=                  # fallback owner for stdio/unauthenticated (defaults to system username)
```

### 3. Connect your client

**Claude Desktop** — Settings → Connectors → Add custom connector:
- Remote MCP server URL: `https://your-host/mcp`
- OAuth Client ID: from your provider
- OAuth Client Secret: from your provider

**Claude Code** — with a named key for each agent, so that Awareness knows which one did what:

1. Make a key [on the site](#agents-and-their-keys), or with these commands on the server. Leave out the first if the user exists already.
   ```bash
   mcp-awareness-user add alice
   mcp-awareness-agent add dev-website --user alice
   mcp-awareness-token create --user alice --agent dev-website
   ```
2. In the folder where the agent works, add Awareness to Claude Code with that key:
   ```bash
   claude mcp add --transport http awareness https://your-host/mcp --header "Authorization: Bearer <key>"
   ```

That writes the key into Claude Code's settings file. It applies to this folder or, in a git repository, to the whole repository, its worktrees included. If several agents work in the same folder or repository, or to keep keys in your computer's password store instead, use [`mcp-awareness-key`](#mcp-awareness-key).

**Claude Code** — by signing in as you, with an OAuth client from your provider. Agents that share a sign-in look like one. It asks for the client secret:
```bash
claude mcp add --transport http --client-id <client-id> --client-secret awareness https://your-host/mcp
```

## Environment variables reference

### Authentication

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_AUTH_REQUIRED` | `false` | Enable authentication on all requests |
| `AWARENESS_JWT_SECRET` | _(required for self-signed)_ | Signing secret for self-signed JWTs |
| `AWARENESS_JWT_ALGORITHM` | `HS256` | JWT signing algorithm |
| `AWARENESS_DEFAULT_OWNER` | _(system username; `awareness` in the Docker image)_ | Whose entries they are when nobody is signed in, and who gets the server's own alerts. Set it to your own user ID from the start, and you have nothing to move when you turn sign-in on |
| `AWARENESS_MAX_CONCURRENT_PER_OWNER` | `10` | How many requests one user's agents can have in progress at once, on each server process. More get a 429 |
| `AWARENESS_MAX_STREAMS_PER_OWNER` | `50` | How many listening streams one user can have open, on each server process. An agent can keep one open for as long as it's connected |

### OAuth provider

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_OAUTH_ISSUER` | _(required for OAuth)_ | OIDC issuer URL (e.g., `https://your-domain.authkit.app`) |
| `AWARENESS_OAUTH_AUDIENCE` | _(optional)_ | Expected `aud` claim — validates tokens are intended for this server |
| `AWARENESS_OAUTH_JWKS_URI` | `{issuer}/.well-known/jwks.json` | Override JWKS endpoint for non-standard providers. With this set, the server doesn't look for a userinfo endpoint, so tokens themselves need `email` and `email_verified` for people to be matched by email |
| `AWARENESS_OAUTH_USER_CLAIM` | `sub` | JWT claim to use as owner_id (`sub`, `email`, or `preferred_username`) |
| `AWARENESS_OAUTH_AUTO_PROVISION` | `false` | Auto-create user record on first valid OAuth login. If `false`, someone without a user record is refused |
| `AWARENESS_OAUTH_REQUIRE_VERIFIED_EMAIL` | `true` | Match users by email only if the provider says the email is verified |

### Server URL

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_PUBLIC_URL` | _(empty)_ | Public base URL (e.g., `https://mcpawareness.com`). Required when behind a reverse proxy or Cloudflare Tunnel so that `/.well-known/oauth-protected-resource` returns the correct `resource` URL instead of `http://localhost:8420`. |

## CLI tools

### `mcp-awareness-secret`

Generate a 256-bit JWT signing secret:

```bash
mcp-awareness-secret
# Output: URL-safe base64 secret — add to .env as AWARENESS_JWT_SECRET
```

### `mcp-awareness-agent`

Register the agents, scripts and services that act for a user. Each then gets its own keys, with `mcp-awareness-token`.

```bash
# Register an agent (--kind: ai-agent, the default, script, service or human)
mcp-awareness-agent add dev-website --user alice

# List a user's agents
mcp-awareness-agent list --user alice

# Stop all of an agent's keys from their next request on, or let them work again
mcp-awareness-agent disable dev-website --user alice
mcp-awareness-agent enable dev-website --user alice
```

A name is up to 64 lowercase letters, digits, `.`, `_` or `-`. It can't be changed, and an agent can be disabled but not deleted, so a name always means the same agent. Register every agent separately, even when several do the same job: `dev-website` and `dev-api`, not one shared `dev`. Requires `AWARENESS_DATABASE_URL`.

### `mcp-awareness-token`

**Named keys** (recommended): one for each registered agent, script or service. Each opens the user's entries, and can be revoked on its own.

```bash
# Make a key. Only the key goes to stdout, so you can pipe it into a keyring.
mcp-awareness-token create --user alice --agent dev-website --expires 90d

# List a user's keys: ID, agent, state, expiry and last use
mcp-awareness-token list --user alice

# Revoke one, by its ID. It's refused from its next request on.
mcp-awareness-token revoke <key-id> --user alice
```

| Flag for `create` | Default | Description |
|------|---------|-------------|
| `--user` | _(required)_ | User whose entries the key opens; must exist (`mcp-awareness-user add`) |
| `--agent` | _(required)_ | A registered agent's name (`mcp-awareness-agent add`) |
| `--expires` | `90d` | Lifetime (`30d`, `24h`, `90d`, etc.) |

The key is shown once; the server stores only a hash of it. It looks like `awareness_<key-id>_…`, so if you find one where it shouldn't be, its middle part is the ID to revoke. To replace one, create a second key for the same agent, switch over, then revoke the first. The commands need `AWARENESS_DATABASE_URL`. If the database doesn't answer within 5 seconds, a request with a named key gets a 503 and can be tried again.

**Too many keys that don't work.** After 20 in a minute from one address, the server refuses more named keys from it with a 429. A key that worked in the last day still works, even from that address (on a shared VPN or office network, say), and OAuth sign-in and unnamed tokens aren't affected. Any other key from there has to wait until the bad ones stop: the server's log names the address, so you can find what's sending them. Each server process counts separately, and an IPv6 address counts together with its /64 network.

**Tell the server which header holds the caller's address.** `AWARENESS_OAUTH_PROXY_IP_HEADERS` should name only a header that your own proxy always sets itself, replacing whatever the caller sent. The same setting decides whom the OAuth proxy limits and bans.

| How callers reach your server | Setting |
|------|---------|
| Cloudflare, including a tunnel | Nothing to do; or `CF-Connecting-IP` |
| Another proxy, such as nginx, that sets `X-Real-IP` | `X-Real-IP` |
| Directly, with no proxy at all | Empty |

With the wrong header, a caller can make up an address, to avoid the limit or to get someone else limited. Don't leave it empty behind a proxy: everyone would then count as one address. The same can happen in Docker without a proxy: the server may see Docker's own gateway address instead of the caller's, as it does for callers on the same machine. No value of this setting fixes that; a proxy that sets the header does. The header must hold a single address, without a port.

The limit doesn't stop a flood from thousands of addresses; for that, put a service such as Cloudflare in front.

**Unnamed tokens**, as before. They can't be listed or revoked:

```bash
mcp-awareness-token --user alice --expires 90d
```

| Flag | Default | Description |
|------|---------|-------------|
| `--user` | _(required)_ | User ID (becomes the `sub` claim / owner_id) |
| `--expires` | `30d` | Token lifetime (`30d`, `24h`, `90d`, etc.) |

Requires `AWARENESS_JWT_SECRET` environment variable.

### `mcp-awareness-key`

Keeps an agent's named key in your computer's password store: Keychain on macOS, Credential Manager on Windows, or Secret Service (GNOME Keyring, KWallet) on Linux. It runs where the agent runs and needs no database.

```bash
# Install it on that computer
uv tool install "mcp-awareness-server[keys] @ git+https://github.com/cmeans/mcp-awareness"

# See if the password store works
mcp-awareness-key check --server https://your-host/mcp

# Store a key: paste it when asked (it isn't shown), or pipe it in
mcp-awareness-key save --agent dev-website --server https://your-host/mcp

# Take it out again. It still works until you revoke it on the server.
mcp-awareness-key remove --agent dev-website --server https://your-host/mcp
```

A key is stored for one agent at one server. If Claude Code is connecting to another address, it doesn't get the key.

**Claude Code** asks for the key each time it connects:

```bash
claude mcp add-json --scope user awareness '{"type": "http", "url": "https://your-host/mcp", "headersHelper": "mcp-awareness-key headers --agent dev-website"}'
```

That's for all your folders. If you added Awareness with `claude mcp add` before, that entry still wins in its folder or repository, so Claude Code keeps connecting the old way there. Run `claude mcp remove awareness -s local` in it.

On Windows, where the shells treat quotes differently, put it into `%USERPROFILE%\.claude.json` yourself, under `mcpServers`:

```json
"awareness": {
  "type": "http",
  "url": "https://your-host/mcp",
  "headersHelper": "mcp-awareness-key headers --agent dev-website"
}
```

If you run several agents, set a variable such as `AGENT_ID` when you start each one, and use `--agent $AGENT_ID` there. That works on macOS and Linux; on Windows it's untested, so write the name out. With no key stored for an agent, Claude Code connects without one, and the server refuses it or asks you to sign in.

Any program that runs as you can read the password store. Separate keys tell agents apart, and let you revoke one; they don't keep one agent from using another's.

### `mcp-awareness-user`

User management for multi-tenant deployments:

```bash
# Add a user
mcp-awareness-user add alice --email alice@example.com --display-name "Alice" --timezone "America/Chicago"

# Set password (interactive — validates strength via zxcvbn, min 14 chars)
mcp-awareness-user set-password alice

# List active users
mcp-awareness-user list

# Remove someone's codes for the site, if they lost them (make sure it's them)
mcp-awareness-user reset-codes alice

# Give a user the entries saved before sign-in was on (only counts them without --confirm)
mcp-awareness-user claim alice --confirm

# Export user data as JSON (GDPR)
mcp-awareness-user export alice -o alice-data.json

# Delete user and all data (GDPR right to erasure)
mcp-awareness-user delete alice --confirm
```

| Subcommand | Flags |
|------------|-------|
| `add <user_id>` | `--email`, `--display-name`, `--phone` (E.164), `--timezone` (IANA, default: UTC) |
| `set-password <user_id>` | _(interactive prompt)_ |
| `list` | _(none)_ |
| `reset-codes <user_id>` | _(none)_ |
| `claim <user_id>` | `--confirm` (without it, only counts) |
| `export <user_id>` | `-o` / `--output` (default: stdout) |
| `delete <user_id>` | `--confirm` (required safety flag) |

Requires `AWARENESS_DATABASE_URL` environment variable.

## Provider setup: WorkOS AuthKit

1. Create a WorkOS account at [workos.com](https://workos.com)
2. In the AuthKit dashboard, enable **CIMD** (Client ID Metadata Documents) and **DCR** (Dynamic Client Registration)
3. Note your AuthKit domain (e.g., `thoughtful-saga-02-staging.authkit.app`)
4. Configure environment:
   ```bash
   AWARENESS_OAUTH_ISSUER=https://your-domain.authkit.app
   ```
5. WorkOS handles login UI, PKCE, and token issuance — no additional server setup needed

Other OIDC-compliant providers (Auth0, Cloudflare Access, Keycloak, AWS Cognito) work the same way: set `AWARENESS_OAUTH_ISSUER` to your provider's issuer URL. If it ends in a slash, as Auth0's does, you can write it with or without. If yours doesn't say whether emails are verified, see [Resolution order](#resolution-order).

## The site

People manage their agents and keys on a site of their own. It's also where they'll approve what can't be undone, instead of in a chat: they sign in, set up their codes, and see and answer what agents asked for. So far the only thing to approve is a test that changes nothing.

The page itself is built by [awareness-canvas](https://github.com/cmeans/awareness-canvas) and comes with the Docker image. In a checkout, run `python scripts/fetch-page.py`, then restart the server: it gets the release named in `scripts/page.json` and checks its SHA-256. Run it again after each update: it does nothing if the page is current. Without it, the site only says who is signed in.

It needs an address that nothing else uses, OAuth sign-in as set up above, and an application of its own at your provider. It must be a confidential one (with a client secret), and its redirect address is `https://my.example.com/site/callback`. In WorkOS, that's a first-party OAuth application under Connect.

```bash
AWARENESS_SITE_URL=https://my.example.com
AWARENESS_SITE_CLIENT_ID=client_...
AWARENESS_SITE_CLIENT_SECRET=...
AWARENESS_SITE_CODES_KEY=...    # see "Codes" below
```

- **The two addresses are separate.** The site's address answers only the site's own paths, and never the MCP endpoint. Your proxy has to pass on the original `Host` header.
- **To try it on your own computer,** use `http://127.0.0.1:<port>`, not `http://localhost:<port>`: Docker Compose's health check asks `localhost`, gets the site instead, and marks the server unhealthy.
- **People have 30 minutes to finish signing in**, enough for an emailed code. If a sign-in fails, the server's log usually says why.
- **Tokens and agents' keys don't work on the site.** Only signing in there with a browser does. The browser gets a random cookie, never a token, and stays signed in for 7 days.
- **You're the same user there as in your chat apps**: the site finds users as described under [Resolution order](#resolution-order). If you changed `AWARENESS_OAUTH_USER_CLAIM`, the provider has to put that claim in ID tokens too. The provider also has to use the same issuer, and the same user ID (`sub`), for both applications.
- **Signing out** ends the site's sign-in, not the one at your provider.

<a id="codes-for-approving"></a>
### Codes

People make keys and approve requests with a six-digit code from an authenticator app, or one of ten backup codes. To let them set that up, also set `AWARENESS_SITE_CODES_KEY` to a secret of its own (`mcp-awareness-secret` makes one). Keep a copy outside the server and apart from the database's backups. If it's lost or changed, nobody's codes work until you put it back, or run `mcp-awareness-user reset-codes` for each user and they set up new ones.

- **Setting up needs a sign-in from the last 10 minutes.** The site asks your provider to check again who it is (`prompt=login`, `max_age=0`), and goes by the time that the ID token gives (`auth_time`). If the provider leaves that out, the site can't tell: it logs that, and accepts the sign-in. Someone using a browser that's still signed in at the provider could then get around the check, so choose a provider that sends `auth_time`.
- **Approving takes a code; declining doesn't.** No tool can do either, so an agent can't.
- **Each code works once.** Typing the app code you just used again isn't a wrong try, but five wrong ones in a row stop all codes for 15 minutes.
- **The user is told** in their next briefing when codes are set up, when new backup codes are made, and after five wrong codes. That's a help, not a safeguard: it's an ordinary entry, so an agent can dismiss it. It's closed in the same way as [those about keys](#agents-and-their-keys).
- **Someone lost their phone and their backup codes?** Make sure it's really them, then run `mcp-awareness-user reset-codes <user-id>`. It removes their codes and signs them out of the site.

### Agents and their keys

On the site, choose **Agents and their keys** to add an agent, make or cancel its keys, and turn it off. [The commands](#mcp-awareness-agent) do the same for whoever runs the server.

- **Making a key takes a code**, and so does turning an agent on again. That needs `AWARENESS_SITE_CODES_KEY` on the server, and the person has to [set up their codes](#codes) first. A key lasts 30, 90 or 365 days and is shown once. [Connect your client](#3-connect-your-client) says where to put it.
- **Canceling a key or turning an agent off takes no code**, so that it's quick.
- **The user is told** in their next briefing when a key is made or an agent is turned on again. That notice is saved together with the key, so there's never one without the other. It stays open for every agent until one of them closes it. The notice asks for that once the user has clearly said that it was them. If several notices are open, also those about codes, the briefing may list only the newest two and say how many more there are.
- **The site adds at most 100 agents** for each person.
- **For each agent, the list shows** how many entries it added, changed and deleted in the last 30 days with its own keys. An entry counts once, however often it changed. Status reports and restored entries aren't counted, nor is anything from before the server was upgraded to 0.20.0.
- Set `AWARENESS_PUBLIC_URL` so that the page can show the address that agents connect to, and how to put a new key into Claude Code.

## User provisioning

### Pre-provision via CLI (recommended for early access)

```bash
mcp-awareness-user add alice --email alice@example.com --display-name "Alice"
```

On first OAuth login, the server matches by verified email and links the OAuth identity (`oauth_subject` + `oauth_issuer`) to the existing user record.

### Auto-provision on first login

Set `AWARENESS_OAUTH_AUTO_PROVISION=true`. The server creates a user record automatically when a valid OAuth token arrives from an unknown identity.

### Resolution order

When an OAuth token arrives, the server resolves identity in this order:

1. **OAuth lookup** — match by `(oauth_issuer, oauth_subject)` → already-linked user
2. **Email link** — match by verified email → pre-provisioned user, link OAuth identity on first login
3. **User ID** — match by the token's `AWARENESS_OAUTH_USER_CLAIM` value → pre-provisioned user, link OAuth identity on first login
4. **Auto-provision** — create new user (if enabled)

Each user is linked to one sign-in. If none of these gives a user, the request is refused with a 403. If the database can't be reached, or the provider can't be asked for the email of someone who isn't linked yet, the request gets a 503 and the client can try again.

**Verified email:** the provider has to say so, with `email_verified` in the token or its userinfo reply. Cloudflare Access's tokens, for example, have an email but not `email_verified`. For such a provider, set `AWARENESS_OAUTH_REQUIRE_VERIFIED_EMAIL=false`, but only if people can't choose an email there that isn't theirs. Emails are compared without a `+tag`, so `alice+x@example.com` matches `alice@example.com`.

**`email` or `preferred_username` as the user claim:** choose `preferred_username` only if people can't pick or reuse someone else's name at your provider. A value that is an email must be verified too, as above.

**If your provider's issuer URL changes,** linked users no longer match and are refused, or get a new, empty user if auto-provisioning is on and their ID is free. If people keep the same subject (`sub`) under the new URL, stop the server, run this, set `AWARENESS_OAUTH_ISSUER` to the new URL, and start the server:

```sql
UPDATE users SET oauth_issuer = '<new issuer>' WHERE oauth_issuer = '<old issuer>';
```

If it reports a duplicate, nothing was changed: someone already has a second user under the new URL. Delete that user with `mcp-awareness-user delete <id>` if nothing in it is needed (`mcp-awareness-user export <id>` shows what it has), then run the command again.

If their subjects change too, clear the links instead, also with the server stopped (set `oauth_subject` and `oauth_issuer` to `NULL`), and people are matched again by steps 2 and 3. Check first that each of them has the right email or ID here, and that no two of them share an email: the first to sign in with it gets that user.

## Enabling auth on an existing instance

What was saved without signing in belongs to `AWARENESS_DEFAULT_OWNER`, not to a user. Until you give it to one, nobody who signs in sees it.

1. Set `AWARENESS_AUTH_REQUIRED=true` and your auth env vars in `.env`, and restart the server
2. Add the users: `mcp-awareness-user add alice --email alice@example.com`
3. Give one of them the existing entries. Without `--confirm`, this only says how many there are:
   ```bash
   docker compose exec mcp-awareness mcp-awareness-user claim alice --confirm
   ```
   Without Docker, run `mcp-awareness-user claim alice --confirm` with the server's settings.
4. Set `AWARENESS_DEFAULT_OWNER=alice` and restart the server. Alice's briefing then shows the server's own alerts, and the server offers the custom prompts that were moved
5. Make named keys or configure OAuth provider

Things to know about `claim`:

- **Do it at a quiet time.** Nobody can read or save anything meanwhile. 10,000 entries took about 15 seconds on a workstation.
- **If both have a status or alert for the same thing,** the newer one stays, and the older one goes to the trash for 30 days.
- **If both have a note with the same `logical_key`, or the same preference,** the old one isn't moved. The command lists those. To get an old one, Alice deletes hers or changes its source, and you run the command again.
- **Two things always stay behind:** the server's own status and alerts, and the preference `auto_cleanup`, which lets the server delete expired entries. Alice can set that one herself.
- **It only takes from `AWARENESS_DEFAULT_OWNER`,** and not if that's a user with an email, a password, an OAuth sign-in or an agent. It can't tell if someone uses an unnamed token for that ID.
- **If you changed `AWARENESS_DEFAULT_OWNER` first,** name the earlier owner for this one command: `docker compose exec -e AWARENESS_DEFAULT_OWNER=awareness mcp-awareness mcp-awareness-user claim alice --confirm`. Without Docker, do the same if you run the command as another system user than the server.
- **It needs the database role that owns the tables,** as the migrations do.

## How it works

Awareness is an **OAuth 2.1 resource server** — it validates tokens but doesn't issue them.

- **Named keys** (`awareness_…`) are looked up in the database, by hash, on every request
- **Self-signed JWTs** are validated against `AWARENESS_JWT_SECRET` (symmetric HS256)
- **OAuth tokens** are validated against the provider's public keys via JWKS (asymmetric RS256/ES256)
- A named key is recognized by its prefix. For any other token, the server tries self-signed first, then falls back to OAuth validation
- `/.well-known/oauth-protected-resource` serves RFC 9728 metadata for client discovery. With `AWARENESS_MOUNT_PATH`, it's also under that path, which is the address a 401 gives
- 401 responses include `WWW-Authenticate` headers pointing to the OAuth provider
- The provider's signing keys are cached for 5 minutes and refreshed in the background, so a request whose key is cached never waits for the provider. If a refresh fails or returns no usable keys, the server keeps using the cached keys and waits 30 seconds before trying again, for up to 24 hours after the last successful fetch; after that it drops them until a fetch succeeds. It answers 503 with `Retry-After`, not 401, when it can't get the key a token needs (a fetch gives up after about 5 seconds): it has no keys yet (or dropped them after 24 hours), the token names a key it hasn't seen and the fetch for it failed, or the key set was fetched less than 10 seconds ago (the key may be brand new). Clients then keep their token and retry. A token from another issuer, or a self-signed token that failed, gets 401 without a fetch. The JWKS URI must be http or https, and redirects aren't followed
- Owner context propagates via `contextvars` through all store and collator methods
- Postgres RLS policies provide defense-in-depth alongside application-level owner_id filtering

## Known limitations

- **Dual OAuth chain**: Claude Desktop/Code authenticates to Anthropic, then Anthropic's MCP client authenticates to awareness. Either session can expire independently. If tools stop responding mid-conversation, the break may be on Anthropic's side, not yours.
- **Token expiry**: Claude Code's own OAuth tokens expire within 2-4 hours of extended use. This is a known upstream issue, not an awareness bug.
- **Server health**: `/health` and `/livez` are always unauthenticated, under the secret path too when `AWARENESS_MOUNT_PATH` is set — use them to verify the server is up independently of auth state. See [Health checks](deployment-guide.md#health-checks).

---

Part of the [<img src="../docs/branding/awareness-logo-32.svg" alt="Awareness logo — a stylized eye with radiating signal lines" height="20"> Awareness](https://github.com/cmeans/mcp-awareness) ecosystem. © 2026 Chris Means
