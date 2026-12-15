# AGENTS.md

FastAPI + SQLModel backend for tracking debate tournaments. Postgres-backed via
`DATABASE_URL` in `.env`; falls back to in-memory SQLite (`sqlite://`) if unset.

**Two formats, one per tournament** (`Tournament.format`, `DebateFormat`):

- **Two-team** (Asian / Australs / WSDC, prop vs. opp): `Debate`, `DebateJudge`, `Ballot`,
  `SpeakerScore` and everything built on them (results, stats, profiles, brackets, the Schools
  League, the public site). This is the default and the original stack.
- **BP** (British Parliamentary: OG / OO / CG / CO, two speakers a team, no reply): a parallel
  stack, `BPDebate` + `BPDebateTeam` (each team's side and result), `BPDebateJudge`, `BPBallot` +
  `BPBallotTeam` (one judge's ranking) and `BPSpeakerScore`. A BP debate has no winner: prelims
  rank the four teams 1-4 for 3/2/1/0 points; elimination rounds usually record only who
  advanced, so `advanced` is set and rank / points stay None rather than inventing a placement.
  `app/services/bp.py` holds the one copy of the result rules (`recompute_bp_result`).
- Tournaments, rounds, motions, teams, team members, debaters, judges and schools are
  **shared**: a person who debates both formats is one `Debater`. The fork is only at the debate
  layer, so the two-team code never sees a BP row. **A query that reads teams, team members or
  tournaments across the board must say which format it means** (see "Formats on the public site").
- `Tournament.slug` is unique per Tabbycat site (`uq_tournament_source` on `(base_url, slug)`,
  NULLS NOT DISTINCT), not globally: `apiitisdc2026` is the schools ISDC on one site and the
  university IUDC on another. `tabbycat.find_imported_tournament` is the lookup (host compared
  case-insensitively, scheme and trailing slash ignored).
- Existing databases need `make db-bp-format` once (adds the column and enum, swaps the slug
  index for the per-site constraint, creates the BP tables); it is idempotent.

## Setup & running

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
make dev
# http://localhost:8000/docs, /health
```

`make dev` and `make test` wrap the `.venv/bin/gunicorn` / `.venv/bin/pytest` commands
below (see `Makefile`). Always use the binaries in `.venv/bin/` directly when not going
through `make` (e.g. `.venv/bin/pytest`, `.venv/bin/gunicorn`) rather than assuming an
activated shell.

Run under gunicorn, not bare `uvicorn --reload`: uvicorn's own `--reload` supervisor only
restarts the worker on a file change — if the worker crashes for any other reason (e.g.
an unhandled exception under concurrent load), it doesn't notice, and the listening
socket stays open with nothing behind it, so new requests hang forever. gunicorn's
arbiter monitors and respawns crashed workers regardless of cause, and `-w 2` keeps one
worker's crash from taking down the whole listener while it respawns.

Production runs `make prod` (or the `Dockerfile`): same gunicorn, no `--reload`. Deployment,
env vars and the two UI topologies are in `docs/deployment.md`. `ENVIRONMENT=production`
makes `Settings` refuse SQLite, `CORS_ORIGINS=["*"]` and `SEED_ON_STARTUP`, forces a `Secure`
cookie and turns `/docs` + `/openapi.json` off (`docs_enabled`). Dependencies are pinned in
`requirements.txt` (runtime) and `requirements-dev.txt` (+ pytest, respx).

Hardening that lives in `app/main.py`: credentialed CORS only with an explicit
`CORS_ORIGINS` list; `cross_site_write_guard` 403s any POST/PUT/PATCH/DELETE whose
`Origin`/`Referer` is not the API's host, `X-Forwarded-Host` or a listed origin (off while the
list is `*`; requests with neither header pass); `/health` does a `SELECT 1` (503 when it
fails); the lifespan's schema work runs in one `startup_transaction()` (a transaction-scoped
`pg_advisory_xact_lock` with `lock_timeout`; never a session-level `pg_advisory_lock`, which
Neon's transaction-mode pooler leaks) and purges expired sessions. `POST /auth/login` is throttled per email and per IP
(`app/services/login_throttle.py`, in-process; `conftest.py` resets it per test) and passwords
are capped at `MAX_PASSWORD_LENGTH`. List endpoints bound `offset` (`ge=0`) and `limit`
(`ge=1`): a new one should too. `tests/test_production.py` covers all of this.

**Never name a directory under `app/` `public`.** Vercel's Python bundler drops `public/`
directories from the function (it treats them as static files), so the import works locally
and fails in production with `ModuleNotFoundError`. The public-site packages are
`app/services/public_site/` and `app/api/v1/endpoints/public_site/` for that reason (their
URLs are still `/api/v1/public/...`); `tests/test_production.py` guards it.

`app/db/session.py` only uses `StaticPool` + `check_same_thread=False` for the
in-memory `sqlite://` case (required there since every connection must share the one
in-memory DB). Postgres uses SQLAlchemy's normal per-thread pool checkout + 
`pool_pre_ping=True` — do not add `StaticPool` there, it would force every request
thread onto one shared connection.

## Tests

```bash
make test
```

Run the full suite after any model, endpoint, or service change. Tests spin up a fresh
in-memory SQLite engine per test via the `session`/`client` fixtures in
`tests/conftest.py` and override the `get_session` dependency — don't hit the real
`app/db/session.py` engine from tests.

`conftest.py` sets `settings.init_db_on_startup = False`: otherwise `TestClient(app)` runs
the app lifespan, whose `create_all` and default-category seed would write to the `.env`
database.

`client` is signed in as a **board** user; use `anon_client` / `volunteer_client` for
access tests. `tests/test_auth.py` enumerates every route from the OpenAPI schema (not
`app.routes`, which nests included routers lazily) and asserts each write and each
`/admin` route rejects anonymous (401) and volunteer (403) callers — so a new endpoint
is covered automatically, and a new public write must be added there deliberately.

## Layout

- `app/models/` — SQLModel table models. Each file typically defines the table model
  plus `*Create` / `*Public` / `*Update` variants (see `app/models/debate.py`). Relationships
  use string-quoted forward refs and `TYPE_CHECKING` imports to avoid circular imports.
- `app/api/v1/endpoints/` — one router module per resource; registered in
  `app/api/v1/router.py`. Endpoints use `SessionDep` and `get_or_404` from `app/api/deps.py`.
  Uniqueness conflicts are caught as `IntegrityError` and turned into `409`.
- `app/services/stats/` — pure computation over ballots/debates for tournament, debater,
  and judge statistics. `history.py` holds the raw score / debate / team history queries
  (per-tournament groupings) built on `core`.
- **Public site API** (`app/api/v1/endpoints/public_site/`, builders in `app/services/public_site/`, mounted at
  `/api/v1/public` with `require_board_for_writes`): one response per page, so the UI never
  makes a request per row. Endpoints: `tournaments/{id}`, `debates` (explorer) and
  `debates/{id}`, `debaters/{id}`, `judges/{id}`, `institutions/{id}`, the paged lists
  (`/debaters`, `/judges`, `/institutions`, `/tournaments`: `{total, offset, limit, items}`,
  `limit` default 25 max 100, `sort` is a `Literal` whitelist so an unknown value is a 422,
  ordering is `nulls_last` then id) and `search?q=` (>= 2 chars after strip, `icontains` with
  autoescape, prefix matches first, one query per kind). Static paths are declared before
  `/{id}` in each router. Module map: `schemas.py` (shared refs, `Metric {value, field_mean,
  delta, percentile}`, `WinLoss`), `loaders.py` (batched name/ref lookups), `scores.py`
  (`debate_margins` / `debate_votes`, grouped, discarded ballots excluded), `snapshots.py`
  (`tournament_snapshot`: tab incl. unranked rows, standings, brackets, finishes, shared by the
  tournament, debater and school pages), `brackets.py` (`derive_brackets`, pure), `field.py`
  (field means behind every "vs field" delta; `institution_aggregates`), `cache.py`.
  - **Privacy**: `DebaterPublic` / `JudgePublic` carry only id, name fields and institution; email,
    phone, birthdate and gender live on `ParticipantPersonal` and are served only by the
    `DebaterAdmin` / `JudgeAdmin` models (POST / PATCH / merge responses, `JudgeDetail.judge`,
    `GET /admin/debaters[/{id}]`, `GET /admin/judges[/{id}]`; both lists take `q`). The duplicate finders and
    merge-info lists moved under `/admin` (`/admin/debaters/duplicates`, `/merge-info`, same for
    judges and `/admin/institutions/merge-info`). `tests/test_privacy.py` walks the OpenAPI
    schema and fails if any non-admin GET response has a property named `email`, `phone`,
    `birthdate` or `gender`, so a new public response can't leak them by accident.
  - **Brackets**: elimination rounds are a flat list with no bracket id, and the last elim round
    isn't always the final (real data: a novice bracket runs after the Grand Final).
    `derive_brackets` groups rounds by overlap of still-alive teams; a team's finish is its depth
    from its bracket's final (champion / finalist / semi / quarter / octo / broke); no champion
    unless the last round is one decided debate; the bracket with the most teams is `primary`.
    School titles / finals / breaks count the primary bracket only.
  - **Data sources**: a debater's or judge's own history is computed live (current right after an
    import); percentile, rank, sentiment and the field means come from the materialized
    profiles, so pages return `profile_computed_at: null` (not 404) before `POST /stats/refresh`.
    Institution win/loss excludes intra-school debates; speeches are credited to the school of
    the team represented that day. `SchoolParticipation` is shown on school pages but never its
    `notes`; `SchoolAchievement` stays private.
  - **Cache** (`cache.py`): `cache.cached(key, build)` is an in-process TTL cache
    (`settings.public_cache_ttl_seconds`, default 120, 0 disables). The expensive shared values
    (field means, category data, institution aggregates, tournament snapshots, the overview) use
    `cache.persisted(session, key, build)`, which puts a `public_snapshot` row behind it so
    serverless instances share one build. Rows are JSON (`cache.encode`/`decode` only construct
    dataclasses, pydantic models and enums under `app.`, never pickle), expire after
    `public_snapshot_ttl_seconds` (3600), and the table creates itself on first use (production
    runs with `INIT_DB_ON_STARTUP` off). `cache.invalidate(bind)` empties both layers: the
    middleware in `app/main.py` calls it after any successful non-GET outside `/api/v1/auth/`,
    and the import runner after an import lands and after its stats refresh. The middleware
    also adds `Cache-Control: public, max-age=60, stale-while-revalidate=300` and
    `Vercel-CDN-Cache-Control` (`public_cdn_max_age_seconds`, 600) to `/api/v1/public` GETs.
    `conftest.py` sets both TTLs to 0; `test_public_snapshots.py` turns persistence on.
  - **Judge page** sends the newest 25 judged debates plus `debates_total`; later pages come from
    `GET /public/judges/{id}/debates?offset=&limit=`.
  - **Categories**: a debater's `categories` block (`DebaterCategories`, built in `debater.py` from the
    speech rows the page already loads, no extra queries) holds prelim-only averages vs the field,
    `by_tournament`, `by_position` (1-3, with the field mean for that position), `by_result` (won / lost and
    the field gap), `bests` (all substantive speeches incl. elims, tie -> most recent) and `spread` (pstdev).
    Replies are excluded (half scale) and a speech is one panel mean. Field figures
    (`position_category_means`, `category_result_gap`) live in cached `FieldMeans`. `list_debaters` sorts by
    `content` / `style` / `strategy` (profile columns) and returns them on each row. `categories.py` is the
    judge side only: figures (>= `MIN_JUDGE_BALLOTS` counted ballots, else `categories` is null) are average,
    stdev, winner-minus-loser gap as % of scale, and `separation` = 1 - mean pairwise correlation (needs 30
    marks), each against the mean over qualifying judges; one cached query (`category_data`), never
    materialized.
  - **No query per row**: `tests/helpers.py` has `count_queries` / `assert_constant_queries`
    (SQLAlchemy `before_cursor_execute`); every page endpoint's test asserts its query count
    doesn't grow between a 4-team and an 8-team tournament. Keep it that way.
  - `team_standings` ranks by prelim wins then total speaks (Tabbycat order), not average speaks.
  - `make db-indexes` (`scripts/db.py indexes`) adds the model indexes missing from an existing
    database; `create_all` never adds indexes to existing tables. Create-if-not-exists only.
- **Formats on the public site.** Every page above is two-team only. `app/services/formats.py` scopes
  the shared tables: `tournament_is()` / `team_is()` for tournaments and teams, and `bp_only_debater()` /
  `bp_only_judge()` / `bp_only_institution()` for people and schools seen only at BP tournaments, who are
  left out of the two-team lists, search, counts and rosters and 404 on its detail pages
  (`deps.get_public_or_404`). The two-team snapshot of a BP tournament is None. Anyone with any two-team
  history keeps their two-team page, which shows only their two-team record.
  `tests/test_bp_public_scope.py` walks every `/public` GET before and after adding a BP tournament that
  shares a debater, a judge and a school, and requires no change: a new public query over teams,
  members or tournaments that forgets its format fails it.
- **BP pages** (`app/services/public_site/bp.py`, `GET /public/bp/tournaments[/{id}]`,
  `/public/bp/{debates|debaters|judges|institutions}/{id}`) mirror the two-team pages with a BP result
  in place of a win: rank (1st-4th) and 3/2/1/0 points in prelims, `advanced` in elims, `Placings`
  counts and per-bench (`SideCell`: OG / OO / CG / CO) figures in place of the prop / opp split.
  Standings rank by prelim points then total speaks; the tab counts prelim speeches with the two-team
  minimum; a speech is the mean over counted ballots and an iron counts once at the higher score;
  finishes follow the two-team bracket depths (the final's advancing team is champion, the other
  three finalists). `bp_tournament()` is cached like the two-team snapshot (`("bp_tournament", id)`)
  and the debater, judge and school pages read per-tournament figures from it. A person or school with
  no BP history 404s there. Only the open break is imported (`side_break_rounds_skipped`).
- **DC Wrapped** (`app/services/wrapped.py`, `GET /api/v1/wrapped/{debater|judge}?email=`): the one open
  read that takes a personal field as input. It matches `lower(trim(email))`, prefers the record with the most
  rounds when an unmerged duplicate shares the email, and returns the public page plus profile figures the page
  lacks (`stats`) and, for debaters, `eligibility` (`MIN_ROUNDS` = 10). It never returns a personal field,
  sends `Cache-Control: no-store` (it is outside `/public`, so no CDN cache) and is braked per client IP
  (`wrapped_max_lookups` per `wrapped_window_seconds`; `conftest.py` resets it). All-time figures stand in for
  the 2026 season while the database holds one season. The Wrapped site's origin must be in `CORS_ORIGINS`.
- **Schools League** (`app/services/league.py`, models in `app/models/league.py`, public
  `GET /public/league?season=`, console `admin/league.py` at `/admin/league` + CRUD
  `/admin/league-adjustments`).
  - **Two leagues, one engine.** `LeagueTournament.format` and `LeagueAdjustment.format` (two-team
    by default) say which league a row belongs to: the Schools League or the **BP league**
    (`GET /public/bp/league?season=`). Every service function takes `fmt`, and the admin views take
    `?format=bp` (default `two_team`). A linked tab must be of the league's format (422 otherwise);
    a league tournament's format is set when it is added (from the linked tab) and never changes.
    The rules are identical; a BP finish comes from `bp_brackets` (depth by debates per round, the
    final's three other teams each runner-up). The BP debater page carries `league` /
    `league_seasons` like the two-team one. `make db-bp-format` adds both columns.
  - **Tables.** A `LeagueTournament` is one column of a season's table and need not be imported:
    `tournament_id` is optional (`SET NULL`, so deleting the tab leaves a manual entry).
    `LeagueHost` rows are the hosting schools; no hosts means an external organizer.
    `LeagueResult` holds manual finishes, unique per school per tournament: the whole result list
    of a tournament that wasn't imported, or an override of one school's computed finish.
    `LeagueAdjustment` holds points outside the rules; one with no tournament goes in an "Other" column.
  - **Knockout points.** A school scores with its best team in the **primary** bracket. The finish
    comes from `Bracket.depths` (rounds from the final), not the public `Finish` label, so a partial
    double-octo play-in (depth 4) scores 0.5.
  - **Hosting points** go by the board-entered `team_count` (24-29 / 30-35 / 36+ = 2 / 4 / 6),
    split equally between hosts.
  - **Ranking** is competition ranking on the total. The table is cached with `cache.persisted`
    under `("league", season, 2)` (bump the version when `League` changes shape).
  - **Debater credit** (`debater_league`, on the debater page as `league` + per-row
    `league_points`): every member of the school's scoring team gets that team's knockout points,
    read from the cached table via `LeagueCell.team_id`. Hosting, adjustments and board-entered
    finishes (no roster; `team_id` is None) are credited to nobody.
  - **FK upkeep.** League rows are in `merge_institutions` (one host row kept, the better manual
    finish kept), the institution delete guard, and `split_institution` (rows of league
    tournaments linked to the split tournaments).
  - `GET /admin/league/issues` lists teams with a finish but no school, tabs with no final, hosted
    tournaments with no team count, and manual tournaments with no results.
- `app/services/text.py` — pure name/text normalization (`normalize_text`, `name_key`,
  `split_name`, `tidy_case`, `institution_key`, `jaro_winkler`). No DB access.
- `app/services/public_site/schools.py` — the one rule for a debater's school: `Debater.institution_id`, else the institution of their most recent team. Reuse `latest_team_school()` / `school_id()` for the debater page, school roster and counts, debater list and search; never read `Debater.institution_id` alone in the public API.
- `app/services/institutions.py` — `find_matching_institution` (key equality, used by the
  importer) and `similar_institutions` (fuzzy, human-facing search only — never auto-match
  on Jaro-Winkler).
- `app/services/merge.py` — debater/judge/institution merges (one commit each; raises
  `MergeNotFound`/`MergeInvalid`/`MergeConflict`, mapped to 404/422/409 by
  `merge_errors()` in `app/api/deps.py`) plus the duplicate finders and merge-info lists.
- `app/services/split.py` — the undo for a wrong merge or import match: **split by
  tournament**. `POST /admin/{debaters|judges|institutions}/{id}/split` moves the rows of the
  chosen tournaments to a new record (default) or `target_id`; `GET .../split-info` lists the
  record's tournaments with counts (grouped queries). Debater: team places + speeches (a
  duplicate `TeamMember` is dropped; a shared ballot is a 409). Judge: panels, ballots and
  feedback at those tournaments (a shared panel is a 409). School: teams, registrations (409 if
  the target is registered too) and tournament-linked transactions / feedback / achievements,
  plus the school of any debater whose teams were *all* moved and any judge whose panels were
  *all* at those tournaments (`school_moves`). A new person copies the name, never personal
  fields; a new school needs a name. Squads, judge records, affiliations, memberships,
  contacts and workshops stay. Both sides' profiles are deleted (stale until
  `POST /stats/refresh`). `dry_run` rolls back (the console previews with it); errors are the
  merge service's. **A new tournament-scoped FK to debater / judge / institution belongs in
  the split as well as the merge.** The console's "Fix identity" section (admin debater, judge
  and school pages) drives both merge and split.
- `app/services/results.py` — results data for the `/data` UI section (board-only endpoints in
  `app/api/v1/endpoints/admin/results.py`). **Winner rule** (`recompute_debate_winner`, the one copy,
  used by the ballot endpoints and the importer): majority of counted (non-discarded) ballots; a tie (a 1-1
  split) goes to the chair's counted ballot; a tie with no counted chair ballot, or no counted ballot, **clears** it; a debate with no ballots at all keeps a hand-set winner (deleting the last
  ballot clears it, `keep_manual=False`). `PATCH /debates/{id}` may change `winner` only while the debate
  has no counted ballot (else 409 "the winner follows the ballots"). **Score sheets** (`validate_sheet`,
  `set_ballot_scores`): 0-8 rows (partial and iron-person sheets are what the importer stores), each
  `(side, position)` once (422, checked up front), each debater on that side's team; the category rules
  stay on `SpeakerScoreCreate`. `PUT /admin/debates/{id}/ballots/{judge_id}` is the atomic upsert (judge on
  the panel, recompute, returns the sheet); `GET /admin/debates/{id}/sheet` feeds the editor.
  **Attention flags** (`debate_facts`, computed from stored rows in grouped queries, never from the
  import report, so a debate stays flagged until its data is fixed): `no_winner`, `no_panel`,
  `no_ballots` (no counted ballot), `split_tie` (a tie the chair didn't break), `scores_missing` (a counted prelim ballot with < 6
  substantive rows; elim and forfeit ballots need only the winner). `GET /admin/tournaments/{id}/debates` (rounds + debates + flags) and `GET /admin/results/attention`
  (tournaments with a flagged debate, newest first) share it; both keep a constant query count.
  `GET /admin/tournaments/{id}/teams` (teams with school, members, debate count) feeds the Teams tab.
  `GET /admin/tournaments/{id}/delete-info` counts what a delete removes, and
  `DELETE /tournaments/{id}` also drops the profiles of debaters / judges left with no history.
  Profiles still go stale after any results write until `POST /stats/refresh`.
- `app/services/tabbycat.py` — importer that pulls a tournament from a
  [Tabbycat](https://tabbycat.readthedocs.io) instance. **The draw decides the format**: before
  anything is created it fetches the rounds list and the first drawn round's pairings (kept and
  reused by the round loop, so no extra request); a four-team pairing makes it BP
  (`ImportReport.format`, `bp_format` info). Schools, teams, people, rounds and motions go through
  the same code and identity matching for both; only the pairings differ (`_import_bp_pairing` /
  `_import_bp_ballots`, the BP counterparts of the two-team path, same scoresheet selection: the
  latest version per judge, a consensus sheet credited to the chair). A BP sheet's team `points`
  give the rank (4 - points); an elim sheet without points gives `advanced` from `win`; elim
  speeches carry no score and store nothing. A BP team needs two speakers for `team_size`. A
  stray four-team pairing in a two-team tab is still skipped (`bp_debate`). Anything else that
  doesn't map is skipped, not aborted — see the `skipped` list in `ImportReport`. There is no
  `tabbycat_id` column, so re-importing the same tab (same site and slug) is not idempotent and
  raises `409`.
  - `ImportReport.issues` is the structured version: `ImportIssue {severity, code, message,
    kind?, upstream_url?, candidates, suggested}`. `blocking` (already imported, no debates,
    override target gone) makes a real import roll back and raise `ImportBlocked` (422 on
    `/tournaments/import`); `decision` is a school with no exact key match but a fuzzy one
    (`school_similar`, see below) or a new person with a namesake (`person_namesake`) or whose
    email belongs to someone with another name (`email_other_name`); `warning` is everything
    `_skip` records plus team size / no adjudicator / debates without a winner (per-round counts) / similar
    tournament name; `info` summarises matches. New skip sites call `_skip(report, msg, code)`;
    new checks that shouldn't land in the legacy `skipped` list call `_issue`.
  - **Matching rule: a wrong match is far worse than a missed one** (there's no un-merge; a
    missed match is just a merge later). A silent match or a preselected suggestion needs strong
    evidence; when unsure, create new and leave a decision showing the candidates.
  - **Schools**: auto-match is `institution_key` equality only. Candidates: Jaro-Winkler >= 0.85,
    containment, or the same `school_tokens` (generic words like the / of / school / college
    dropped, `S.`/`Saint` -> `st`). A score never suggests anything (Nalanda / Ananda score
    0.95): `_suggest_school` uses `school_relation` — `same` words up to spelling (exactly one
    such school) is suggested, `subset` (extra words only at the end: "Hillwood College" vs
    "... Kandy") leaves it to a human, `different` (branches: "Gateway College Negombo" vs
    "... Dehiwala"; or extra words in front: "Ladies' College" vs "Muslim Ladies' College")
    suggests "new".
    Upstream institutions named Swing / Composite / Mixed / Independent aren't schools: their
    teams and new speakers get no school (`composite_school` info).
  - **People** (`_upsert_person`): names are compared by `person_key` (`name_key` with dots and
    spaces both separators, emoji / symbols dropped: "S.M. Yuthmi" == "S. M. Yuthmi",
    "Vidath Marasinghe 🥈" == "Vidath Marasinghe"), via a per-run, per-model index
    `{person_key: [rows]}` (`_build_person_index`; rows created this run are added to it). Only a
    strong name (`_strong_name`: two words longer than an initial) is matched or suggested by name;
    "Akindu" or "K. Perera" with a namesake is always suggested "new". Both sides giving a different
    email or gender rules a namesake out of matching / suggesting. Email matches need
    `_names_compatible` names; an unknown email still falls through to name + school. **Judges
    represent different schools at different tournaments**, so a judge with a strong name and exactly
    one eligible namesake anywhere is linked with no decision (`how="name"`, `judge_other_school`
    info; their `institution_id` is left alone); several copies raise a decision suggesting the one
    with the most panels. Each adjudicator is listed once per tournament, so two of one name stay two
    judges (`same_name_twice`, via `claimed`). Debaters do dedupe within a run by email / name +
    school (reserves are listed on two teams). A debater namesake at another school who debated
    within `DEBATER_RECENT_DAYS` gets no suggestion (may have switched schools); an older one is
    suggested "new".
    **Close names** (`text.name_relation`: `spelling` = exactly one word spelt differently,
    `middle` name added / dropped, `reordered`, `initials`; "Sethula Senhas" / "Sethuja Sehas" differ
    in two words so are unrelated) are never linked silently. With no exact namesake and a strong
    name, eligible close rows (not created or claimed this run, no email / gender conflict; for
    debaters a related school: same / unknown / `school_relation` same or subset, judges any school)
    raise a `person_similar` decision. One candidate is preselected (judges: the busiest), several
    leave it to a human; a dry run applies the suggestion like `person_namesake`; "new" rules it out.
  - `ImportOverrides` (upstream URL -> local id or `"new"`, per kind) applies the decisions.
    `tournament_date` is used for `tournament.date` only when no round has `starts_at`.
    An id override wins over every match; `"new"` only rules out the fuzzy candidates /
    namesakes, so exact key / email / name + school matches still apply (`Institution.name`
    is unique, and a school made by an earlier tournament in the batch must be reused).
    Candidates never include rows created in the same run (a dry run rolls them back).
  - `cache_dir` + `offline=True` replays staged responses without the key or the network.
- **Console imports** (`app/services/imports.py`, `admin/imports.py` at `/admin/imports`,
  models `ImportBatch` / `ImportJob` in `app/models/tabbycat_import.py`). A batch of CSV rows
  (tournament URL + optional API key, parsed by `parse_tabbycat_url`) becomes one job per
  tournament: `queued_check -> checking -> ready -> queued_import -> importing -> imported`
  (or `failed` / `discarded`; status is plain text, not a native enum).
  - **API keys are never stored.** The check is a dry run with the key held in memory; every
    upstream response is staged in `settings.import_staging_dir/<job id>/` (git-ignored; holds
    speaker emails). The import replays the staged data offline with the saved decisions, so
    it imports exactly what was reviewed. Staging is removed after import / a blocking
    check, and at startup when older than `import_staging_ttl_days`. A discard ("Leave out")
    keeps it so `POST /jobs/{id}/restore` can undo it (back to `ready` with the decisions, or
    `failed` "check again" once the staging is gone). Missing staging
    at import time fails the job with "check again".
  - **Runner**: one `ThreadPoolExecutor(max_workers=1)` per process, plus a global lock
    (`pg_advisory_lock` on Postgres, a `threading.Lock` otherwise) so checks and imports run one
    at a time across gunicorn workers, in batch order. Status changes go through
    `_transition` (only from the expected state, so a discarded queued job is left alone).
    Progress goes to the job row (throttled to 1/s) and an in-process dict; with the
    in-memory SQLite engine (`StaticPool`, one shared connection) nothing is written mid-run,
    since a second session's commit would commit the dry run too.
  - **Recovery**: a heartbeat thread touches this process's active jobs every 30 s; reads of
    the batch list / a batch fail any active job not owned by this process whose `updated_at`
    is older than `import_stale_seconds` ("The server restarted while ..."). The import tables'
    datetimes are `timestamptz`: an aware value in a plain `timestamp` column is stored in the
    Postgres session's time zone and read back naive, which would skew that comparison.
  - After a batch imports anything and `refresh_stats` is set, `refresh_profiles` runs once.
  - `run` refuses (409) jobs that aren't `ready`, have a blocking issue or an undecided
    `decision`; the check preselects each suggestion. `settings.import_run_inline` (True in
    `conftest.py`) runs jobs inside the request; `conftest.py` also points the staging dir at
    `tmp_path`.
- **Merge screen** (`app/services/merge_candidates.py`, `admin/merge.py` at `/admin/merge`,
  board-only): `GET /admin/merge/{schools|debaters|judges}` lists groups `{reasons, same_tournament,
  members}` of likely duplicates with per-member stats (grouped queries, constant count; asserted in
  `tests/test_merge_candidates.py`). People are related by equal `person_key` ("same name") or
  `name_relation`; debaters only at a related school (the `schools.py` derived school), judges
  anywhere; schools by `institution_key` equality, `school_relation` same ("spelling") or subset
  ("extra words", listed last). `same_tournament` lists tournaments where two members both
  appear (likely two people). `POST /admin/merge/{kind}` `{target_id, source_ids}` merges all sources
  in one commit (`merge_debaters_many` / `merge_judges_many`, built on non-committing
  `_merge_*_into`; schools reuse `merge_institutions`) and any failure rolls everything back;
  `POST .../dismiss` `{ids}` marks every pair "not the same". Those marks are `MergeDismissal` rows
  (`kind`, `low_id < high_id`, unique per pair, no FK because the ids span tables): merges and
  `delete_*` remove the rows that mention the removed ids (`merge.forget_dismissals`) - a new
  mergeable kind must do the same. `find_duplicates` (`/admin/{debaters,judges}/duplicates`) stays
  exact-name, keyed by `person_key`, any school.
- Static routes such as `/merge`, `/duplicates`, `/similar`, `/merge-info` must be declared
  **before** `/{id}` in their router, or the int path parameter claims them and returns 422.
- Auth: `app/models/user.py` (`User`, `AuthSession`), `app/core/security.py` (argon2 via
  `pwdlib`, token hashing), `app/services/auth.py` (create/resolve/revoke sessions), and
  `app/api/v1/endpoints/auth.py`. Dependencies in `app/api/deps.py`: `CurrentUserDep`,
  `require_board` / `BoardUserDep`, and `require_board_for_writes`. Access is set where
  routers are included in `app/api/v1/router.py`, not per endpoint: the public resource
  routers get `require_board_for_writes` (reads open, writes board-only), and the
  `app/api/v1/endpoints/admin/` package (mounted at `/admin`) gets `require_board`. New
  management endpoints go in that package so they inherit it.
- Management console (all under `app/api/v1/endpoints/admin/`, board-only):
  - `app/api/crud.py` — `add_crud_routes()` generates POST / GET list / GET / PATCH / DELETE
    for a plain admin resource from its models, a `ListParams` filter subclass (each field is
    an equality filter, except those named in its `custom` class var, which go to the
    `filter_hook(statement, params)`), `parents` (FK fields 404-checked before
    insert/update) and an optional `on_save(session, obj, user)` hook (validation, stamping
    who changed it). Use it for new plain-CRUD tables; hand-write anything that
    computes or touches several tables (see `convert_lead` in `admin/outreach.py`). PATCH
    rejects explicit nulls on NOT NULL columns with 422 instead of letting them 409.
  - Member schools: `Membership` (one per school per calendar year), `SchoolContact`,
    `SchoolAchievement`, `SchoolParticipation` (manual history for tournaments that were
    never imported), `Feedback` (optional institution / tournament / judge subject) and
    `OutreachLead`. `app/services/schools.py` derives membership standing
    (member / lapsed / former / never + `irregular`) and builds the schools list and a
    school's detail; tournament history merges imported Team → Tournament rows with the
    manual ones.
  - `Institution` has `kind` and `district` but deliberately **no notes column**:
    `InstitutionPublic` is served by the public `GET /institutions`, so anything internal
    goes on the admin-only tables.
  - Finance (`admin/finance.py`, `app/services/finance.py`): `Account` (opening balance +
    `opening_date`), `FinanceCategory` (income / expense; defaults seeded by
    `ensure_default_categories()` at startup and in `make db-create`), `Subscription` and
    `Transaction`. The cross-field ledger rules are `validate_transaction()` (run from the
    factory's `on_save`, so creates and PATCHes both go through it); `account_balances()`
    counts money by when it moved (`coalesce(reimbursed_on, occurred_on)`, pending
    reimbursements excluded) while `finance_summary()` counts spending by `occurred_on`.
    Actions that create transactions for something else — `record_subscription_payment`,
    `record_membership_payment`, `mark_reimbursed` — are hand-written endpoints. The service
    raises `FinanceInvalid` / `FinanceConflict`; `finance_errors()` maps them to 422 / 409.
    The CSV export escapes formula-leading cells (`csv_cell`).
  - Squads (`admin/squads.py`, `app/services/squads.py`): `Squad` (kind national /
    development + a free-text `season` such as `2025/26`, unique per kind), `SquadMember`
    (a `Debater`, role, dates; unique per squad) and `SquadStaff` (a name + free-text role,
    optional `person_id`). `GET /admin/squads/{id}/roster` returns the squad with debater and
    school names in one call. Squad lists order by season only: enum columns sort by name on
    SQLite but by declaration order on Postgres, so never rely on ordering by an enum.
  - Trips (`admin/trips.py`, `app/services/trips.py`): `Trip` (free-text `event` such as
    `WSDC` groups trips for forecasts), `TripTraveller` (just a name: not linked to debaters,
    judges or people), `TripBudgetLine` and `TripDirectCost`. **A trip's actual cost has two
    sources.** The DC pays from its accounts: ledger expenses carrying `Transaction.trip_id` +
    `trip_cost_category` (+ optional `trip_traveller_id`; a pending reimbursement counts,
    it's spent). Families pay some costs directly: `TripDirectCost`, which is deliberately
    **never a ledger transaction** because the money never touched a DC account, so the
    finance dashboard and balances only see the DC's own spending. `trip_costs()` adds both
    per category and per traveller (plus a "Shared" row for lines naming nobody) and divides
    by the traveller count for per-person figures. `trip_forecast()` averages per-person cost
    by category across completed same-event trips (case-insensitive) that had travellers and
    some actual cost, then scales to a traveller count; `apply_forecast` / `copy_budget`
    (optionally scaled by travellers ÷ source travellers) write budget lines. The rules live
    in the service (`TripInvalid` / `TripConflict`, mapped to 422 / 409 by `trip_errors()`).
    Trip fields on a transaction are validated in `validate_transaction()`: expenses only, a
    category whenever a trip is set, and the traveller must be on that trip. Budget lines and
    direct costs check the same traveller rule in their `on_save`.
  - `add_crud_routes` also takes an optional `before_delete(session, obj)` hook, used by
    trips, workshops and people to refuse a delete with a clear message ("unlink or delete
    its N ledger expenses first") before the FK would produce a generic 409.
  - `Person` (`admin/people.py`, `app/services/people.py`) is the DC's own people;
    `User.person_id` links a console account to one (`ON DELETE SET NULL`). Board roles,
    transactions and subscriptions are history, so a person named on any of them can't be
    deleted: `person_references()` + a `before_delete` hook give a 409 that says which.
    Facilitator links cascade and tasks become unassigned. `person_detail()` gathers
    everything about one person; `board()` splits `BoardRole` terms into current / upcoming
    / past.
  - Tasks (`admin/tasks.py`, `app/services/tasks.py`): only the board writes them. The one
    volunteer-facing endpoint is `GET /api/v1/me/tasks` (`app/api/v1/endpoints/me.py`),
    mounted **outside** `/admin` with `CurrentUserDep` and deliberately read-only: it
    returns the tasks of the signed-in user's linked person. Being a GET outside `/admin`, it
    isn't in `test_auth.py`'s `_protected_routes()`; `tests/test_tasks.py` covers it
    explicitly (anon 401, own tasks only, no write methods). Don't add volunteer writes
    without revisiting that test.
  - Workshops (`admin/workshops.py`, `app/services/workshops.py`): `Workshop`,
    `WorkshopSchool` (institution + student count; unique per workshop) and
    `WorkshopFacilitator` (person + role). Money is ledger rows with
    `Transaction.workshop_id` (income or expense, never a transfer — `validate_transaction`);
    a workshop with ledger rows can't be deleted (`before_delete`). `Feedback.workshop_id`
    and the task links are `SET NULL`. `merge_institutions` combines two merged schools'
    attendance at one workshop into one row with the students added up.
  - Tournament ops (`admin/tournament_ops.py`, `app/services/tournament_ops.py`) and the
    judge registry (`admin/judges.py`, `app/services/judges.py`). **Admin data about
    tournaments and judges goes in side tables** — `TournamentOps` (1:1 settings; no row =
    defaults), `TournamentRegistration`, `JudgeRecord` (1:1), `JudgeAffiliation` — because
    `TournamentPublic` / `JudgePublic` are served by the open API. Ops rows combine the
    board's registrations with counts derived from the tab in grouped queries
    (`_teams_by_school`, `_judges_by_school`; trainee seats don't count as judges
    provided); overrides win, and a tournament with no imported teams reports fielded /
    provided as `None` rather than 0. Judge involvement is computed live from `DebateJudge`
    (so it's current right after an import), unlike the materialized `JudgeProfile`. Merges:
    `merge_institutions` repoints registrations (409 when two merged schools registered for
    the same tournament) and affiliations; `merge_judges` moves affiliations (dropping exact
    duplicates) and the `JudgeRecord` (filling the target's blanks if it has one). Judge and
    tournament deletes cascade to these tables; institution deletes are guarded.
- `app/services/registrations.py` + `scripts/import_registrations.py` (`make
  import-registrations`) — the yearly Google Form registration import. Headers are matched
  by prefix so small form edits don't break it. Resolution order per row: explicit id in the
  mapping → exact `institution_key` match → `"new"` in the mapping → new institution if
  nothing is even similar → otherwise *ambiguous* (blocks the import). The exact match has
  to come before `"new"`, or a re-run would try to recreate the schools the first run made.
  Dry runs do the whole import and roll back; re-runs are no-ops (fill-blanks only). Tests
  use a fake CSV with the real form headers — never commit the real sheet (student PII).
- Contacts have a coarse `role` (incl. `student`) plus a free-text `title`, and secondary
  email/phone. Membership `payment_proof_url` / `request_letter_url` are validated to
  http(s) (`http_url` in `app/models/membership.py`) because the console renders them as
  links.
- **New FKs to institution / judge / tournament need three things**: repoint them in the
  matching merge in `app/services/merge.py`, count them in the `delete_*` 409 guard (or make
  them `ondelete="SET NULL"` when the row should outlive the parent — feedback and
  achievements do this for tournaments and judges, outreach leads for institutions), and a
  test. `merge_institutions` refuses (409) when two of the merged schools hold a membership
  for the same year rather than dropping one. `Transaction.institution_id` /
  `tournament_id` / `membership_id` are `SET NULL` (the money still happened) and the
  institution merge repoints them.
- **Debater FKs**: `SquadMember.debater_id` is a plain FK. `merge_debaters` repoints it and,
  when both debaters are on the same squad, drops the source's row (like `TeamMember`);
  `delete_debater` is a 409 while the debater is on a squad. Trip links are lenient where the
  history should survive: `Trip.squad_id` / `tournament_id` and `TripTraveller` links on
  budget lines, direct costs and transactions are `SET NULL`; trip children cascade with the
  trip; `Transaction.trip_id` is a plain FK, so deleting a trip that has ledger expenses is a
  409. Adding the trip columns to an existing dev database is a one-off additive `ALTER`
  (see Schema changes). Public `GET /debaters` takes `q` (case-insensitive name contains,
  LIKE wildcards escaped) so the console's roster picker can search server-side.
- Schema changes: there are no migrations. `create_all` adds new tables on startup but never
  new columns, so a new column on an existing table needs a dev DB reset or a one-off
  `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`. Enum columns are native Postgres enums whose
  labels are the member **names** (`SCHOOL`, not `school`), so an ALTER must create the type
  with those labels first.
- `app/core/config.py` — `pydantic-settings` config read from `.env` with `extra="ignore"`,
  so a typo'd env var name is silently ignored rather than erroring.

## Conventions

- Python 3.14, full type hints, `X | None` union syntax (not `Optional`).
- Keep model/schema/endpoint changes consistent: adding a field to a table model usually
  means updating its `*Create`/`*Public`/`*Update` counterparts too.
- Match existing router error-handling patterns (`get_or_404`, catching `IntegrityError`
  for conflicts) rather than introducing new patterns.
- No linter/formatter is configured in this repo — match surrounding style by hand.

## Stats semantics

Deliberate choices, mostly inherited from the Java app (v1):

- **Debater speaker average is prelim-only.** `average_speaker_score`, `speaker_score_stdev`,
  `total_speeches`, `speaker_rank` and `speaker_score_percentile` are computed from prelim
  round scores only. `iron_person_count` still counts prelims and elims.
- **Judge `score_stdev` uses substantive speeches only**, since replies are on a half scale.
  `average_reply` is still reported separately.
- **Debater content / style / strategy averages follow the same rule**: one panel mean per speech,
  substantive positions and prelims only, so the three add up to the speaker average (barring iron speakers).
- Round scores are normalized as panel mean → drop replies → max over positions spoken
  (iron merge).
- Kept from v2 on purpose: leniency/harshness as means, competition ranking for ties, and
  quartiles in the global distribution.
- Tournament stats are computed per request; debater/judge profiles are materialized by
  `POST /stats/refresh` and go stale after merges or imports until it is re-run.
- **Every figure above is two-team only.** Profiles, ranks, percentiles, field means and the
  Schools League are computed from the two-team tables, so importing a BP tournament changes
  none of them. BP speaks (~75 on a 100 scale, two a side) aren't comparable with two-team
  speaks; BP figures get their own pages rather than being folded in.

Production access (Vercel, Neon), deploy checks and past outages: see `instructions.md`.
