<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Update MCP Awareness on Holodeck

The mcp-awareness service runs on two app nodes (CT 210, CT 211) behind an HAProxy load balancer (CT 203).

## Deploying a release

With the Ansible playbook in the private repository `cmeans/mcp-awareness-infra`. It updates one node at a time while the other one serves. Its guide, `docs/deploy.md` there, says how to run it, what to do if it stops, and how to go back.

## Giving an agent its own key

```bash
scripts/holodeck/agent-key.sh dev-website alice 365d
```

This registers the agent for that user, makes a key, and puts it straight into the password store of the computer you run it on. Run it again to replace a key. Without a lifetime, a key lasts 90 days.

## Verification

After deploy, verify via HAProxy:

```bash
curl -s http://192.168.200.103:8420/health | python3 -m json.tool
```

Or check both backends directly:

```bash
curl -s http://192.168.200.110:8420/health | python3 -m json.tool
curl -s http://192.168.200.111:8420/health | python3 -m json.tool
```

## Architecture

| Component | Host | IP |
|-----------|------|----|
| HAProxy (load balancer) | CT 203 `awareness-lb` | 192.168.200.103 |
| App node A | CT 210 `awareness-app-a` | 192.168.200.110 |
| App node B | CT 211 `awareness-app-b` | 192.168.200.111 |
| Postgres | CT 200 `awareness-pg` | 192.168.200.100 |
| Cloudflare tunnel | CT 202 `awareness-tunnel` | 192.168.200.102 |
