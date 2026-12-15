# Tabbycat import

Real tournaments can be imported from a [Tabbycat](https://tabbycat.readthedocs.io) instance:

```bash
curl -X POST localhost:8000/api/v1/tournaments/import \
  -H 'Content-Type: application/json' \
  -d '{"base_url":"https://<instance>.calicotab.com","slug":"<slug>","include_ballots":true}'
```

`api_key` can be passed in the request body, or set via the `TABBYCAT_API_KEY` env var
(paired with `TABBYCAT_BASE_URL`) to avoid passing it every time. Both are read by
`pydantic-settings` from `.env`, so a typo'd variable name is silently ignored.

Both formats import the same way. The importer reads the first drawn round: four-team
pairings make it a **British Parliamentary** tournament (OG / OO / CG / CO, stored in the BP
tables, `format: "bp"` in the report), two-team pairings an Asian / Australs / WSDC one. In
BP, prelim results come from the team points on each scoresheet (3/2/1/0, i.e. a 1-4
ranking) and elimination results from who advanced; elimination speeches carry no score.
Only the open break is tracked in BP: the elimination rounds of side breaks (a novice or
ESL break) are left out, with a `side_break_rounds_skipped` note naming them.

Tabbycat's model is still richer than either schema (multiple motions per round, arbitrary
score criteria), so anything that doesn't map is skipped rather than aborting the import —
check the response's `skipped` list. Importing is a one-shot operation: there's no
`tabbycat_id` column to make it idempotent, so re-importing the same tab raises a 409. "The
same tab" means the same Tabbycat site *and* slug: two sites may use one slug, and each
imports as its own tournament.

### Identity matching

Names are normalized before matching (HTML stripped, Unicode/quotes/dashes/whitespace
cleaned; all-lower or all-upper person names are title-cased, mixed case is kept):

- **Institutions** match an existing row when their key (lowercase, letters and digits only)
  is equal, so "St. Peter's College" reuses "St Peters College". Fuzzy similarity is never
  used to auto-match — only the `/institutions/similar` search uses it.
- **People** match by email, else by case-insensitive full name *and* institution. When a
  person is created while the same name already exists under another institution, the
  `skipped` list gets a "possible duplicate of #12 (Royal College), ..." note — review those
  with the [merge tooling](operations.md#merging-duplicates).
- Motion text and info slides are stripped of HTML.

The report's `resolutions` list shows, for every upstream institution, debater and judge,
which local row it resolved to and how (`created`, `email`, `name+institution`,
`institution-key`).

### Previewing an import

`POST /api/v1/tournaments/import/preview` takes the same body as `/import`, runs the whole
import, then **rolls it back**, returning the normal report (counts, `skipped`,
`resolutions`) without writing anything. With `TABBYCAT_CACHE_DIR` set, a following real
import replays from the cache, so previewing costs no extra upstream calls.

```bash
curl -X POST localhost:8000/api/v1/tournaments/import/preview \
  -H 'Content-Type: application/json' \
  -d '{"base_url":"https://<instance>.calicotab.com","slug":"<slug>"}'
```

### Caching Tabbycat responses

Set `TABBYCAT_CACHE_DIR` in `.env` to cache every upstream GET response to disk, keyed
by URL under a per-slug subfolder:

```
TABBYCAT_CACHE_DIR=.cache/tabbycat
```

With it set, re-running an import for the same slug (e.g. after `make db-reset`) replays
from disk instead of re-hitting the Tabbycat instance — useful for iterating on the
importer locally without risking the upstream site's rate limits.

- **Off**: leave `TABBYCAT_CACHE_DIR` unset (the default) — every import hits Tabbycat directly.
- **On**: set `TABBYCAT_CACHE_DIR` to a directory path and restart the app.
- **Force a fresh pull**: delete the cache dir, or just the tournament's slug subfolder
  inside it, then re-run the import.

