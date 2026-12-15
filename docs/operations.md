# Database and data maintenance

## Database management

```bash
make db-create    # create tables (SQLModel.metadata.create_all) + default finance categories
make db-seed      # load sample data (app/db/seed.py)
make db-drop      # drop all tables — prompts for confirmation
make db-truncate  # delete all rows, keep schema — prompts for confirmation
make db-reset     # drop + create + seed — prompts for confirmation
```

`db-drop`, `db-truncate`, and `db-reset` are destructive and require typing `yes` at a
prompt before they run. All targets shell out to `scripts/db.py` against whatever
`DATABASE_URL` is configured.

### Upgrading an existing database for BP

The BP release changes the `tournament` table, which `create_all` can't do. Run this once
against the production database **before** deploying that release (the new code selects
`tournament.format`, so every tournament query fails until the column exists):

```bash
make db-bp-format
```

In one transaction it creates the `debateformat` enum, adds `tournament.format` (existing
rows become `TWO_TEAM`), replaces the globally unique `ix_tournament_slug` with a plain index
plus `uq_tournament_source UNIQUE NULLS NOT DISTINCT (base_url, slug)`, adds
`leaguetournament.format` and `leagueadjustment.format` for the BP league (existing rows stay in
the Schools League), and then creates the BP tables. It is safe to re-run, so run it again if a
database was upgraded before the BP league existed; it never touches existing rows otherwise.


## Merging duplicates

Imports can leave duplicate people and institutions. These endpoints find and fold them
together; each merge is a single transaction, so a failure changes nothing.

| Endpoint | Purpose |
|----------|---------|
| `GET /debaters?q=` | The public debater list takes `q`: a case-insensitive "name contains" search (also `institution_id`, `offset`, `limit`), used by the console's squad picker. |
| `GET /debaters/duplicates?by=name\|name_birthdate` | Groups of debaters sharing a (case-insensitive) name, optionally also a birthdate. |
| `GET /judges/duplicates` | Same, for judges. |
| `GET /institutions/similar?name=&threshold=0.8` | Institutions with Jaro-Winkler ≥ `threshold` or a substring match, best first. |
| `GET /debaters/merge-info`, `/judges/merge-info`, `/institutions/merge-info` | Unpaginated admin lists (by name) with the context needed to decide a merge: debates/teams, prelims/elims/tournaments judged, team names. |
| `POST /debaters/merge` `{source_id, target_id}` | Moves the source's scores, team memberships and squad memberships onto the target, fills the target's empty fields from the source, deletes the source (and its profile). |
| `POST /judges/merge` `{source_id, target_id}` | Moves ballots and panel links, same field-filling. |
| `POST /institutions/merge` `{target_id, source_ids}` | Reassigns teams, debaters and judges; copies `code` if the target has none. |

Errors: `404` for a missing ID, `422` when source equals target (or `source_ids` is empty),
`409` when the records are provably different people — two debaters with scores on the same
ballot, or two judges on the same panel / with ballots for the same debate. Run
`POST /stats/refresh` afterwards to rebuild the materialized profiles.

`DELETE /judges/{id}` now returns `409` for a judge who has ballots or panel assignments, and
both person deletes remove a leftover profile row instead of failing on its foreign key.

