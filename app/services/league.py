"""The DC Schools League table, and the BP league that mirrors it.

There is one league per format and season: a `LeagueTournament` or `LeagueAdjustment` says which
(`format`, two-team by default), and a BP league tournament links only a BP tab. The rules are the
same for both; a BP finish comes from the BP elims (`bp_brackets`), where the final's three other
teams are each runner-up.

Per league tournament a school scores:
- **knockout points** for its *best* team in the open (primary) bracket: champion 8, runner-up
  6, semi 4, quarter 2, octo / partial octo 1, double-octo / partial double-octo 0.5. A
  `LeagueResult` entered by the board replaces the computed finish (it is the only source for
  a tournament that was never imported);
- **hosting points** by the size the board entered (24-29 teams 2, 30-35 4, 36+ 6), split
  equally between the tournament's hosts. No host means an external organizer: nobody scores;
- any `LeagueAdjustment` tied to it. Adjustments with no tournament form an "Other" column.

Depth, not the public finish label, decides the points: `Bracket.depths` counts rounds from the
final, so a partial octo play-in before byes is an octo (depth 3) and the round before it a
double octo (depth 4), however many debates those rounds had.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date as Date

from sqlmodel import Session, SQLModel, select

from app.models import (
    DebateFormat,
    Institution,
    LeagueAdjustment,
    LeagueFinish,
    LeagueHost,
    LeagueResult,
    LeagueResultIn,
    LeagueTournament,
    LeagueTournamentCreate,
    LeagueTournamentUpdate,
    Team,
    Tournament,
)
from app.services.formats import TWO_TEAM, tournament_is
from app.services.public_site import cache
from app.services.public_site.brackets import Bracket, derive_brackets
from app.services.public_site.loaders import institution_refs, tournament_refs
from app.services.public_site.overview import season_of
from app.services.public_site.schemas import InstitutionRef, TournamentRef
from app.services.public_site.snapshots import elim_rounds_by_tournament

PLAYOFF_SPOTS = 4

KNOCKOUT_POINTS: dict[LeagueFinish, float] = {
    LeagueFinish.CHAMPION: 8,
    LeagueFinish.FINALIST: 6,
    LeagueFinish.SEMI: 4,
    LeagueFinish.QUARTER: 2,
    LeagueFinish.OCTO: 1,
    LeagueFinish.DOUBLE_OCTO: 0.5,
}
FINISH_LABELS: dict[LeagueFinish, str] = {
    LeagueFinish.CHAMPION: "Champion",
    LeagueFinish.FINALIST: "Runner-up",
    LeagueFinish.SEMI: "Semi-finalist",
    LeagueFinish.QUARTER: "Quarter-finalist",
    LeagueFinish.OCTO: "Octo-finalist (incl. partial)",
    LeagueFinish.DOUBLE_OCTO: "Partial double-octo finalist",
}
# Rounds from the final at which a team went out (the finalist is 0, champion handled apart).
FINISH_BY_DEPTH: dict[int, LeagueFinish] = {
    0: LeagueFinish.FINALIST,
    1: LeagueFinish.SEMI,
    2: LeagueFinish.QUARTER,
    3: LeagueFinish.OCTO,
    4: LeagueFinish.DOUBLE_OCTO,
}
# (fewest teams, most teams or None, points): checked in order.
HOSTING_BANDS: list[tuple[int, int | None, float]] = [(24, 29, 2), (30, 35, 4), (36, None, 6)]
FINISH_ORDER = list(KNOCKOUT_POINTS)


def hosting_points(team_count: int | None) -> float:
    if team_count is None:
        return 0
    for low, high, points in HOSTING_BANDS:
        if team_count >= low and (high is None or team_count <= high):
            return points
    return 0


def better(a: LeagueFinish | None, b: LeagueFinish | None) -> LeagueFinish | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if FINISH_ORDER.index(a) <= FINISH_ORDER.index(b) else b


def _round(x: float) -> float:
    return round(x, 2)


# --- response ---------------------------------------------------------------------------


class LeagueKnockoutRule(SQLModel):
    finish: LeagueFinish
    label: str
    points: float


class LeagueHostingRule(SQLModel):
    min_teams: int
    max_teams: int | None = None
    points: float


class LeagueRules(SQLModel):
    knockout: list[LeagueKnockoutRule]
    hosting: list[LeagueHostingRule]


class LeagueColumn(SQLModel):
    # The league tournament; None for the "Other" column of adjustments with no tournament.
    id: int | None = None
    tournament: TournamentRef | None = None  # the imported tab, when there is one
    name: str
    label: str
    date: Date | None = None
    organizer_note: str | None = None
    hosts: list[InstitutionRef] = []
    team_count: int | None = None
    hosting_points: float = 0


class LeagueAdjustmentNote(SQLModel):
    points: float
    reason: str


class LeagueCell(SQLModel):
    column: int  # index into `League.tournaments`
    points: float
    finish: LeagueFinish | None = None
    team_name: str | None = None
    # The imported team behind a computed finish; None for a finish the board entered.
    team_id: int | None = None
    manual: bool = False  # the finish was entered by the board, not computed from the tab
    hosting: float = 0
    adjustments: list[LeagueAdjustmentNote] = []


class LeagueRow(SQLModel):
    rank: int
    institution: InstitutionRef
    total: float
    knockout: float
    hosting: float
    adjustments: float
    cells: list[LeagueCell]


class League(SQLModel):
    format: DebateFormat = TWO_TEAM
    season: int
    seasons: list[int]  # newest first
    tournaments: list[LeagueColumn]
    rows: list[LeagueRow]
    playoff_spots: int = PLAYOFF_SPOTS
    rules: LeagueRules


def rules() -> LeagueRules:
    return LeagueRules(
        knockout=[
            LeagueKnockoutRule(finish=f, label=FINISH_LABELS[f], points=p)
            for f, p in KNOCKOUT_POINTS.items()
        ],
        hosting=[LeagueHostingRule(min_teams=lo, max_teams=hi, points=p) for lo, hi, p in HOSTING_BANDS],
    )


# --- computed results -------------------------------------------------------------------


@dataclass
class ComputedFinish:
    finish: LeagueFinish
    team_id: int
    team_name: str


@dataclass
class UnattributedTeam:
    tournament_id: int
    team_id: int
    team_name: str
    finish: LeagueFinish


@dataclass
class ComputedResults:
    # tournament_id -> institution_id -> the school's best finish in the primary bracket
    best: dict[int, dict[int, ComputedFinish]]
    # Teams that earned a finish but have no school, so the points go nowhere.
    unattributed: list[UnattributedTeam]
    # Tournaments with no elimination rounds, and those whose primary bracket has no champion.
    no_elims: set[int]
    no_champion: set[int]


def _bracket_finish(bracket: Bracket, team_id: int) -> LeagueFinish | None:
    if team_id == bracket.champion_team_id:
        return LeagueFinish.CHAMPION
    depth = bracket.depths.get(team_id)
    return FINISH_BY_DEPTH.get(depth) if depth is not None else None


def computed_results(session: Session, tournament_ids: list[int], fmt: DebateFormat = TWO_TEAM) -> ComputedResults:
    """Best finish per school per tournament, from the tabs: a few queries however many."""
    result = ComputedResults(best={}, unattributed=[], no_elims=set(), no_champion=set())
    if not tournament_ids:
        return result
    finishes: dict[int, dict[int, LeagueFinish]] = {}
    if fmt == DebateFormat.BP:
        from app.services.public_site.bp import bp_brackets  # bp.py reads the league for its debater page

        for tid, bracket in bp_brackets(session, tournament_ids).items():
            if not bracket.has_elims:
                result.no_elims.add(tid)
                continue
            if bracket.champion is None:
                result.no_champion.add(tid)
            by_team = {
                team_id: finish
                for team_id, depth in bracket.depths.items()
                if (finish := FINISH_BY_DEPTH.get(depth)) is not None
            }
            if bracket.champion is not None:
                by_team[bracket.champion] = LeagueFinish.CHAMPION
            finishes[tid] = by_team
        tournament_ids = []  # the two-team brackets below are skipped
    elims = elim_rounds_by_tournament(session, tournament_ids=tournament_ids) if tournament_ids else {}
    for tid in tournament_ids:
        brackets = derive_brackets(elims.get(tid, []))
        primary = next((b for b in brackets if b.primary), None)
        if primary is None:
            result.no_elims.add(tid)
            continue
        if primary.champion_team_id is None:
            result.no_champion.add(tid)
        by_team = {}
        for team_id in primary.team_ids:
            finish = _bracket_finish(primary, team_id)
            if finish is not None:
                by_team[team_id] = finish
        finishes[tid] = by_team

    wanted = [team_id for by_team in finishes.values() for team_id in by_team]
    teams = {
        team_id: (name, institution_id)
        for team_id, name, institution_id in session.exec(
            select(Team.id, Team.name, Team.institution_id).where(Team.id.in_(wanted or [-1]))
        ).all()
    }
    for tid, by_team in finishes.items():
        best: dict[int, ComputedFinish] = {}
        for team_id, finish in sorted(by_team.items()):
            name, institution_id = teams.get(team_id, (f"Team {team_id}", None))
            if institution_id is None:
                result.unattributed.append(UnattributedTeam(tid, team_id, name, finish))
                continue
            current = best.get(institution_id)
            if current is None or FINISH_ORDER.index(finish) < FINISH_ORDER.index(current.finish):
                best[institution_id] = ComputedFinish(finish, team_id, name)
        result.best[tid] = best
    return result


# --- the table --------------------------------------------------------------------------


def seasons(session: Session, fmt: DebateFormat = TWO_TEAM) -> list[int]:
    found = set(session.exec(select(LeagueTournament.season).where(LeagueTournament.format == fmt).distinct()).all())
    found |= set(session.exec(select(LeagueAdjustment.season).where(LeagueAdjustment.format == fmt).distinct()).all())
    return sorted(found, reverse=True)


def column_label(lt: LeagueTournament, tournament: TournamentRef | None) -> str:
    if lt.label:
        return lt.label
    if tournament is not None and tournament.abbr:
        return tournament.abbr
    return lt.name


def league_tournaments(session: Session, season: int, fmt: DebateFormat = TWO_TEAM) -> list[LeagueTournament]:
    rows = session.exec(
        select(LeagueTournament).where(LeagueTournament.season == season, LeagueTournament.format == fmt)
    ).all()
    return sorted(rows, key=lambda lt: (lt.date is None, lt.date or Date.min, lt.name.lower(), lt.id))


def hosts_by_tournament(session: Session, ids: list[int]) -> dict[int, list[int]]:
    hosts: dict[int, list[int]] = defaultdict(list)
    for lt_id, institution_id in session.exec(
        select(LeagueHost.league_tournament_id, LeagueHost.institution_id)
        .where(LeagueHost.league_tournament_id.in_(ids or [-1]))
        .order_by(LeagueHost.id)
    ).all():
        hosts[lt_id].append(institution_id)
    return hosts


@dataclass
class _Cell:
    finish: LeagueFinish | None = None
    team_name: str | None = None
    team_id: int | None = None
    manual: bool = False
    hosting: float = 0
    adjustments: list[LeagueAdjustmentNote] | None = None

    @property
    def knockout(self) -> float:
        return KNOCKOUT_POINTS[self.finish] if self.finish is not None else 0

    @property
    def adjustment_total(self) -> float:
        return sum(a.points for a in self.adjustments or [])


def build_league(session: Session, season: int | None, fmt: DebateFormat = TWO_TEAM) -> League:
    all_seasons = seasons(session, fmt)
    resolved = season if season is not None else (all_seasons[0] if all_seasons else Date.today().year)

    lts = league_tournaments(session, resolved, fmt)
    lt_ids = [lt.id for lt in lts]
    hosts = hosts_by_tournament(session, lt_ids)
    manual = session.exec(
        select(LeagueResult).where(LeagueResult.league_tournament_id.in_(lt_ids or [-1]))
    ).all()
    adjustments = session.exec(
        select(LeagueAdjustment)
        .where(LeagueAdjustment.season == resolved, LeagueAdjustment.format == fmt)
        .order_by(LeagueAdjustment.id)
    ).all()
    linked = [lt.tournament_id for lt in lts if lt.tournament_id is not None]
    computed = computed_results(session, linked, fmt)
    tournaments = tournament_refs(session, linked)

    # (institution_id, column index) -> cell
    cells: dict[tuple[int, int], _Cell] = defaultdict(_Cell)
    columns: list[LeagueColumn] = []
    column_of: dict[int, int] = {}
    for index, lt in enumerate(lts):
        column_of[lt.id] = index
        tref = tournaments.get(lt.tournament_id) if lt.tournament_id is not None else None
        points = hosting_points(lt.team_count)
        lt_hosts = hosts.get(lt.id, [])
        columns.append(
            LeagueColumn(
                id=lt.id,
                tournament=tref,
                name=lt.name,
                label=column_label(lt, tref),
                date=lt.date,
                organizer_note=lt.organizer_note,
                team_count=lt.team_count,
                hosting_points=points,
            )
        )
        for institution_id in lt_hosts:
            cells[(institution_id, index)].hosting = points / len(lt_hosts)
        if lt.tournament_id is not None:
            for institution_id, best in computed.best.get(lt.tournament_id, {}).items():
                cell = cells[(institution_id, index)]
                cell.finish, cell.team_name, cell.team_id = best.finish, best.team_name, best.team_id

    for result in manual:
        cell = cells[(result.institution_id, column_of[result.league_tournament_id])]
        cell.finish, cell.team_name, cell.manual = result.finish, result.team_name, True
        cell.team_id = None  # the board's result names a team only as text

    other: int | None = None
    for adj in adjustments:
        index = column_of.get(adj.league_tournament_id) if adj.league_tournament_id is not None else None
        if index is None:
            if other is None:
                other = len(columns)
                columns.append(LeagueColumn(name="Other adjustments", label="Other"))
            index = other
        cell = cells[(adj.institution_id, index)]
        cell.adjustments = (cell.adjustments or []) + [LeagueAdjustmentNote(points=adj.points, reason=adj.reason)]

    host_ids = {i for ids in hosts.values() for i in ids}
    inst = institution_refs(session, {i for i, _ in cells} | host_ids)
    for column in columns:
        if column.id is not None:
            column.hosts = [inst[i] for i in hosts.get(column.id, []) if i in inst]

    by_school: dict[int, list[tuple[int, _Cell]]] = defaultdict(list)
    for (institution_id, index), cell in cells.items():
        by_school[institution_id].append((index, cell))

    rows: list[LeagueRow] = []
    for institution_id, entries in by_school.items():
        if institution_id not in inst:
            continue
        entries.sort(key=lambda e: e[0])
        knockout = sum(c.knockout for _, c in entries)
        hosting = sum(c.hosting for _, c in entries)
        adjusted = sum(c.adjustment_total for _, c in entries)
        total = _round(knockout + hosting + adjusted)
        has_adjustment = any(c.adjustments for _, c in entries)
        if total <= 0 and not has_adjustment:
            continue
        rows.append(
            LeagueRow(
                rank=0,
                institution=inst[institution_id],
                total=total,
                knockout=_round(knockout),
                hosting=_round(hosting),
                adjustments=_round(adjusted),
                cells=[
                    LeagueCell(
                        column=index,
                        points=_round(c.knockout + c.hosting + c.adjustment_total),
                        finish=c.finish,
                        team_name=c.team_name,
                        team_id=c.team_id,
                        manual=c.manual,
                        hosting=_round(c.hosting),
                        adjustments=c.adjustments or [],
                    )
                    for index, c in entries
                ],
            )
        )

    rows.sort(key=lambda r: (-r.total, r.institution.name.lower(), r.institution.id))
    for position, row in enumerate(rows):
        # Competition ranking: 1, 2, 3, 3, 5.
        row.rank = rows[position - 1].rank if position and row.total == rows[position - 1].total else position + 1

    return League(
        format=fmt,
        season=resolved,
        seasons=all_seasons,
        tournaments=columns,
        rows=rows,
        rules=rules(),
    )


def league(session: Session, season: int | None, fmt: DebateFormat = TWO_TEAM) -> League:
    # The trailing version retires rows cached before `LeagueCell.team_id` existed.
    key = ("league", season or "", 2) if fmt == TWO_TEAM else ("bp_league", season or "", 1)
    return cache.persisted(session, key, lambda: build_league(session, season, fmt))


# --- a debater's share --------------------------------------------------------------------


class DebaterLeagueEntry(SQLModel):
    """Knockout points a debater's team won for its school at one league tournament."""

    season: int
    label: str
    tournament: TournamentRef | None = None
    institution: InstitutionRef
    team_name: str | None = None
    finish: LeagueFinish
    points: float


class DebaterLeagueSeason(SQLModel):
    """A debater's knockout points for one school in one season, against that school's total."""

    season: int
    institution: InstitutionRef
    points: float  # credited to the debater
    school_total: float  # the school's league total: knockout + hosting + adjustments
    school_knockout: float
    school_hosting: float
    school_adjustments: float
    school_rank: int
    schools: int  # schools on the table
    playoff_spots: int


@dataclass
class DebaterLeague:
    entries: list[DebaterLeagueEntry]  # newest season first, then table order
    seasons: list[DebaterLeagueSeason]  # newest first, then most points
    # Imported tournament id -> the debater's knockout points there (0 when their team was not
    # the one that scored for the school), for every league tournament they took part in.
    points_by_tournament: dict[int, float]


def debater_league(session: Session, team_ids: set[int], fmt: DebateFormat = TWO_TEAM) -> DebaterLeague:
    """Credit every member of a school's scoring team with that team's knockout points.

    Read from the cached table, so it always agrees with `/league`. Hosting points and
    adjustments belong to the school, and a finish the board entered has no roster: neither is
    credited to anyone."""
    result = DebaterLeague(entries=[], seasons=[], points_by_tournament={})
    if not team_ids:
        return result
    linked = session.exec(
        select(LeagueTournament.season, LeagueTournament.tournament_id)
        .join(Team, Team.tournament_id == LeagueTournament.tournament_id)
        .where(Team.id.in_(team_ids), LeagueTournament.format == fmt)
        .distinct()
    ).all()
    for _season, tournament_id in linked:
        result.points_by_tournament[tournament_id] = 0
    for season in sorted({s for s, _t in linked}, reverse=True):
        table = league(session, season, fmt)
        found: list[tuple[int, DebaterLeagueEntry]] = []
        season_rows: list[DebaterLeagueSeason] = []
        for row in table.rows:
            credited = 0.0
            for cell in row.cells:
                if cell.team_id is None or cell.team_id not in team_ids or cell.finish is None:
                    continue
                column = table.tournaments[cell.column]
                points = KNOCKOUT_POINTS[cell.finish]
                entry = DebaterLeagueEntry(
                    season=season,
                    label=column.label,
                    tournament=column.tournament,
                    institution=row.institution,
                    team_name=cell.team_name,
                    finish=cell.finish,
                    points=points,
                )
                found.append((cell.column, entry))
                credited += points
                if column.tournament is not None:
                    result.points_by_tournament[column.tournament.id] = points
            if credited:
                season_rows.append(
                    DebaterLeagueSeason(
                        season=season,
                        institution=row.institution,
                        points=_round(credited),
                        school_total=row.total,
                        school_knockout=row.knockout,
                        school_hosting=row.hosting,
                        school_adjustments=row.adjustments,
                        school_rank=row.rank,
                        schools=len(table.rows),
                        playoff_spots=table.playoff_spots,
                    )
                )
        result.seasons += sorted(season_rows, key=lambda r: -r.points)
        result.entries += [entry for _column, entry in sorted(found, key=lambda f: f[0])]
    return result


# --- admin ------------------------------------------------------------------------------


class LeagueIssue(SQLModel):
    code: str  # unattributed_team / no_elims / no_champion / no_team_count / tournament_gone
    message: str
    league_tournament_id: int | None = None
    tournament_id: int | None = None
    team_id: int | None = None


def league_issues(session: Session, season: int, fmt: DebateFormat = TWO_TEAM) -> list[LeagueIssue]:
    lts = league_tournaments(session, season, fmt)
    lt_by_tournament = {lt.tournament_id: lt for lt in lts if lt.tournament_id is not None}
    hosts = hosts_by_tournament(session, [lt.id for lt in lts])
    manual_counts: dict[int, int] = defaultdict(int)
    for lt_id in session.exec(
        select(LeagueResult.league_tournament_id).where(
            LeagueResult.league_tournament_id.in_([lt.id for lt in lts] or [-1])
        )
    ).all():
        manual_counts[lt_id] += 1
    computed = computed_results(session, list(lt_by_tournament), fmt)

    issues: list[LeagueIssue] = []
    for lt in lts:
        if hosts.get(lt.id) and lt.team_count is None:
            issues.append(
                LeagueIssue(
                    code="no_team_count",
                    message=f"{lt.name}: hosted by a school but no team count, so no hosting points",
                    league_tournament_id=lt.id,
                )
            )
        if lt.tournament_id is None and not manual_counts[lt.id]:
            issues.append(
                LeagueIssue(
                    code="no_results",
                    message=f"{lt.name}: not imported and no results entered",
                    league_tournament_id=lt.id,
                )
            )
    for tid, lt in lt_by_tournament.items():
        if tid in computed.no_elims:
            issues.append(
                LeagueIssue(
                    code="no_elims",
                    message=f"{lt.name}: the imported tab has no elimination rounds",
                    league_tournament_id=lt.id,
                    tournament_id=tid,
                )
            )
        elif tid in computed.no_champion:
            issues.append(
                LeagueIssue(
                    code="no_champion",
                    message=f"{lt.name}: the final has no winner in the tab",
                    league_tournament_id=lt.id,
                    tournament_id=tid,
                )
            )
    for team in computed.unattributed:
        lt = lt_by_tournament[team.tournament_id]
        issues.append(
            LeagueIssue(
                code="unattributed_team",
                message=(
                    f"{lt.name}: {team.team_name} ({FINISH_LABELS[team.finish]}) has no school, "
                    "so its points go to nobody"
                ),
                league_tournament_id=lt.id,
                tournament_id=team.tournament_id,
                team_id=team.team_id,
            )
        )
    return issues


class LeagueTournamentAdmin(SQLModel):
    id: int
    format: DebateFormat = TWO_TEAM
    season: int
    name: str
    label: str | None = None
    column_label: str
    date: Date | None = None
    organizer_note: str | None = None
    team_count: int | None = None
    hosting_points: float
    tournament: TournamentRef | None = None
    hosts: list[InstitutionRef]
    manual_results: int


def admin_tournaments(session: Session, season: int, fmt: DebateFormat = TWO_TEAM) -> list[LeagueTournamentAdmin]:
    lts = league_tournaments(session, season, fmt)
    ids = [lt.id for lt in lts]
    hosts = hosts_by_tournament(session, ids)
    counts: dict[int, int] = defaultdict(int)
    for lt_id in session.exec(
        select(LeagueResult.league_tournament_id).where(LeagueResult.league_tournament_id.in_(ids or [-1]))
    ).all():
        counts[lt_id] += 1
    trefs = tournament_refs(session, [lt.tournament_id for lt in lts])
    inst = institution_refs(session, [i for v in hosts.values() for i in v])
    out = []
    for lt in lts:
        tref = trefs.get(lt.tournament_id) if lt.tournament_id is not None else None
        out.append(
            LeagueTournamentAdmin(
                id=lt.id,
                format=lt.format,
                season=lt.season,
                name=lt.name,
                label=lt.label,
                column_label=column_label(lt, tref),
                date=lt.date,
                organizer_note=lt.organizer_note,
                team_count=lt.team_count,
                hosting_points=hosting_points(lt.team_count),
                tournament=tref,
                hosts=[inst[i] for i in hosts.get(lt.id, []) if i in inst],
                manual_results=counts[lt.id],
            )
        )
    return out


def admin_tournament(session: Session, lt: LeagueTournament) -> LeagueTournamentAdmin:
    return next(row for row in admin_tournaments(session, lt.season, lt.format) if row.id == lt.id)


def season_of_tournament(t: Tournament) -> int | None:
    s = season_of(t)
    return int(s) if s is not None else None


def candidates(session: Session, season: int, fmt: DebateFormat = TWO_TEAM) -> list[TournamentRef]:
    """Imported tournaments of that season that aren't in the league yet."""
    taken = set(
        session.exec(
            select(LeagueTournament.tournament_id).where(LeagueTournament.tournament_id.is_not(None))
        ).all()
    )
    rows = [
        t
        for t in session.exec(select(Tournament).where(tournament_is(fmt))).all()
        if t.id not in taken and season_of_tournament(t) == season
    ]
    rows.sort(key=lambda t: (t.date is None, t.date or Date.min, t.name.lower()))
    refs = tournament_refs(session, [t.id for t in rows])
    return [refs[t.id] for t in rows]


class LeagueResultRow(SQLModel):
    institution: InstitutionRef
    computed_finish: LeagueFinish | None = None
    computed_team_name: str | None = None
    finish: LeagueFinish | None = None  # the manual entry, when there is one
    team_name: str | None = None
    note: str | None = None


class LeagueResults(SQLModel):
    league_tournament_id: int
    imported: bool
    rows: list[LeagueResultRow]


def admin_results(session: Session, lt: LeagueTournament) -> LeagueResults:
    manual = {
        r.institution_id: r
        for r in session.exec(select(LeagueResult).where(LeagueResult.league_tournament_id == lt.id)).all()
    }
    computed: dict[int, ComputedFinish] = {}
    if lt.tournament_id is not None:
        computed = computed_results(session, [lt.tournament_id], lt.format).best.get(lt.tournament_id, {})
    inst = institution_refs(session, set(manual) | set(computed))
    rows = []
    for institution_id in set(manual) | set(computed):
        if institution_id not in inst:
            continue
        c = computed.get(institution_id)
        m = manual.get(institution_id)
        rows.append(
            LeagueResultRow(
                institution=inst[institution_id],
                computed_finish=c.finish if c else None,
                computed_team_name=c.team_name if c else None,
                finish=m.finish if m else None,
                team_name=m.team_name if m else None,
                note=m.note if m else None,
            )
        )

    def order(row: LeagueResultRow) -> tuple[int, str]:
        finish = row.finish or row.computed_finish
        return (FINISH_ORDER.index(finish) if finish else len(FINISH_ORDER), row.institution.name.lower())

    rows.sort(key=order)
    return LeagueResults(league_tournament_id=lt.id, imported=lt.tournament_id is not None, rows=rows)


# --- writes -----------------------------------------------------------------------------


class LeagueInvalid(Exception):
    pass


class LeagueConflict(Exception):
    pass


class LeagueNotFound(Exception):
    pass


def _check_institutions(session: Session, ids: list[int]) -> None:
    if len(set(ids)) != len(ids):
        raise LeagueInvalid("A school is listed twice")
    found = set(session.exec(select(Institution.id).where(Institution.id.in_(ids or [-1]))).all())
    missing = sorted(set(ids) - found)
    if missing:
        raise LeagueNotFound(f"Institution {missing[0]} not found")


def _set_hosts(session: Session, lt: LeagueTournament, host_ids: list[int]) -> None:
    """Replace the hosts. Callers check `host_ids` with `_check_institutions` before writing."""
    for host in session.exec(select(LeagueHost).where(LeagueHost.league_tournament_id == lt.id)).all():
        session.delete(host)
    session.flush()
    for institution_id in host_ids:
        session.add(LeagueHost(league_tournament_id=lt.id, institution_id=institution_id))


def _linked_tournament(session: Session, tournament_id: int, own_id: int | None, fmt: DebateFormat | None) -> Tournament:
    tournament = session.get(Tournament, tournament_id)
    if tournament is None:
        raise LeagueNotFound(f"Tournament {tournament_id} not found")
    if fmt is not None and tournament.format != fmt:
        league_name = "BP league" if fmt == DebateFormat.BP else "Schools League"
        raise LeagueInvalid(f"{tournament.name} is a {tournament.format.value} tournament, not one for the {league_name}")
    taken = session.exec(
        select(LeagueTournament).where(LeagueTournament.tournament_id == tournament_id)
    ).first()
    if taken is not None and taken.id != own_id:
        raise LeagueConflict(f"{tournament.name} is already in the league ({taken.season})")
    return tournament


def create_league_tournament(session: Session, body: LeagueTournamentCreate) -> LeagueTournament:
    _check_institutions(session, body.host_ids)
    data = body.model_dump(exclude={"host_ids"})
    if body.tournament_id is not None:
        tournament = _linked_tournament(session, body.tournament_id, None, body.format)
        data["format"] = tournament.format
        data["name"] = data["name"] or tournament.name
        data["date"] = data["date"] or tournament.date
        data["season"] = data["season"] or season_of_tournament(tournament)
    data["format"] = data["format"] or TWO_TEAM
    if not data["name"]:
        raise LeagueInvalid("A tournament that isn't imported needs a name")
    if data["season"] is None:
        raise LeagueInvalid("Give the season: the tournament has no date or year in its name")
    lt = LeagueTournament(**data)
    session.add(lt)
    session.flush()
    _set_hosts(session, lt, body.host_ids)
    session.commit()
    session.refresh(lt)
    return lt


def update_league_tournament(
    session: Session, lt: LeagueTournament, body: LeagueTournamentUpdate
) -> LeagueTournament:
    data = body.model_dump(exclude_unset=True, exclude={"host_ids"})
    if body.host_ids is not None:
        _check_institutions(session, body.host_ids)
    for key in ("season", "name"):
        if key in data and data[key] is None:
            raise LeagueInvalid(f"{key} can't be empty")
    if data.get("tournament_id") is not None:
        _linked_tournament(session, data["tournament_id"], lt.id, lt.format)
    for key, value in data.items():
        setattr(lt, key, value)
    session.add(lt)
    if body.host_ids is not None:
        _set_hosts(session, lt, body.host_ids)
    session.commit()
    session.refresh(lt)
    return lt


def delete_league_tournament(session: Session, lt: LeagueTournament) -> None:
    """Hosts and results go with it; adjustments stay, moved to the "Other" column."""
    for model in (LeagueHost, LeagueResult):
        for row in session.exec(select(model).where(model.league_tournament_id == lt.id)).all():
            session.delete(row)
    for adj in session.exec(
        select(LeagueAdjustment).where(LeagueAdjustment.league_tournament_id == lt.id)
    ).all():
        adj.league_tournament_id = None
        session.add(adj)
    session.delete(lt)
    session.commit()


def set_results(session: Session, lt: LeagueTournament, rows: list[LeagueResultIn]) -> None:
    """Replace the tournament's manual results with `rows`, in one commit."""
    _check_institutions(session, [r.institution_id for r in rows])
    for row in session.exec(select(LeagueResult).where(LeagueResult.league_tournament_id == lt.id)).all():
        session.delete(row)
    session.flush()
    for row in rows:
        session.add(LeagueResult(league_tournament_id=lt.id, **row.model_dump()))
    session.commit()
