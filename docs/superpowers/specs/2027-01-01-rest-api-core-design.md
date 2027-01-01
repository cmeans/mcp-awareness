<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# A REST API of its own, and a core that it shares with MCP

**Status:** approved by the maintainer on 2027-01-01. Replaces the plan in #659.

## Why

Simple clients and programs that don't use MCP need an easy way to put data into Awareness and get it out. Today's REST API calls the MCP tools, so each of the two limits the other: a change for agents can break programs, and the API can't offer what the tools don't, such as reading one entry by its ID.

**Goals**
- A REST API that works the way people who use REST APIs expect, and can do what agents can
- MCP and REST can each grow without changing the other
- Every rule exists once: checks, whose data it is, who changed what, the log of reads

**Not goals**
- Changing anything for agents. The tools keep their names, fields and replies
- What only a person may do: keys and approvals stay on the site
- A command-line client, or a second database layer

## Ways to build it

1. **Keep calling the tools.** Built already, but it's the coupling we want to lose.
2. **Move the rules into a core, with MCP and REST on top.** *Chosen.* Each side only translates. The tools have to be taken apart first.
3. **REST straight on the database layer.** Quick, but every rule would exist twice.

## The core

A new package, `mcp_awareness/core/`. Its functions take plain values, return entries, and raise one kind of error with a code, a message and details. It knows nothing about MCP, HTTP or JSON text.

| Stays in the MCP tool | Moves to the core | In the REST layer |
|---|---|---|
| The text that tells agents how to use it | Checking values | Addresses and verbs |
| Field names and modes made for agents | Finding, saving, changing, deleting | Status codes |
| The shape of the reply | Checking records against their schema, links, languages | The shape of an entry, and the OpenAPI description |
| "Did you mean" hints that name tools | The log of reads, embeddings, who did it | Pages of results |

**How we know that nothing changes for agents:** the existing tests of the tools have to pass unchanged in every step, and `scripts/compare-tools.py` has to report no difference.

## The API

Everything Awareness stores is an entry, so there's one main address, `/api/v1/entries`. All addresses below start with `/api/v1`.

| Call | What it does |
|---|---|
| `GET /entries` | Lists entries. Filters: `type`, `source`, `tag` (repeatable), `state`, `language`, `updated_after`, `updated_before`, `created_after`, `created_before`, `include_expired` |
| `POST /entries` | Saves an entry of any type that agents can save |
| `GET /entries/{id}` | One entry, whole |
| `PATCH /entries/{id}` | Changes the fields that are sent; `null` clears one. Also a reminder's `state` |
| `DELETE /entries/{id}` | Moves it to the trash |
| `POST /entries/{id}/restore` | Takes it out of the trash |
| `GET /entries/{id}/history` | Its earlier versions |
| `GET /entries/{id}/related` | The entries linked to it, from both sides |
| `GET /search?q=` | Search by meaning and words, with the same filters |
| `GET /trash` | What can be restored |
| `GET /briefing` | What needs attention |
| `GET /tags`, `GET /sources`, `GET /stats` | What's there |

**An entry is flat.** The fields every entry has come first, then those of its type. There's no `data` inside, because that's how we store it, not what it means:

```json
{
  "id": "a0a52cfa-…", "type": "note", "source": "nas", "tags": ["nas"],
  "created": "2027-01-01T18:00:00Z", "updated": null, "expires": null,
  "created_by": {"id": "backup-job", "basis": "key"},
  "description": "Replaced the disk in bay 2", "content": null
}
```

**Types keep the names they have:** `note`, `context`, `intention`, `pattern`, `preference`, `status`, `alert`, `suppression`, `record`, `schema`. Each has its own fields in the description, so a generated client knows them.

**Some entries have a name of their own:** a status its `source`, an alert its `source` and `alert_id`, a preference its `key` and `scope`, and a note its `logical_key` if it has one. Saving one again updates it, so sending it twice does no harm. The reply is 201 for a new entry and 200 for an updated one, both with the whole entry.

**Reading never changes anything.** `GET /briefing` shows reminders that are due, but doesn't mark them as delivered. A program does that with `PATCH`, so it can't make an agent miss one. Full reads are still logged.

**Lists leave out `content`,** unless `include=content` is sent, so that they stay small. A page has up to 50 entries, 200 at most, and a `next` value to send as `after` for the next page. Counting from the start, as today, skips or repeats entries when something is saved in between.

**One format for every error,** from the sign-in check too: `{"error": {"code", "message", "field", "retryable"}}`. Today the sign-in check has its own, and a client generated from the description broke on it.

**Programs should ignore fields they don't know.** We can then add fields without a new version. Removing or renaming one needs `/api/v2`.

### Decided with the maintainer

1. **Today's seven addresses go away** when the new ones arrive. The guide says the API can still change, and we know of no program that uses it yet.
2. **Deleting many at once isn't in the first version.** A program can list entries and delete them one by one. A mistake in a filter then can't empty an account.

## What's kept from the FastAPI work

Branch `feat/rest-fastapi`: FastAPI on the outside with the MCP app mounted in it, `/docs`, `/redoc` and `/openapi.json` open without a key and working without internet access, and the test that compares the description in the repo with the code. New: FastAPI checks the fields itself, from a model per type, and a test compares real replies with the description.

## Order of work

**When:** after the sign-in and other listed bugs and the limits per user (#649), and before testers start using REST. If they come sooner, REST stays off for them.

**How:** one capability at a time, all the way through: its part of the core, its address, and its tool moved onto the core, in one PR. Every step is useful by itself, and we can stop or release after any of them. Only the rules that REST needs move; the other tools stay as they are.

**First version**
1. Read one entry, and list entries. With FastAPI and the OpenAPI description
2. Save entries
3. Change, delete and restore them
4. Search, and the briefing. Today's seven calls go

**Then, in the order people need them:** trash, history, related entries, tags, sources, statistics, the log of actions, deleting many at once, and being told of changes as they happen. The shape above has room for all of them, so adding one breaks nobody.

Steps 1 to 3 touch the places where #642, #614 and #664 would be fixed. Those stay PRs of their own, so that a step changes nothing for agents.

## Risks

| Risk | What we do |
|---|---|
| Something changes for agents without anyone noticing | The tools' tests stay as they are; one capability at a time |
| The two sides drift apart in what they allow | Rules only in the core; its tests don't go through MCP or REST |
| The core becomes a copy of the tools | It returns entries, never text or JSON |
| Paging with `after` needs new queries | Measured on a copy the size of the live database in step 1 |
