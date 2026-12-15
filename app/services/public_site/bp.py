"""The public site's British Parliamentary pages: a tournament, a debate, and a debater's,
judge's and school's BP record.

They mirror the two-team pages and follow the same rules, with a BP result in place of a win:

- A prelim result is a **rank** (1st-4th) worth 3/2/1/0 team **points**; teams stand on total
  points, then total speaker score (Tabbycat's BP order), ranked like the two-team standings.
- An elimination result is only whether a team **advanced**: no rank, points or speeches.
- A speech's score is the mean over the counted (non-discarded) ballots, and a debater who
  spoke twice in one debate (an iron) counts once, at the higher score, as in two-team.
- The speaker tab counts prelim speeches only, with the two-team minimum: half the prelims.
- How far a team went follows the two-team brackets: by the number of debates in the round
  (1 is the final, 2 semis, 3-4 quarters, 5-8 octos). The final's advancing team is champion
  and the other three are finalists. Only the open break is imported, so there's one bracket.

Every figure here is BP only; the two-team pages never read the BP tables.
"""

import math
from collections import defaultdict
from dataclasses import dataclass, field

from sqlmodel import Session, SQLModel, col, func, select

from app.models import (
    BPBallot,
    BPDebate,
    BPDebateJudge,
    BPDebateTeam,
    BPSide,
    BPSpeakerScore,
    DebateFormat,
    Institution,
    Judge,
    Motion,
    Round,
    Team,
    TeamMember,
    Tournament,
)
from app.services.league import DebaterLeagueEntry, DebaterLeagueSeason, debater_league
from app.services.public_site import cache
from app.services.public_site.brackets import _finish
from app.services.public_site.loaders import (
    debater_refs,
    institution_ref,
    institution_refs,
    judge_refs,
    tournament_ref,
)
from app.services.public_site.schemas import (
    InstitutionRef,
    MotionExcerpt,
    PersonRef,
    RoundRef,
    TeamRef,
    TournamentRef,
    WinLoss,
    win_loss,
)
from app.services.stats import core

SIDES = list(BPSide)
FINISH_ORDER = ["champion", "finalist", "semi", "quarter", "octo", "broke"]


# --- Shared shapes ----------------------------------------------------------------------------


class Placings(SQLModel):
    """How many times a team (or a debater's team) came 1st, 2nd, 3rd and 4th."""

    first: int = 0
    second: int = 0
    third: int = 0
    fourth: int = 0

    def add(self, rank: int | None) -> None:
        if rank in (1, 2, 3, 4):
            name = ("first", "second", "third", "fourth")[rank - 1]
            setattr(self, name, getattr(self, name) + 1)

    @property
    def debates(self) -> int:
        return self.first + self.second + self.third + self.fourth


class SideCell(SQLModel):
    """One bench (OG / OO / CG / CO): ranked debates with their points and placings, elims
    with how often it advanced, and the mean team total of the speeches given from it."""

    side: BPSide
    debates: int = 0
    points: int = 0
    average_points: float | None = None
    placings: Placings = Placings()
    elims: int = 0
    advanced: int = 0
    average_speaks: float | None = None


class TeamResult(SQLModel):
    side: BPSide
    team: TeamRef
    rank: int | None
    points: int | None
    advanced: bool | None


class BPDebateRow(SQLModel):
    """One BP debate in a list: the four teams in bench order with their results."""

    id: int
    tournament: TournamentRef
    round: RoundRef
    room: str | None
    teams: list[TeamResult]
    motion: str | None = None
    chair: PersonRef | None = None


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _round_ref(r: Round) -> RoundRef:
    return RoundRef(id=r.id, seq=r.seq, name=r.name, abbr=r.abbr, is_elimination=r.isElimination)


def _depth(debates: int) -> int:
    """1 debate is the final (0), 2 semis (1), 3-4 quarters (2), 5-8 octos (3)..."""
    depth, capacity = 0, 1
    while capacity < debates:
        capacity *= 2
        depth += 1
    return depth


def _better(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if FINISH_ORDER.index(a) <= FINISH_ORDER.index(b) else b


def _side_cells(rows: list[tuple[BPSide, int | None, int | None, bool | None, bool, float | None]]) -> list[SideCell]:
    """rows: (side, rank, points, advanced, is_elimination, team total speaks)."""
    cells = {side: SideCell(side=side, placings=Placings()) for side in SIDES}
    totals: dict[BPSide, list[float]] = defaultdict(list)
    for side, rank, points, advanced, is_elim, total in rows:
        cell = cells[side]
        if is_elim:
            if advanced is not None:
                cell.elims += 1
                cell.advanced += int(advanced)
            continue
        if rank is not None:
            cell.debates += 1
            cell.points += points or 0
            cell.placings.add(rank)
        if total is not None:
            totals[side].append(total)
    for side, cell in cells.items():
        cell.average_points = _round(cell.points / cell.debates) if cell.debates else None
        cell.average_speaks = _round(_mean(totals[side]))
    return list(cells.values())


@dataclass
class _Speeches:
    """Counted speeches of some debates, averaged over the panel's counted ballots."""

    # (debate_id, side, position, debater_id) -> mean score
    by_slot: dict[tuple[int, BPSide, int, int], float] = field(default_factory=dict)
    # (debate_id, side, position, debater_id) -> [(judge_id, score, discarded)]
    by_judge: dict[tuple[int, BPSide, int, int], list[tuple[int, float, bool]]] = field(default_factory=dict)

    def debater_score(self) -> dict[tuple[int, int], float]:
        """(debate_id, debater_id) -> the debater's score in that debate (iron: the higher)."""
        out: dict[tuple[int, int], float] = {}
        for (debate_id, _side, _position, debater_id), score in self.by_slot.items():
            key = (debate_id, debater_id)
            out[key] = max(out.get(key, score), score)
        return out

    def team_totals(self) -> dict[tuple[int, BPSide], float]:
        out: dict[tuple[int, BPSide], float] = defaultdict(float)
        for (debate_id, side, _position, _debater), score in self.by_slot.items():
            out[(debate_id, side)] += score
        return dict(out)


def _speeches(session: Session, debate_ids: list[int], *, with_discarded: bool = False) -> _Speeches:
    result = _Speeches()
    if not debate_ids:
        return result
    statement = (
        select(BPSpeakerScore, BPBallot.bp_debate_id, BPBallot.judge_id, BPBallot.discarded)
        .join(BPBallot, BPSpeakerScore.bp_ballot_id == BPBallot.id)
        .where(col(BPBallot.bp_debate_id).in_(debate_ids))
    )
    if not with_discarded:
        statement = statement.where(BPBallot.discarded == False)  # noqa: E712
    counted: dict[tuple[int, BPSide, int, int], list[float]] = defaultdict(list)
    for score, debate_id, judge_id, discarded in session.exec(statement).all():
        key = (debate_id, score.side, int(score.position), score.debater_id)
        result.by_judge.setdefault(key, []).append((judge_id, score.final_score, discarded))
        if not discarded:
            counted[key].append(score.final_score)
    result.by_slot = {key: sum(values) / len(values) for key, values in counted.items()}
    return result


# --- Tournament -------------------------------------------------------------------------------


class BPStandingRow(SQLModel):
    rank: int
    team: TeamRef
    speakers: list[PersonRef]
    points: int
    placings: Placings
    total_speaks: float
    average_speaks: float
    elim: WinLoss  # elimination rounds: advanced / went out
    finish: str | None


class BPSpeakerRow(SQLModel):
    rank: int | None  # None: below the minimum number of speeches
    debater: PersonRef
    team: TeamRef | None
    institution: InstitutionRef | None
    average: float
    stdev: float
    speeches: int


class BPRoundOut(SQLModel):
    round: RoundRef
    motion: str | None
    info_slide: str | None
    debates: int
    sides: list[SideCell]


class BPJudgeRow(SQLModel):
    judge: PersonRef
    institution: InstitutionRef | None
    debates: int
    chaired: int
    highest_round: RoundRef | None


class BPTournamentSummary(SQLModel):
    institutions: int
    teams: int
    debaters: int
    judges: int
    rounds: int
    prelim_rounds: int
    elim_rounds: int
    debates: int
    mean_speaker_score: float | None
    sides: list[SideCell]  # every round: prelim points and elim advances by bench


class PublicBPTournament(SQLModel):
    tournament: TournamentRef
    summary: BPTournamentSummary
    champion: TeamRef | None
    finalists: list[TeamRef]  # the grand final's other teams
    standings: list[BPStandingRow]
    speakers: list[BPSpeakerRow]
    minimum_speeches: int
    rounds: list[BPRoundOut]
    judges: list[BPJudgeRow]
    debates: list[BPDebateRow]


def bp_tournament(session: Session, tournament_id: int) -> PublicBPTournament | None:
    """The page, or None when there's no such BP tournament. Cached like the two-team
    snapshot; the people and school pages read their per-tournament figures from it."""
    return cache.persisted(session, ("bp_tournament", tournament_id), lambda: _build_tournament(session, tournament_id))


def _build_tournament(session: Session, tournament_id: int) -> PublicBPTournament | None:
    tournament = session.get(Tournament, tournament_id)
    if tournament is None or tournament.format != DebateFormat.BP:
        return None

    rounds = session.exec(select(Round).where(Round.tournament_id == tournament_id).order_by(Round.seq)).all()
    round_by_id = {r.id: r for r in rounds}
    motions = {
        m.round_id: m
        for m in session.exec(select(Motion).where(col(Motion.round_id).in_(list(round_by_id) or [-1]))).all()
    }
    teams = session.exec(select(Team).where(Team.tournament_id == tournament_id)).all()
    schools = institution_refs(session, (t.institution_id for t in teams))
    team_refs = {t.id: TeamRef(id=t.id, name=t.name, institution=schools.get(t.institution_id)) for t in teams}
    members: dict[int, list[int]] = defaultdict(list)
    team_of: dict[int, int] = {}
    for team_id, debater_id in session.exec(
        select(TeamMember.team_id, TeamMember.debater_id)
        .where(col(TeamMember.team_id).in_(list(team_refs) or [-1]))
        .order_by(TeamMember.id)
    ).all():
        members[team_id].append(debater_id)
        team_of.setdefault(debater_id, team_id)

    debates = session.exec(
        select(BPDebate).where(col(BPDebate.round_id).in_(list(round_by_id) or [-1])).order_by(BPDebate.id)
    ).all()
    debate_ids = [d.id for d in debates]
    results = session.exec(select(BPDebateTeam).where(col(BPDebateTeam.bp_debate_id).in_(debate_ids or [-1]))).all()
    panels = session.exec(select(BPDebateJudge).where(col(BPDebateJudge.bp_debate_id).in_(debate_ids or [-1]))).all()
    speeches = _speeches(session, debate_ids)

    people = debater_refs(session, [d for ds in members.values() for d in ds] + [k[3] for k in speeches.by_slot])
    judge_rows = session.exec(
        select(Judge.id, Judge.institution_id).where(col(Judge.id).in_({p.judge_id for p in panels} or {-1}))
    ).all()
    judges = judge_refs(session, (jid for jid, _ in judge_rows))
    judge_schools = institution_refs(session, (iid for _, iid in judge_rows))

    debate_round = {d.id: round_by_id[d.round_id] for d in debates}
    prelim_debates = {d.id for d in debates if not debate_round[d.id].isElimination}
    team_totals = speeches.team_totals()

    # Standings: prelim points, placings and speaks; elim advances.
    points: dict[int, int] = defaultdict(int)
    placings: dict[int, Placings] = defaultdict(Placings)
    elim: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for r in results:
        if r.bp_debate_id in prelim_debates:
            points[r.team_id] += r.points or 0
            placings[r.team_id].add(r.rank)
        elif r.advanced is not None:
            elim[r.team_id][0 if r.advanced else 1] += 1
    team_speaks: dict[int, list[float]] = defaultdict(list)
    debater_scores = speeches.debater_score()
    prelim_scores: dict[int, list[float]] = defaultdict(list)
    for (debate_id, debater_id), score in debater_scores.items():
        if debate_id in prelim_debates:
            prelim_scores[debater_id].append(score)
    team_on = {(r.bp_debate_id, r.side): r.team_id for r in results}
    for (debate_id, side, _position, _debater_id), score in speeches.by_slot.items():
        team_id = team_on.get((debate_id, side))
        if debate_id in prelim_debates and team_id is not None:
            team_speaks[team_id].append(score)

    finishes, champion, finalists = _finishes(rounds, debates, results)
    rank_keys = {t.id: (float(points[t.id]), sum(team_speaks[t.id])) for t in teams}
    ranks = core.competition_ranks_by(rank_keys)
    standings = sorted(
        (
            BPStandingRow(
                rank=ranks[t.id],
                team=team_refs[t.id],
                speakers=[people[d] for d in members[t.id] if d in people],
                points=points[t.id],
                placings=placings[t.id],
                total_speaks=round(sum(team_speaks[t.id]), 2),
                average_speaks=round(_mean(team_speaks[t.id]) or 0.0, 2),
                elim=win_loss(*elim[t.id]) if t.id in elim else WinLoss(),
                finish=finishes.get(t.id),
            )
            for t in teams
        ),
        key=lambda row: (row.rank, row.team.name),
    )

    # Speaker tab: prelim speeches, the two-team minimum.
    prelim_rounds = [r for r in rounds if not r.isElimination]
    minimum = math.ceil(len(prelim_rounds) / 2) if prelim_rounds else 0
    qualifying = {d: _mean(v) for d, v in prelim_scores.items() if len(v) >= minimum}
    tab_ranks = core.competition_ranks(qualifying)
    speakers = []
    for debater_id, values in prelim_scores.items():
        average, stdev = core.mean_and_stdev(values)
        team = team_refs.get(team_of.get(debater_id))
        speakers.append(
            BPSpeakerRow(
                rank=tab_ranks.get(debater_id),
                debater=people[debater_id],
                team=team,
                institution=team.institution if team else None,
                average=round(average, 2),
                stdev=round(stdev, 2),
                speeches=len(values),
            )
        )
    speakers.sort(key=lambda s: (s.rank is None, s.rank or 0, -s.average, s.debater.name))

    # Rounds and the whole tournament, by bench.
    side_rows: dict[int, list] = defaultdict(list)
    for r in results:
        round_ = debate_round[r.bp_debate_id]
        side_rows[round_.id].append(
            (r.side, r.rank, r.points, r.advanced, round_.isElimination, team_totals.get((r.bp_debate_id, r.side)))
        )
    debates_per_round: dict[int, int] = defaultdict(int)
    for d in debates:
        debates_per_round[d.round_id] += 1
    round_out = [
        BPRoundOut(
            round=_round_ref(r),
            motion=motions[r.id].text if r.id in motions else None,
            info_slide=motions[r.id].info_slide if r.id in motions else None,
            debates=debates_per_round[r.id],
            sides=_side_cells(side_rows[r.id]),
        )
        for r in rounds
    ]

    # Judges.
    judged: dict[int, dict] = defaultdict(lambda: {"debates": 0, "chaired": 0, "highest": None})
    for p in panels:
        entry = judged[p.judge_id]
        entry["debates"] += 1
        entry["chaired"] += int(p.is_chair)
        round_ = debate_round[p.bp_debate_id]
        if entry["highest"] is None or round_.seq > entry["highest"].seq:
            entry["highest"] = round_
    judge_school = dict(judge_rows)
    judge_out = sorted(
        (
            BPJudgeRow(
                judge=judges[jid],
                institution=judge_schools.get(judge_school.get(jid)),
                debates=entry["debates"],
                chaired=entry["chaired"],
                highest_round=_round_ref(entry["highest"]) if entry["highest"] else None,
            )
            for jid, entry in judged.items()
            if jid in judges
        ),
        key=lambda row: (-(row.highest_round.seq if row.highest_round else 0), -row.chaired, row.judge.name),
    )

    chairs = {p.bp_debate_id: judges.get(p.judge_id) for p in panels if p.is_chair}
    results_by_debate: dict[int, list[BPDebateTeam]] = defaultdict(list)
    for r in results:
        results_by_debate[r.bp_debate_id].append(r)
    t_ref = tournament_ref(tournament)
    debate_rows = [
        BPDebateRow(
            id=d.id,
            tournament=t_ref,
            round=_round_ref(debate_round[d.id]),
            room=d.room,
            teams=_team_results(results_by_debate[d.id], team_refs),
            motion=motions[d.round_id].text if d.round_id in motions else None,
            chair=chairs.get(d.id),
        )
        for d in debates
    ]

    return PublicBPTournament(
        tournament=t_ref,
        summary=BPTournamentSummary(
            institutions=len({t.institution_id for t in teams if t.institution_id is not None}),
            teams=len(teams),
            debaters=len({d for ds in members.values() for d in ds}),
            judges=len(judged),
            rounds=len(rounds),
            prelim_rounds=len(prelim_rounds),
            elim_rounds=len(rounds) - len(prelim_rounds),
            debates=len(debates),
            mean_speaker_score=_round(_mean([s for values in prelim_scores.values() for s in values])),
            sides=_side_cells([row for rows in side_rows.values() for row in rows]),
        ),
        champion=team_refs.get(champion) if champion else None,
        finalists=[team_refs[t] for t in finalists if t in team_refs],
        standings=standings,
        speakers=speakers,
        minimum_speeches=minimum,
        rounds=round_out,
        judges=judge_out,
        debates=debate_rows,
    )


def _team_results(rows: list[BPDebateTeam], team_refs: dict[int, TeamRef]) -> list[TeamResult]:
    order = {side: i for i, side in enumerate(SIDES)}
    return [
        TeamResult(side=r.side, team=team_refs[r.team_id], rank=r.rank, points=r.points, advanced=r.advanced)
        for r in sorted(rows, key=lambda r: order[r.side])
        if r.team_id in team_refs
    ]


@dataclass
class BPBracket:
    """How far each team went in a BP tournament's elims, as rounds from the final (0: the
    final, 1: semis, ...; `depths` past octos keep counting, unlike the finish labels)."""

    depths: dict[int, int] = field(default_factory=dict)
    champion: int | None = None
    finalists: list[int] = field(default_factory=list)  # the final's other teams
    has_elims: bool = False


def bp_bracket(elim_rounds: list[list[list[tuple[int, bool | None]]]]) -> BPBracket:
    """Pure: `elim_rounds` in order, each a list of debates, each a list of (team_id, advanced).

    A round's depth is set by its debate count (1 is the final, 2 semis, 3-4 quarters...), and a
    team went out at the last round it appears in. With no final decided yet, the last round's
    advancing teams went one stage further."""
    rounds = [r for r in elim_rounds if r]
    bracket = BPBracket(has_elims=bool(rounds))
    if not rounds:
        return bracket
    last_index = len(rounds) - 1
    last_depth = _depth(len(rounds[-1]))
    for index, round_ in enumerate(rounds):
        for debate in round_:
            for team_id, _advanced in debate:
                bracket.depths[team_id] = last_depth + (last_index - index)
    last_rows = [row for debate in rounds[-1] for row in debate]
    if last_depth == 0:
        winners = [team_id for team_id, advanced in last_rows if advanced]
        if len(winners) == 1:
            bracket.champion = winners[0]
        bracket.finalists = [team_id for team_id, _ in last_rows if team_id != bracket.champion]
        return bracket
    for team_id, advanced in last_rows:
        if advanced:
            bracket.depths[team_id] = last_depth - 1
    return bracket


def _elim_rounds(
    rounds: list[Round], debates: list[BPDebate], results: list[BPDebateTeam]
) -> list[list[list[tuple[int, bool | None]]]]:
    debates_by_round: dict[int, list[int]] = defaultdict(list)
    for d in debates:
        debates_by_round[d.round_id].append(d.id)
    teams_by_debate: dict[int, list[tuple[int, bool | None]]] = defaultdict(list)
    for r in results:
        teams_by_debate[r.bp_debate_id].append((r.team_id, r.advanced))
    return [
        [teams_by_debate[debate_id] for debate_id in debates_by_round[r.id]]
        for r in sorted(rounds, key=lambda r: r.seq)
        if r.isElimination
    ]


def _finishes(
    rounds: list[Round], debates: list[BPDebate], results: list[BPDebateTeam]
) -> tuple[dict[int, str], int | None, list[int]]:
    """How far each team went (as the public finish label), the champion and the finalists."""
    bracket = bp_bracket(_elim_rounds(rounds, debates, results))
    finishes = {team_id: _finish(depth) for team_id, depth in bracket.depths.items()}
    if bracket.champion is not None:
        finishes[bracket.champion] = "champion"
    return finishes, bracket.champion, bracket.finalists


def bp_brackets(session: Session, tournament_ids: list[int]) -> dict[int, BPBracket]:
    """`bp_bracket` for several tournaments in two queries (the league's computed results)."""
    if not tournament_ids:
        return {}
    rows = session.exec(
        select(Round, BPDebate)
        .join(BPDebate, col(BPDebate.round_id) == col(Round.id))
        .where(col(Round.tournament_id).in_(tournament_ids), Round.isElimination == True)  # noqa: E712
        .order_by(Round.seq, BPDebate.id)
    ).all()
    results = session.exec(
        select(BPDebateTeam).where(col(BPDebateTeam.bp_debate_id).in_([d.id for _, d in rows] or [-1]))
    ).all()
    rounds_by_t: dict[int, dict[int, Round]] = defaultdict(dict)
    debates_by_t: dict[int, list[BPDebate]] = defaultdict(list)
    tournament_of_debate = {}
    for round_, debate in rows:
        rounds_by_t[round_.tournament_id][round_.id] = round_
        debates_by_t[round_.tournament_id].append(debate)
        tournament_of_debate[debate.id] = round_.tournament_id
    results_by_t: dict[int, list[BPDebateTeam]] = defaultdict(list)
    for r in results:
        results_by_t[tournament_of_debate[r.bp_debate_id]].append(r)
    return {
        tid: bp_bracket(_elim_rounds(list(rounds_by_t[tid].values()), debates_by_t[tid], results_by_t[tid]))
        for tid in tournament_ids
    }


# --- Tournament list --------------------------------------------------------------------------


class BPTournamentListRow(SQLModel):
    tournament: TournamentRef
    teams: int
    debates: int
    champion: TeamRef | None


class BPTournamentList(SQLModel):
    total: int
    items: list[BPTournamentListRow]


def list_bp_tournaments(session: Session) -> BPTournamentList:
    """Every BP tournament, newest first, in a fixed number of queries."""
    tournaments = session.exec(
        select(Tournament)
        .where(Tournament.format == DebateFormat.BP)
        .order_by(col(Tournament.date).desc().nulls_last(), col(Tournament.id).desc())
    ).all()
    ids = [t.id for t in tournaments] or [-1]
    team_counts = dict(
        session.exec(
            select(Team.tournament_id, func.count(Team.id)).where(col(Team.tournament_id).in_(ids)).group_by(Team.tournament_id)
        ).all()
    )
    debates: dict[int, int] = defaultdict(int)
    last_elim: dict[int, tuple[int, list[int]]] = {}  # tournament -> (seq, its debate ids)
    for tid, seq, is_elim, debate_id in session.exec(
        select(Round.tournament_id, Round.seq, Round.isElimination, BPDebate.id)
        .join(BPDebate, col(BPDebate.round_id) == col(Round.id))
        .where(col(Round.tournament_id).in_(ids))
    ).all():
        debates[tid] += 1
        if is_elim:
            seq_now, ids_now = last_elim.get(tid, (-1, []))
            if seq > seq_now:
                last_elim[tid] = (seq, [debate_id])
            elif seq == seq_now:
                ids_now.append(debate_id)
    finals = {tid: ids_[0] for tid, (_, ids_) in last_elim.items() if len(ids_) == 1}
    advanced: dict[int, list[int]] = defaultdict(list)
    for debate_id, team_id in session.exec(
        select(BPDebateTeam.bp_debate_id, BPDebateTeam.team_id).where(
            col(BPDebateTeam.bp_debate_id).in_(list(finals.values()) or [-1]), BPDebateTeam.advanced == True  # noqa: E712
        )
    ).all():
        advanced[debate_id].append(team_id)
    champions = {tid: advanced[d][0] for tid, d in finals.items() if len(advanced[d]) == 1}
    teams = session.exec(select(Team).where(col(Team.id).in_(list(champions.values()) or [-1]))).all()
    schools = institution_refs(session, (t.institution_id for t in teams))
    champion_refs = {t.id: TeamRef(id=t.id, name=t.name, institution=schools.get(t.institution_id)) for t in teams}
    items = [
        BPTournamentListRow(
            tournament=tournament_ref(t),
            teams=team_counts.get(t.id, 0),
            debates=debates.get(t.id, 0),
            champion=champion_refs.get(champions.get(t.id)),
        )
        for t in tournaments
    ]
    return BPTournamentList(total=len(items), items=items)


# --- Debate -----------------------------------------------------------------------------------


class BPJudgeScore(SQLModel):
    judge_id: int
    score: float
    discarded: bool


class BPSpeakerSheet(SQLModel):
    side: BPSide
    position: int  # 1 or 2: first or second speaker of the bench
    debater: PersonRef
    average: float | None  # over counted ballots
    by_judge: list[BPJudgeScore]


class BPPanelMember(SQLModel):
    judge: PersonRef
    is_chair: bool
    is_trainee: bool
    submitted: bool
    discarded: bool


class BPDebateTeamOut(TeamResult):
    total: float | None  # the bench's two speeches, each averaged over the counted ballots


class PublicBPDebate(SQLModel):
    id: int
    tournament: TournamentRef
    round: RoundRef
    motion: MotionExcerpt | None
    room: str | None
    teams: list[BPDebateTeamOut]  # in bench order: OG, OO, CG, CO
    panel: list[BPPanelMember]
    speakers: list[BPSpeakerSheet]


def build_bp_debate(session: Session, debate: BPDebate) -> PublicBPDebate:
    round_ = session.get(Round, debate.round_id)
    tournament = session.get(Tournament, round_.tournament_id)
    motion = session.exec(select(Motion).where(Motion.round_id == round_.id)).first()
    results = session.exec(select(BPDebateTeam).where(BPDebateTeam.bp_debate_id == debate.id)).all()
    teams = session.exec(select(Team).where(col(Team.id).in_([r.team_id for r in results] or [-1]))).all()
    schools = institution_refs(session, (t.institution_id for t in teams))
    team_refs = {t.id: TeamRef(id=t.id, name=t.name, institution=schools.get(t.institution_id)) for t in teams}
    panel = session.exec(select(BPDebateJudge).where(BPDebateJudge.bp_debate_id == debate.id)).all()
    ballots = session.exec(select(BPBallot).where(BPBallot.bp_debate_id == debate.id)).all()
    speeches = _speeches(session, [debate.id], with_discarded=True)
    people = debater_refs(session, (k[3] for k in speeches.by_judge))
    judges = judge_refs(session, [p.judge_id for p in panel] + [b.judge_id for b in ballots])

    totals = speeches.team_totals()
    ballot_by_judge = {b.judge_id: b for b in ballots}
    order = {side: i for i, side in enumerate(SIDES)}
    sheets = sorted(
        (
            BPSpeakerSheet(
                side=side,
                position=position,
                debater=people[debater_id],
                average=_round(speeches.by_slot.get((debate_id, side, position, debater_id))),
                by_judge=[BPJudgeScore(judge_id=j, score=s, discarded=d) for j, s, d in marks],
            )
            for (debate_id, side, position, debater_id), marks in speeches.by_judge.items()
            if debater_id in people
        ),
        key=lambda s: (order[s.side], s.position),
    )
    return PublicBPDebate(
        id=debate.id,
        tournament=tournament_ref(tournament),
        round=_round_ref(round_),
        motion=MotionExcerpt(text=motion.text, info_slide=motion.info_slide) if motion else None,
        room=debate.room,
        teams=[
            BPDebateTeamOut(**result.model_dump(), total=_round(totals.get((debate.id, result.side))))
            for result in _team_results(list(results), team_refs)
        ],
        panel=sorted(
            (
                BPPanelMember(
                    judge=judges[p.judge_id],
                    is_chair=p.is_chair,
                    is_trainee=p.is_trainee,
                    submitted=p.judge_id in ballot_by_judge,
                    discarded=ballot_by_judge[p.judge_id].discarded if p.judge_id in ballot_by_judge else False,
                )
                for p in panel
                if p.judge_id in judges
            ),
            key=lambda m: (not m.is_chair, m.is_trainee, m.judge.name),
        ),
        speakers=sheets,
    )


# --- Debater ----------------------------------------------------------------------------------


class BPDebaterSummary(SQLModel):
    tournaments: int
    debates: int  # prelims and elims they spoke in
    speeches: int  # prelim speeches, as on the tab
    average: float | None
    stdev: float | None
    points: int  # their team's prelim points in the debates they spoke in
    points_per_debate: float | None
    placings: Placings
    elim: WinLoss  # elimination rounds: advanced / went out
    sides: list[SideCell]


class BPDebaterTournamentRow(SQLModel):
    tournament: TournamentRef
    team: TeamRef | None
    partners: list[PersonRef]
    average: float | None
    speeches: int
    rank: int | None
    ranked_speakers: int
    team_rank: int | None
    teams: int
    points: int | None
    placings: Placings | None
    finish: str | None


class BPPositionCell(SQLModel):
    side: BPSide
    position: int  # 1 or 2
    average: float | None
    count: int


class BPSpeechRow(SQLModel):
    debate_id: int
    tournament: TournamentRef
    round: RoundRef
    side: BPSide
    position: int
    score: float
    team: TeamRef
    rank: int | None  # the team's rank in that debate
    points: int | None
    advanced: bool | None
    motion: str | None


class BPPartnerRow(SQLModel):
    debater: PersonRef
    tournaments: int


class PublicBPDebater(SQLModel):
    debater: PersonRef
    institution: InstitutionRef | None  # their latest BP team's school
    summary: BPDebaterSummary
    tournaments: list[BPDebaterTournamentRow]  # newest first
    positions: list[BPPositionCell]
    speeches: list[BPSpeechRow]  # newest first
    partners: list[BPPartnerRow]
    league: list[DebaterLeagueEntry] = []  # BP league points their teams won, newest season first
    league_seasons: list[DebaterLeagueSeason] = []  # their share of each school's season total


def bp_team_ids_of_debater(session: Session, debater_id: int) -> list[int]:
    return list(
        session.exec(
            select(TeamMember.team_id)
            .join(Team, col(Team.id) == col(TeamMember.team_id))
            .join(Tournament, col(Tournament.id) == col(Team.tournament_id))
            .where(TeamMember.debater_id == debater_id, Tournament.format == DebateFormat.BP)
        ).all()
    )


def build_bp_debater(session: Session, debater_id: int, team_ids: list[int]) -> PublicBPDebater:
    teams = session.exec(select(Team).where(col(Team.id).in_(team_ids or [-1]))).all()
    pages = {t.tournament_id: bp_tournament(session, t.tournament_id) for t in teams}
    pages = {tid: page for tid, page in pages.items() if page is not None}
    team_by_tournament = {t.tournament_id: t for t in teams}

    # Every debate their teams were in, with the rounds; their own speeches in them.
    results = session.exec(
        select(BPDebateTeam, BPDebate, Round)
        .join(BPDebate, col(BPDebate.id) == col(BPDebateTeam.bp_debate_id))
        .join(Round, col(Round.id) == col(BPDebate.round_id))
        .where(col(BPDebateTeam.team_id).in_(team_ids or [-1]))
    ).all()
    debate_ids = [d.id for _, d, _ in results]
    speeches = _speeches(session, debate_ids)
    spoken = {k[0] for k in speeches.by_slot}
    mine = {k: v for k, v in speeches.by_slot.items() if k[3] == debater_id}
    # Like two-team participation: a debate counts if they spoke in it, or nobody's speech was
    # recorded (an elim) and they were on the team.
    debated = [(r, d, rnd) for r, d, rnd in results if d.id not in spoken or any(k[0] == d.id for k in mine)]
    team_totals = speeches.team_totals()
    my_scores = {debate_id: score for (debate_id, did), score in speeches.debater_score().items() if did == debater_id}

    placings, elim, points, prelim_debates = Placings(), [0, 0], 0, 0
    side_rows = []
    for r, d, rnd in debated:
        if rnd.isElimination:
            if r.advanced is not None:
                elim[0 if r.advanced else 1] += 1
        elif r.rank is not None:
            placings.add(r.rank)
            points += r.points or 0
            prelim_debates += 1
        side_rows.append((r.side, r.rank, r.points, r.advanced, rnd.isElimination, team_totals.get((d.id, r.side))))
    prelim_values = [score for (r, d, rnd) in debated if not rnd.isElimination for score in [my_scores.get(d.id)] if score is not None]
    average, stdev = core.mean_and_stdev(prelim_values)

    team_refs: dict[int, TeamRef] = {}
    for page in pages.values():
        for row in page.standings:
            team_refs[row.team.id] = row.team
    motions = {
        m.round_id: m.text
        for m in session.exec(select(Motion).where(col(Motion.round_id).in_({rnd.id for _, _, rnd in results} or {-1}))).all()
    }
    result_by_debate = {d.id: r for r, d, _ in results}
    round_by_debate = {d.id: rnd for _, d, rnd in results}
    tournament_of_debate = {d.id: rnd.tournament_id for _, d, rnd in results}
    speech_rows = []
    position_scores: dict[tuple[BPSide, int], list[float]] = defaultdict(list)
    for (debate_id, side, position, _did), score in mine.items():
        result = result_by_debate[debate_id]
        rnd = round_by_debate[debate_id]
        page = pages.get(rnd.tournament_id)
        if page is None or result.team_id not in team_refs:
            continue
        if not rnd.isElimination:
            position_scores[(side, position)].append(score)
        speech_rows.append(
            BPSpeechRow(
                debate_id=debate_id,
                tournament=page.tournament,
                round=_round_ref(rnd),
                side=side,
                position=position,
                score=round(score, 2),
                team=team_refs[result.team_id],
                rank=result.rank,
                points=result.points,
                advanced=result.advanced,
                motion=motions.get(rnd.id),
            )
        )

    def tournament_order(page: PublicBPTournament) -> tuple:
        return (page.tournament.date is not None, page.tournament.date, page.tournament.id)

    speech_rows.sort(key=lambda s: (tournament_order(pages[tournament_of_debate[s.debate_id]]), s.round.seq), reverse=True)

    rows = []
    partner_count: dict[int, int] = defaultdict(int)
    partner_ref: dict[int, PersonRef] = {}
    for tid, page in sorted(pages.items(), key=lambda kv: tournament_order(kv[1]), reverse=True):
        team = team_by_tournament[tid]
        standing = next((s for s in page.standings if s.team.id == team.id), None)
        speaker = next((s for s in page.speakers if s.debater.id == debater_id), None)
        partners = [p for p in (standing.speakers if standing else []) if p.id != debater_id]
        for p in partners:
            partner_count[p.id] += 1
            partner_ref[p.id] = p
        rows.append(
            BPDebaterTournamentRow(
                tournament=page.tournament,
                team=standing.team if standing else None,
                partners=partners,
                average=speaker.average if speaker else None,
                speeches=speaker.speeches if speaker else 0,
                rank=speaker.rank if speaker else None,
                ranked_speakers=sum(1 for s in page.speakers if s.rank is not None),
                team_rank=standing.rank if standing else None,
                teams=page.summary.teams,
                points=standing.points if standing else None,
                placings=standing.placings if standing else None,
                finish=standing.finish if standing else None,
            )
        )

    league_share = debater_league(session, set(team_ids), DebateFormat.BP)
    people = debater_refs(session, [debater_id])
    latest = rows[0].team if rows else None
    return PublicBPDebater(
        debater=people[debater_id],
        institution=latest.institution if latest else None,
        summary=BPDebaterSummary(
            tournaments=len(pages),
            debates=len(debated),
            speeches=len(prelim_values),
            average=_round(average),
            stdev=_round(stdev),
            points=points,
            points_per_debate=_round(points / prelim_debates) if prelim_debates else None,
            placings=placings,
            elim=win_loss(*elim) if any(elim) else WinLoss(),
            sides=_side_cells(side_rows),
        ),
        tournaments=rows,
        positions=[
            BPPositionCell(
                side=side,
                position=position,
                average=_round(_mean(position_scores[(side, position)])),
                count=len(position_scores[(side, position)]),
            )
            for side in SIDES
            for position in (1, 2)
        ],
        speeches=speech_rows,
        partners=sorted(
            (BPPartnerRow(debater=partner_ref[pid], tournaments=n) for pid, n in partner_count.items()),
            key=lambda p: (-p.tournaments, p.debater.name),
        ),
        league=league_share.entries,
        league_seasons=league_share.seasons,
    )


# --- Judge ------------------------------------------------------------------------------------


class BPJudgeSummary(SQLModel):
    tournaments: int
    debates: int
    chaired: int
    panellist: int
    trainee: int
    ballots_cast: int
    average: float | None  # mean speaker score on their counted ballots


class BPJudgeTournamentRow(SQLModel):
    tournament: TournamentRef
    debates: int
    chaired: int
    ballots: int
    average: float | None
    highest_round: RoundRef | None


class BPJudgedDebate(SQLModel):
    debate: BPDebateRow
    is_chair: bool
    is_trainee: bool


class PublicBPJudge(SQLModel):
    judge: PersonRef
    institution: InstitutionRef | None
    summary: BPJudgeSummary
    tournaments: list[BPJudgeTournamentRow]  # newest first
    debates: list[BPJudgedDebate]  # newest first


def bp_judge_has_history(session: Session, judge_id: int) -> bool:
    return (
        session.exec(select(BPDebateJudge.id).where(BPDebateJudge.judge_id == judge_id).limit(1)).first() is not None
        or session.exec(select(BPBallot.id).where(BPBallot.judge_id == judge_id).limit(1)).first() is not None
    )


def build_bp_judge(session: Session, judge: Judge) -> PublicBPJudge:
    panels = session.exec(
        select(BPDebateJudge, BPDebate, Round)
        .join(BPDebate, col(BPDebate.id) == col(BPDebateJudge.bp_debate_id))
        .join(Round, col(Round.id) == col(BPDebate.round_id))
        .where(BPDebateJudge.judge_id == judge.id)
    ).all()
    ballots = session.exec(
        select(BPBallot, Round.tournament_id)
        .join(BPDebate, col(BPDebate.id) == col(BPBallot.bp_debate_id))
        .join(Round, col(Round.id) == col(BPDebate.round_id))
        .where(BPBallot.judge_id == judge.id)
    ).all()
    counted_ids = [b.id for b, _ in ballots if not b.discarded]
    given: dict[int, list[float]] = defaultdict(list)  # tournament -> scores they gave
    tournament_of_ballot = {b.id: tid for b, tid in ballots}
    for ballot_id, score in session.exec(
        select(BPSpeakerScore.bp_ballot_id, BPSpeakerScore.final_score).where(
            col(BPSpeakerScore.bp_ballot_id).in_(counted_ids or [-1])
        )
    ).all():
        given[tournament_of_ballot[ballot_id]].append(score)

    tournament_ids = {rnd.tournament_id for _, _, rnd in panels} | {tid for _, tid in ballots}
    pages = {tid: bp_tournament(session, tid) for tid in tournament_ids}
    pages = {tid: page for tid, page in pages.items() if page is not None}
    rows_by_debate = {row.id: row for page in pages.values() for row in page.debates}

    per: dict[int, dict] = defaultdict(lambda: {"debates": 0, "chaired": 0, "highest": None})
    judged = []
    for p, d, rnd in panels:
        entry = per[rnd.tournament_id]
        entry["debates"] += 1
        entry["chaired"] += int(p.is_chair)
        if entry["highest"] is None or rnd.seq > entry["highest"].seq:
            entry["highest"] = rnd
        if d.id in rows_by_debate:
            judged.append(BPJudgedDebate(debate=rows_by_debate[d.id], is_chair=p.is_chair, is_trainee=p.is_trainee))
    ballots_per: dict[int, int] = defaultdict(int)
    for _, tid in ballots:
        ballots_per[tid] += 1

    def order(page: PublicBPTournament) -> tuple:
        return (page.tournament.date is not None, page.tournament.date, page.tournament.id)

    judged.sort(key=lambda j: (order(pages[j.debate.tournament.id]), j.debate.round.seq, j.debate.id), reverse=True)
    all_given = [s for scores in given.values() for s in scores]
    institution = session.get(Institution, judge.institution_id) if judge.institution_id else None
    return PublicBPJudge(
        judge=judge_refs(session, [judge.id])[judge.id],
        institution=institution_ref(institution) if institution else None,
        summary=BPJudgeSummary(
            tournaments=len(pages),
            debates=len(panels),
            chaired=sum(1 for p, _, _ in panels if p.is_chair),
            panellist=sum(1 for p, _, _ in panels if not p.is_chair and not p.is_trainee),
            trainee=sum(1 for p, _, _ in panels if p.is_trainee),
            ballots_cast=len(ballots),
            average=_round(_mean(all_given)),
        ),
        tournaments=[
            BPJudgeTournamentRow(
                tournament=page.tournament,
                debates=per[tid]["debates"],
                chaired=per[tid]["chaired"],
                ballots=ballots_per[tid],
                average=_round(_mean(given[tid])),
                highest_round=_round_ref(per[tid]["highest"]) if per[tid]["highest"] else None,
            )
            for tid, page in sorted(pages.items(), key=lambda kv: order(kv[1]), reverse=True)
        ],
        debates=judged,
    )


# --- School -----------------------------------------------------------------------------------


class BPInstitutionSummary(SQLModel):
    tournaments: int
    teams: int
    debaters: int
    judges: int
    points: int
    points_per_debate: float | None
    placings: Placings
    mean_speaks: float | None  # mean team average speaks
    breaks: int  # teams that reached the elimination rounds
    finals: int
    titles: int


class BPInstitutionTeamRow(SQLModel):
    tournament: TournamentRef
    team: TeamRef
    speakers: list[PersonRef]
    rank: int | None
    teams: int
    points: int
    placings: Placings
    finish: str | None


class BPRosterRow(SQLModel):
    debater: PersonRef
    tournaments: int
    speeches: int
    average: float | None


class BPInstitutionJudgeRow(SQLModel):
    judge: PersonRef
    debates: int
    tournaments: int


class PublicBPInstitution(SQLModel):
    institution: InstitutionRef
    summary: BPInstitutionSummary
    teams: list[BPInstitutionTeamRow]  # newest first
    roster: list[BPRosterRow]
    judges: list[BPInstitutionJudgeRow]


def bp_team_ids_of_institution(session: Session, institution_id: int) -> list[int]:
    return list(
        session.exec(
            select(Team.id)
            .join(Tournament, col(Tournament.id) == col(Team.tournament_id))
            .where(Team.institution_id == institution_id, Tournament.format == DebateFormat.BP)
        ).all()
    )


def build_bp_institution(session: Session, institution: Institution, team_ids: list[int]) -> PublicBPInstitution:
    teams = session.exec(select(Team).where(col(Team.id).in_(team_ids or [-1]))).all()
    pages = {tid: bp_tournament(session, tid) for tid in {t.tournament_id for t in teams}}
    pages = {tid: page for tid, page in pages.items() if page is not None}

    def order(page: PublicBPTournament) -> tuple:
        return (page.tournament.date is not None, page.tournament.date, page.tournament.id)

    rows = []
    placings, points, debates, speaks = Placings(), 0, 0, []
    breaks = finals = titles = 0
    roster: dict[int, dict] = {}
    for tid, page in sorted(pages.items(), key=lambda kv: order(kv[1]), reverse=True):
        speaker_by_id = {s.debater.id: s for s in page.speakers}
        for standing in page.standings:
            if standing.team.id not in team_ids:
                continue
            rows.append(
                BPInstitutionTeamRow(
                    tournament=page.tournament,
                    team=standing.team,
                    speakers=standing.speakers,
                    rank=standing.rank,
                    teams=page.summary.teams,
                    points=standing.points,
                    placings=standing.placings,
                    finish=standing.finish,
                )
            )
            for name in ("first", "second", "third", "fourth"):
                setattr(placings, name, getattr(placings, name) + getattr(standing.placings, name))
            points += standing.points
            debates += standing.placings.debates
            if standing.placings.debates:
                speaks.append(standing.average_speaks)
            breaks += int(standing.finish is not None)
            finals += int(standing.finish in ("champion", "finalist"))
            titles += int(standing.finish == "champion")
            for person in standing.speakers:
                entry = roster.setdefault(person.id, {"ref": person, "tournaments": set(), "scores": []})
                entry["tournaments"].add(tid)
                speaker = speaker_by_id.get(person.id)
                if speaker:
                    entry["scores"].extend([speaker.average] * speaker.speeches)

    judge_rows = session.exec(
        select(BPDebateJudge.judge_id, BPDebateJudge.bp_debate_id, Round.tournament_id)
        .join(BPDebate, col(BPDebate.id) == col(BPDebateJudge.bp_debate_id))
        .join(Round, col(Round.id) == col(BPDebate.round_id))
        .join(Judge, col(Judge.id) == col(BPDebateJudge.judge_id))
        .where(Judge.institution_id == institution.id)
    ).all()
    judged: dict[int, dict] = defaultdict(lambda: {"debates": set(), "tournaments": set()})
    for judge_id, debate_id, tid in judge_rows:
        judged[judge_id]["debates"].add(debate_id)
        judged[judge_id]["tournaments"].add(tid)
    judges = judge_refs(session, judged)
    return PublicBPInstitution(
        institution=institution_ref(institution),
        summary=BPInstitutionSummary(
            tournaments=len(pages),
            teams=len(rows),
            debaters=len(roster),
            judges=len(judged),
            points=points,
            points_per_debate=_round(points / debates) if debates else None,
            placings=placings,
            mean_speaks=_round(_mean(speaks)),
            breaks=breaks,
            finals=finals,
            titles=titles,
        ),
        teams=rows,
        roster=sorted(
            (
                BPRosterRow(
                    debater=entry["ref"],
                    tournaments=len(entry["tournaments"]),
                    speeches=len(entry["scores"]),
                    average=_round(_mean(entry["scores"])),
                )
                for entry in roster.values()
            ),
            key=lambda r: (-r.speeches, r.debater.name),
        ),
        judges=sorted(
            (
                BPInstitutionJudgeRow(judge=judges[jid], debates=len(e["debates"]), tournaments=len(e["tournaments"]))
                for jid, e in judged.items()
                if jid in judges
            ),
            key=lambda r: (-r.debates, r.judge.name),
        ),
    )
