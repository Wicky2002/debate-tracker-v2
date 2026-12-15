"""The circuit overview: one season (or every season) at a glance, for the public landing page.

Built from the cached per-tournament snapshots, so it agrees with the tournament pages: team
scores are prelim speaker points per prelim debate (replies left out, as in the standings),
speaker averages are the tab's prelim averages weighted by speeches.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from sqlmodel import Session, SQLModel, func, select

from app.models import Debate, DebateJudge, Round, Tournament
from app.services.formats import tournament_is
from app.services.public_site import cache
from app.services.public_site.loaders import institution_refs, team_refs
from app.services.public_site.schemas import InstitutionRef, PersonRef, TeamRef, TournamentRef
from app.services.public_site.snapshots import TournamentSnapshot, tournament_snapshot

ALL = "all"
# A season speaker ranking needs about one tournament's worth of prelims.
MIN_SEASON_SPEECHES = 5
TOP = 5
# A school ranking needs more than one good weekend.
MIN_SCHOOL_DEBATES = 20
MIN_SCHOOL_TOURNAMENTS = 2

_YEAR = re.compile(r"\b(20\d\d)\b")
# A trailing year on a short name: "Metho 2026", "Vijis '26", "ISDC 26".
_TRAILING_YEAR = re.compile(r"\s*(?:20\d\d|['’]\d\d|\d\d)\s*$")


class SeasonOption(SQLModel):
    season: str
    tournaments: int


class OverviewTotals(SQLModel):
    tournaments: int = 0
    debates: int = 0
    speeches: int = 0
    debaters: int = 0
    schools: int = 0
    judges: int = 0
    mean_speaker_score: float | None = None
    mean_team_score: float | None = None
    prop_wins: int = 0
    opp_wins: int = 0


class OverviewTournament(SQLModel):
    tournament: TournamentRef
    label: str
    teams: int
    debates: int
    speeches: int
    mean_speaker_score: float | None = None
    # Prelim speaker points per prelim debate, over every team / over the teams that broke.
    mean_team_score: float | None = None
    breaking_team_score: float | None = None
    # Fewest prelim wins among the teams in the main bracket.
    break_wins: int | None = None
    breaking_teams: int = 0
    champion: TeamRef | None = None


class OverviewSpeaker(SQLModel):
    debater: PersonRef
    institution: InstitutionRef | None = None
    average: float
    speeches: int
    delta: float | None = None


class OverviewSchool(SQLModel):
    institution: InstitutionRef
    mean_team_score: float
    debates: int
    win_rate: float | None = None  # percent, all stages
    tournaments: int
    titles: int


class PublicOverview(SQLModel):
    season: str
    seasons: list[SeasonOption]
    totals: OverviewTotals
    tournaments: list[OverviewTournament]  # oldest first; undated after dated
    top_speakers: list[OverviewSpeaker]
    top_schools: list[OverviewSchool]


def season_of(tournament: Tournament) -> str | None:
    if tournament.date is not None:
        return str(tournament.date.year)
    match = _YEAR.search(tournament.name or "") or _YEAR.search(tournament.abbr or "")
    return match.group(1) if match else None


def short_label(tournament: Tournament) -> str:
    label = _TRAILING_YEAR.sub("", tournament.abbr or "").strip()
    return label or tournament.name


@dataclass
class _School:
    speaks: float = 0.0
    debates: int = 0
    wins: int = 0
    losses: int = 0
    tournaments: set[int] = field(default_factory=set)
    titles: int = 0


def _mean(total: float, n: int) -> float | None:
    return round(total / n, 2) if n else None


def build_overview(session: Session, season: str | None) -> PublicOverview:
    tournaments = session.exec(select(Tournament).where(tournament_is())).all()
    by_season: dict[str, list[Tournament]] = defaultdict(list)
    for t in tournaments:
        s = season_of(t)
        if s is not None:
            by_season[s].append(t)
    seasons = [SeasonOption(season=s, tournaments=len(ts)) for s, ts in sorted(by_season.items(), reverse=True)]
    if len(seasons) > 1 or not seasons:
        seasons.append(SeasonOption(season=ALL, tournaments=len(tournaments)))

    resolved = season or (seasons[0].season if seasons else ALL)
    chosen = list(tournaments) if resolved == ALL else by_season.get(resolved, [])
    chosen.sort(key=lambda t: (t.date is None, t.date or 0, t.id))

    totals = OverviewTotals(tournaments=len(chosen))
    rows: list[OverviewTournament] = []
    speech_sum = 0.0
    team_speaks = 0.0
    team_debates = 0
    debaters: set[int] = set()
    schools_seen: set[int] = set()
    speakers: dict[int, list[float]] = defaultdict(lambda: [0.0, 0])  # [points, speeches]
    speaker_institution: dict[int, int | None] = {}
    schools: dict[int, _School] = defaultdict(_School)
    champions: dict[int, int | None] = {}
    names: dict[int, str] = {}

    for t in chosen:
        snap = tournament_snapshot(session, t.id)
        if snap is None:
            continue
        row = _tournament_row(snap, short_label(t))
        rows.append(row)
        totals.debates += row.debates
        names.update(snap.debater_names)
        for r in snap.rounds:
            totals.prop_wins += r.prop_wins
            totals.opp_wins += r.opp_wins
        primary = next((b for b in snap.brackets if b.primary), None)
        champions[t.id] = primary.champion_team_id if primary else None

        for entry in snap.tab:
            debaters.add(entry.debater_id)
            speech_sum += entry.average * entry.speeches
            acc = speakers[entry.debater_id]
            acc[0] += entry.average * entry.speeches
            acc[1] += entry.speeches
            team = snap.teams.get(entry.team_id) if entry.team_id else None
            # Chronological order, so the latest school wins.
            speaker_institution[entry.debater_id] = team.institution_id if team else None

        for standing in snap.standings:
            played = standing.prelim_wins + standing.prelim_losses
            team = snap.teams[standing.team_id]
            if played:
                team_speaks += standing.total_speaks
                team_debates += played
            if team.institution_id is None:
                continue
            schools_seen.add(team.institution_id)
            school = schools[team.institution_id]
            school.speaks += standing.total_speaks if played else 0
            school.debates += played
            school.wins += standing.prelim_wins + standing.elim_wins
            school.losses += standing.prelim_losses + standing.elim_losses
            school.tournaments.add(t.id)
            if primary and primary.champion_team_id == standing.team_id:
                school.titles += 1

    totals.speeches = sum(int(acc[1]) for acc in speakers.values())
    totals.debaters = len(debaters)
    totals.schools = len(schools_seen)
    totals.mean_speaker_score = _mean(speech_sum, totals.speeches)
    totals.mean_team_score = _mean(team_speaks, team_debates)
    totals.judges = _judge_count(session, [t.id for t in chosen])

    champion_refs = team_refs(session, champions.values())
    for row in rows:
        champion_id = champions.get(row.tournament.id)
        row.champion = champion_refs.get(champion_id) if champion_id else None

    ranked = sorted(
        ((d, acc[0] / acc[1], int(acc[1])) for d, acc in speakers.items() if acc[1] >= MIN_SEASON_SPEECHES),
        key=lambda x: -x[1],
    )[:TOP]
    top_school_ids = sorted(
        (
            i
            for i, s in schools.items()
            if s.debates >= MIN_SCHOOL_DEBATES and len(s.tournaments) >= MIN_SCHOOL_TOURNAMENTS
        ),
        key=lambda i: -(schools[i].speaks / schools[i].debates),
    )[:TOP]
    inst = institution_refs(
        session, [speaker_institution.get(d) for d, _, _ in ranked] + top_school_ids
    )
    mean = totals.mean_speaker_score
    top_speakers = [
        OverviewSpeaker(
            debater=PersonRef(id=d, name=names.get(d, "")),
            institution=inst.get(speaker_institution.get(d)),
            average=round(avg, 2),
            speeches=n,
            delta=round(avg - mean, 2) if mean is not None else None,
        )
        for d, avg, n in ranked
    ]
    top_schools = [
        OverviewSchool(
            institution=inst[i],
            mean_team_score=round(schools[i].speaks / schools[i].debates, 2),
            debates=schools[i].debates,
            win_rate=_mean(100 * schools[i].wins, schools[i].wins + schools[i].losses),
            tournaments=len(schools[i].tournaments),
            titles=schools[i].titles,
        )
        for i in top_school_ids
        if i in inst
    ]
    return PublicOverview(
        season=resolved,
        seasons=seasons,
        totals=totals,
        tournaments=rows,
        top_speakers=top_speakers,
        top_schools=top_schools,
    )


def _tournament_row(snap: TournamentSnapshot, label: str) -> OverviewTournament:
    speeches = sum(e.speeches for e in snap.tab)
    points = sum(e.average * e.speeches for e in snap.tab)
    primary = next((b for b in snap.brackets if b.primary), None)
    broke = primary.team_ids if primary else set()

    all_speaks = all_debates = broke_speaks = broke_debates = 0.0
    break_wins: int | None = None
    for s in snap.standings:
        played = s.prelim_wins + s.prelim_losses
        if not played:
            continue
        all_speaks += s.total_speaks
        all_debates += played
        if s.team_id in broke:
            broke_speaks += s.total_speaks
            broke_debates += played
            break_wins = s.prelim_wins if break_wins is None else min(break_wins, s.prelim_wins)

    return OverviewTournament(
        tournament=snap.tournament,
        label=label,
        teams=len(snap.teams),
        debates=sum(r.debates for r in snap.rounds),
        speeches=speeches,
        mean_speaker_score=_mean(points, speeches),
        mean_team_score=_mean(all_speaks, int(all_debates)),
        breaking_team_score=_mean(broke_speaks, int(broke_debates)),
        break_wins=break_wins,
        breaking_teams=len(broke),
    )


def _judge_count(session: Session, tournament_ids: list[int]) -> int:
    if not tournament_ids:
        return 0
    return session.exec(
        select(func.count(func.distinct(DebateJudge.judge_id)))
        .join(Debate, DebateJudge.debate_id == Debate.id)
        .join(Round, Debate.round_id == Round.id)
        .where(Round.tournament_id.in_(tournament_ids))
    ).one()


def overview(session: Session, season: str | None) -> PublicOverview:
    return cache.persisted(session, ("overview", season or ""), lambda: build_overview(session, season))
