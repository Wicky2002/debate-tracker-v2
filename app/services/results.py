"""Results data: the winner rule, score-sheet validation and the "needs attention" flags.

Everything here works from the stored rows, not from an import report, so a debate stays
flagged until its data is fixed, however it gets fixed.
"""

from collections import defaultdict
from datetime import date
from typing import Literal

from sqlalchemy import case, func
from sqlmodel import Session, SQLModel, col, select

from app.models import (
    Ballot,
    BPBallot,
    BPDebate,
    BPDebateJudge,
    BPSpeakerScore,
    Debate,
    DebateJudge,
    DebaterProfile,
    JudgeProfile,
    Round,
    Side,
    SpeakerPosition,
    SpeakerScore,
    SpeakerScoreCreate,
    Team,
    TeamMember,
    Tournament,
)
from app.models.motion import Motion

Flag = Literal["no_winner", "no_panel", "no_ballots", "split_tie", "scores_missing"]
FLAGS: tuple[Flag, ...] = ("no_winner", "no_panel", "no_ballots", "split_tie", "scores_missing")

# A full sheet has positions 1-3 for both sides; a counted prelim ballot with fewer substantive
# rows than this is "missing scores". Elim ballots only need the winner and a forfeit has no
# speeches, so neither is flagged.
SUBSTANTIVE_ROWS = 6


class ResultsInvalid(Exception):
    pass


class ResultsConflict(Exception):
    pass


# --- Winner ---


def recompute_debate_winner(session: Session, debate: Debate, *, keep_manual: bool = True) -> None:
    """The winner is the majority of counted (non-discarded) ballots. A tie (a 1-1 split on a
    two-judge panel) goes to the chair's counted ballot; a tie with no such ballot, or no
    counted ballot, clears it. A debate with no ballots at all keeps a winner set by hand
    (`keep_manual`); pass False when the last ballot was just deleted, since the winner
    came from it."""
    ballots = session.exec(select(Ballot).where(Ballot.debate_id == debate.id)).all()
    if not ballots and keep_manual:
        return
    counted = [b for b in ballots if not b.discarded]
    prop_votes = sum(1 for b in counted if b.winner == Side.PROP)
    opp_votes = sum(1 for b in counted if b.winner == Side.OPP)
    winner = Side.PROP if prop_votes > opp_votes else Side.OPP if opp_votes > prop_votes else None
    if winner is None and counted:
        chair_id = session.exec(
            select(DebateJudge.judge_id).where(
                DebateJudge.debate_id == debate.id, col(DebateJudge.is_chair).is_(True)
            )
        ).first()
        winner = next((b.winner for b in counted if b.judge_id == chair_id), None)
    if debate.winner != winner:
        debate.winner = winner
        session.add(debate)


def counted_ballot_count(session: Session, debate_id: int) -> int:
    return session.exec(
        select(func.count())
        .select_from(Ballot)
        .where(Ballot.debate_id == debate_id, col(Ballot.discarded).is_(False))
    ).one()


# --- Score sheets ---


def validate_sheet(session: Session, debate: Debate, scores: list[SpeakerScoreCreate]) -> None:
    """A sheet may be partial (0-8 rows). Each (side, position) at most once, and every
    debater on the team of the side they speak for. The same debater may hold two of
    positions 1-3 (an iron speech)."""
    if len(scores) > 8:
        raise ResultsInvalid("A score sheet has at most 8 rows (positions 1-4 for both sides)")
    seen: set[tuple[Side, SpeakerPosition]] = set()
    for score in scores:
        key = (score.side, score.position)
        if key in seen:
            raise ResultsInvalid(
                f"Duplicate row for {score.side.value} position {score.position.value}"
            )
        seen.add(key)

    members: dict[Side, set[int]] = {Side.PROP: set(), Side.OPP: set()}
    side_by_team = {debate.prop_team_id: Side.PROP, debate.opp_team_id: Side.OPP}
    for team_id, debater_id in session.exec(
        select(TeamMember.team_id, TeamMember.debater_id).where(
            col(TeamMember.team_id).in_(list(side_by_team))
        )
    ).all():
        members[side_by_team[team_id]].add(debater_id)
    for score in scores:
        if score.debater_id not in members[score.side]:
            raise ResultsInvalid(
                f"Debater {score.debater_id} is not a member of the {score.side.value} team"
            )


def set_ballot_scores(
    session: Session, ballot: Ballot, debate: Debate, scores: list[SpeakerScoreCreate]
) -> None:
    """Replace a ballot's rows with `scores` (flushed, not committed)."""
    validate_sheet(session, debate, scores)
    for existing in list(ballot.scores):
        session.delete(existing)
    session.flush()
    session.add_all(
        SpeakerScore.model_validate(score, update={"ballot_id": ballot.id}) for score in scores
    )
    session.flush()
    session.refresh(ballot)


def upsert_ballot(
    session: Session,
    debate: Debate,
    judge_id: int,
    *,
    winner: Side,
    discarded: bool,
    forfeit: bool,
    scores: list[SpeakerScoreCreate],
) -> Ballot:
    """Create or replace one judge's ballot in a single transaction (committed by the caller)."""
    on_panel = session.exec(
        select(DebateJudge).where(
            DebateJudge.debate_id == debate.id, DebateJudge.judge_id == judge_id
        )
    ).first()
    if on_panel is None:
        raise ResultsInvalid(f"Judge {judge_id} is not on the panel for debate {debate.id}")
    validate_sheet(session, debate, scores)

    ballot = session.exec(
        select(Ballot).where(Ballot.debate_id == debate.id, Ballot.judge_id == judge_id)
    ).first()
    if ballot is None:
        ballot = Ballot(debate_id=debate.id, judge_id=judge_id, winner=winner)
    ballot.winner = winner
    ballot.discarded = discarded
    ballot.forfeit = forfeit
    session.add(ballot)
    session.flush()
    set_ballot_scores(session, ballot, debate, scores)
    recompute_debate_winner(session, debate)
    return ballot


# --- Attention flags ---


class _Facts(SQLModel):
    debate_id: int
    round_id: int
    tournament_id: int
    flags: list[Flag]
    panel: int
    ballots: int
    counted: int


def _in_scope(statement, debate_id_column, tournament_id: int | None):
    if tournament_id is None:
        return statement
    return statement.where(
        debate_id_column.in_(
            select(Debate.id).join(Round, col(Round.id) == col(Debate.round_id)).where(
                Round.tournament_id == tournament_id
            )
        )
    )


def debate_facts(session: Session, tournament_id: int | None = None) -> dict[int, _Facts]:
    """Flags and counts for every debate (of one tournament, or all), in a fixed number of
    grouped queries. Keyed by debate id."""
    debates = session.exec(
        _in_scope(
            select(Debate.id, Debate.round_id, Round.tournament_id, Debate.winner).join(
                Round, col(Round.id) == col(Debate.round_id)
            ),
            col(Debate.id),
            tournament_id,
        )
    ).all()

    panel = dict(
        session.exec(
            _in_scope(
                select(DebateJudge.debate_id, func.count()).group_by(DebateJudge.debate_id),
                col(DebateJudge.debate_id),
                tournament_id,
            )
        ).all()
    )

    counted_flag = case((col(Ballot.discarded).is_(False), 1), else_=0)
    ballot_rows = session.exec(
        _in_scope(
            select(
                Ballot.debate_id,
                func.count(),
                func.sum(counted_flag),
                func.sum(case((col(Ballot.winner) == Side.PROP, counted_flag), else_=0)),
                func.sum(case((col(Ballot.winner) == Side.OPP, counted_flag), else_=0)),
            ).group_by(Ballot.debate_id),
            col(Ballot.debate_id),
            tournament_id,
        )
    ).all()
    ballots = {row[0]: row[1:] for row in ballot_rows}

    # Counted prelim ballots (not forfeits) with too few substantive rows, per debate.
    short = defaultdict(int)
    for debate_id, rows in session.exec(
        _in_scope(
            select(Ballot.debate_id, func.count(col(SpeakerScore.id)))
            .select_from(Ballot)
            .join(Debate, col(Debate.id) == col(Ballot.debate_id))
            .join(Round, col(Round.id) == col(Debate.round_id))
            .join(
                SpeakerScore,
                (col(SpeakerScore.ballot_id) == col(Ballot.id))
                & (col(SpeakerScore.position) != SpeakerPosition.REPLY),
                isouter=True,
            )
            .where(
                col(Ballot.discarded).is_(False),
                col(Ballot.forfeit).is_(False),
                col(Round.isElimination).is_(False),
            )
            .group_by(Ballot.id, Ballot.debate_id),
            col(Ballot.debate_id),
            tournament_id,
        )
    ).all():
        if rows < SUBSTANTIVE_ROWS:
            short[debate_id] += 1

    facts: dict[int, _Facts] = {}
    for debate_id, round_id, tid, winner in debates:
        total, counted, prop_votes, opp_votes = ballots.get(debate_id, (0, 0, 0, 0))
        counted, prop_votes, opp_votes = counted or 0, prop_votes or 0, opp_votes or 0
        flags: list[Flag] = []
        if winner is None:
            flags.append("no_winner")
        if not panel.get(debate_id):
            flags.append("no_panel")
        if not counted:
            flags.append("no_ballots")
        if counted and prop_votes == opp_votes and winner is None:
            flags.append("split_tie")  # a tie the chair's ballot didn't break
        if short.get(debate_id):
            flags.append("scores_missing")
        facts[debate_id] = _Facts(
            debate_id=debate_id,
            round_id=round_id,
            tournament_id=tid,
            flags=flags,
            panel=panel.get(debate_id, 0),
            ballots=total,
            counted=counted,
        )
    return facts


def _count_flags(rows) -> dict[str, int]:
    counts = dict.fromkeys(FLAGS, 0)
    for row in rows:
        for flag in row.flags:
            counts[flag] += 1
    return counts


class OverviewTeam(SQLModel):
    id: int
    name: str


class DebateOverview(SQLModel):
    id: int
    room: str | None
    prop: OverviewTeam
    opp: OverviewTeam
    winner: Side | None
    panel_size: int
    ballots: int
    counted_ballots: int
    flags: list[Flag]


class RoundOverview(SQLModel):
    id: int
    seq: int
    name: str | None
    abbr: str | None
    isElimination: bool
    completed: bool
    motion: str | None
    debates: list[DebateOverview]


class TournamentDebatesOverview(SQLModel):
    tournament_id: int
    debates: int
    flagged: int
    counts: dict[str, int]
    rounds: list[RoundOverview]


def tournament_debates(session: Session, tournament: Tournament) -> TournamentDebatesOverview:
    facts = debate_facts(session, tournament.id)
    teams = {
        t.id: OverviewTeam(id=t.id, name=t.name)
        for t in session.exec(select(Team).where(Team.tournament_id == tournament.id)).all()
    }
    rounds = session.exec(
        select(Round, Motion.text)
        .join(Motion, col(Motion.round_id) == col(Round.id), isouter=True)
        .where(Round.tournament_id == tournament.id)
        .order_by(col(Round.seq))
    ).all()
    debates_by_round: dict[int, list[DebateOverview]] = defaultdict(list)
    for debate in session.exec(
        select(Debate)
        .join(Round, col(Round.id) == col(Debate.round_id))
        .where(Round.tournament_id == tournament.id)
        .order_by(col(Debate.id))
    ).all():
        fact = facts[debate.id]
        debates_by_round[debate.round_id].append(
            DebateOverview(
                id=debate.id,
                room=debate.room,
                prop=teams[debate.prop_team_id],
                opp=teams[debate.opp_team_id],
                winner=debate.winner,
                panel_size=fact.panel,
                ballots=fact.ballots,
                counted_ballots=fact.counted,
                flags=fact.flags,
            )
        )
    return TournamentDebatesOverview(
        tournament_id=tournament.id,
        debates=len(facts),
        flagged=sum(1 for f in facts.values() if f.flags),
        counts=_count_flags(facts.values()),
        rounds=[
            RoundOverview(
                id=round_.id,
                seq=round_.seq,
                name=round_.name,
                abbr=round_.abbr,
                isElimination=round_.isElimination,
                completed=round_.completed,
                motion=motion,
                debates=debates_by_round.get(round_.id, []),
            )
            for round_, motion in rounds
        ],
    )


class AttentionTournament(SQLModel):
    id: int
    name: str
    date: date | None


class AttentionRow(SQLModel):
    tournament: AttentionTournament
    debates: int
    flagged: int
    counts: dict[str, int]


def attention(session: Session) -> list[AttentionRow]:
    """Every tournament with at least one flagged debate, newest first."""
    by_tournament: dict[int, list[_Facts]] = defaultdict(list)
    for fact in debate_facts(session).values():
        by_tournament[fact.tournament_id].append(fact)
    flagged_ids = [tid for tid, rows in by_tournament.items() if any(r.flags for r in rows)]
    if not flagged_ids:
        return []
    tournaments = session.exec(
        select(Tournament).where(col(Tournament.id).in_(flagged_ids))
    ).all()
    tournaments.sort(key=lambda t: (t.date is not None, t.date or date.min, t.id), reverse=True)
    return [
        AttentionRow(
            tournament=AttentionTournament(id=t.id, name=t.name, date=t.date),
            debates=len(by_tournament[t.id]),
            flagged=sum(1 for r in by_tournament[t.id] if r.flags),
            counts=_count_flags(by_tournament[t.id]),
        )
        for t in tournaments
    ]


# --- Tournament delete ---


class DeleteInfo(SQLModel):
    teams: int
    rounds: int
    debates: int
    ballots: int
    speaker_scores: int


def delete_info(session: Session, tournament: Tournament) -> DeleteInfo:
    tid = tournament.id
    debate_ids = select(Debate.id).join(Round, col(Round.id) == col(Debate.round_id)).where(
        Round.tournament_id == tid
    )
    ballot_ids = select(Ballot.id).where(col(Ballot.debate_id).in_(debate_ids))
    bp_debate_ids = select(BPDebate.id).join(Round, col(Round.id) == col(BPDebate.round_id)).where(
        Round.tournament_id == tid
    )
    bp_ballot_ids = select(BPBallot.id).where(col(BPBallot.bp_debate_id).in_(bp_debate_ids))

    def count(statement) -> int:
        return session.exec(statement).one()

    # A tournament has one format, so one of each pair is always 0.
    return DeleteInfo(
        teams=count(select(func.count()).select_from(Team).where(Team.tournament_id == tid)),
        rounds=count(select(func.count()).select_from(Round).where(Round.tournament_id == tid)),
        debates=count(
            select(func.count()).select_from(Debate).where(col(Debate.id).in_(debate_ids))
        )
        + count(select(func.count()).select_from(BPDebate).where(col(BPDebate.id).in_(bp_debate_ids))),
        ballots=count(
            select(func.count()).select_from(Ballot).where(col(Ballot.id).in_(ballot_ids))
        )
        + count(select(func.count()).select_from(BPBallot).where(col(BPBallot.id).in_(bp_ballot_ids))),
        speaker_scores=count(
            select(func.count())
            .select_from(SpeakerScore)
            .where(col(SpeakerScore.ballot_id).in_(ballot_ids))
        )
        + count(
            select(func.count())
            .select_from(BPSpeakerScore)
            .where(col(BPSpeakerScore.bp_ballot_id).in_(bp_ballot_ids))
        ),
    )


def delete_tournament(session: Session, tournament: Tournament) -> None:
    """Delete a tournament and its rounds, teams, debates and ballots, then the stats
    profiles of anyone left with no history (profiles otherwise just go stale)."""
    tid = tournament.id
    debater_ids = set(
        session.exec(
            select(TeamMember.debater_id)
            .join(Team, col(Team.id) == col(TeamMember.team_id))
            .where(Team.tournament_id == tid)
        ).all()
    )
    debate_ids = select(Debate.id).join(Round, col(Round.id) == col(Debate.round_id)).where(
        Round.tournament_id == tid
    )
    judge_ids = set(
        session.exec(
            select(DebateJudge.judge_id).where(col(DebateJudge.debate_id).in_(debate_ids))
        ).all()
    ) | set(
        session.exec(select(Ballot.judge_id).where(col(Ballot.debate_id).in_(debate_ids))).all()
    )
    bp_debate_ids = select(BPDebate.id).join(Round, col(Round.id) == col(BPDebate.round_id)).where(
        Round.tournament_id == tid
    )
    judge_ids |= set(
        session.exec(select(BPDebateJudge.judge_id).where(col(BPDebateJudge.bp_debate_id).in_(bp_debate_ids))).all()
    ) | set(session.exec(select(BPBallot.judge_id).where(col(BPBallot.bp_debate_id).in_(bp_debate_ids))).all())
    session.delete(tournament)
    session.flush()

    if debater_ids:
        with_history = set(
            session.exec(
                select(TeamMember.debater_id).where(col(TeamMember.debater_id).in_(debater_ids))
            ).all()
        ) | set(
            session.exec(
                select(SpeakerScore.debater_id).where(
                    col(SpeakerScore.debater_id).in_(debater_ids)
                )
            ).all()
        ) | set(
            session.exec(select(BPSpeakerScore.debater_id).where(col(BPSpeakerScore.debater_id).in_(debater_ids))).all()
        )
        for profile in session.exec(
            select(DebaterProfile).where(
                col(DebaterProfile.debater_id).in_(debater_ids - with_history)
            )
        ).all():
            session.delete(profile)
    if judge_ids:
        with_history = set(
            session.exec(
                select(DebateJudge.judge_id).where(col(DebateJudge.judge_id).in_(judge_ids))
            ).all()
        ) | set(
            session.exec(select(Ballot.judge_id).where(col(Ballot.judge_id).in_(judge_ids))).all()
        ) | set(
            session.exec(select(BPDebateJudge.judge_id).where(col(BPDebateJudge.judge_id).in_(judge_ids))).all()
        ) | set(session.exec(select(BPBallot.judge_id).where(col(BPBallot.judge_id).in_(judge_ids))).all())
        for profile in session.exec(
            select(JudgeProfile).where(col(JudgeProfile.judge_id).in_(judge_ids - with_history))
        ).all():
            session.delete(profile)


# --- Ballot editor sheet ---


class SheetPerson(SQLModel):
    id: int
    name: str


class SheetPanelist(SQLModel):
    judge_id: int
    name: str
    is_chair: bool
    is_trainee: bool


class SheetTeam(SQLModel):
    id: int
    name: str
    members: list[SheetPerson]


class SheetScore(SQLModel):
    side: Side
    position: SpeakerPosition
    debater_id: int
    content: float | None
    style: float | None
    strategy: float | None
    final_score: float


class SheetBallot(SQLModel):
    id: int
    judge_id: int
    winner: Side
    discarded: bool
    forfeit: bool
    scores: list[SheetScore]


class SheetRound(SQLModel):
    id: int
    seq: int
    name: str | None
    isElimination: bool


class SheetTournament(SQLModel):
    id: int
    name: str


class DebateSheet(SQLModel):
    id: int
    room: str | None
    winner: Side | None
    flags: list[Flag]
    round: SheetRound
    tournament: SheetTournament
    prop: SheetTeam
    opp: SheetTeam
    panel: list[SheetPanelist]
    ballots: list[SheetBallot]
    other_judges: list[SheetPerson]


def _name(person) -> str:
    return person.full_name or " ".join(
        part for part in (person.first_name, person.last_name) if part
    ) or f"#{person.id}"


def debate_sheet(session: Session, debate: Debate) -> DebateSheet:
    from app.models import Debater, Judge

    round_ = session.get(Round, debate.round_id)
    tournament = session.get(Tournament, round_.tournament_id)

    def team(team_id: int) -> SheetTeam:
        t = session.get(Team, team_id)
        members = session.exec(
            select(Debater)
            .join(TeamMember, col(TeamMember.debater_id) == col(Debater.id))
            .where(TeamMember.team_id == team_id)
            .order_by(col(Debater.id))
        ).all()
        return SheetTeam(
            id=t.id, name=t.name, members=[SheetPerson(id=d.id, name=_name(d)) for d in members]
        )

    panel = session.exec(
        select(DebateJudge, Judge)
        .join(Judge, col(Judge.id) == col(DebateJudge.judge_id))
        .where(DebateJudge.debate_id == debate.id)
        .order_by(col(DebateJudge.id))
    ).all()
    panel_ids = {link.judge_id for link, _ in panel}

    ballots = session.exec(
        select(Ballot).where(Ballot.debate_id == debate.id).order_by(col(Ballot.id))
    ).all()
    scores_by_ballot: dict[int, list[SpeakerScore]] = defaultdict(list)
    if ballots:
        for score in session.exec(
            select(SpeakerScore)
            .where(col(SpeakerScore.ballot_id).in_([b.id for b in ballots]))
            .order_by(col(SpeakerScore.side), col(SpeakerScore.position))
        ).all():
            scores_by_ballot[score.ballot_id].append(score)

    tournament_judges = session.exec(
        select(Judge)
        .where(
            col(Judge.id).in_(
                select(DebateJudge.judge_id)
                .join(Debate, col(Debate.id) == col(DebateJudge.debate_id))
                .join(Round, col(Round.id) == col(Debate.round_id))
                .where(Round.tournament_id == tournament.id)
            )
        )
        .order_by(col(Judge.id))
    ).all()

    fact = debate_facts(session, tournament.id)[debate.id]
    return DebateSheet(
        id=debate.id,
        room=debate.room,
        winner=debate.winner,
        flags=fact.flags,
        round=SheetRound(
            id=round_.id, seq=round_.seq, name=round_.name, isElimination=round_.isElimination
        ),
        tournament=SheetTournament(id=tournament.id, name=tournament.name),
        prop=team(debate.prop_team_id),
        opp=team(debate.opp_team_id),
        panel=[
            SheetPanelist(
                judge_id=link.judge_id,
                name=_name(judge),
                is_chair=link.is_chair,
                is_trainee=link.is_trainee,
            )
            for link, judge in panel
        ],
        ballots=[
            SheetBallot(
                id=b.id,
                judge_id=b.judge_id,
                winner=b.winner,
                discarded=b.discarded,
                forfeit=b.forfeit,
                scores=[
                    SheetScore(
                        side=s.side,
                        position=s.position,
                        debater_id=s.debater_id,
                        content=s.content,
                        style=s.style,
                        strategy=s.strategy,
                        final_score=s.final_score,
                    )
                    for s in scores_by_ballot.get(b.id, [])
                ],
            )
            for b in ballots
        ],
        other_judges=[
            SheetPerson(id=j.id, name=_name(j)) for j in tournament_judges if j.id not in panel_ids
        ],
    )


# --- Teams tab ---


class TeamRow(SQLModel):
    id: int
    name: str
    institution_id: int | None
    institution_name: str | None
    members: list[SheetPerson]
    debates: int


def tournament_teams(session: Session, tournament: Tournament) -> list[TeamRow]:
    """Every team of a tournament with its school, members and debate count, in four queries."""
    from app.models import Debater, Institution

    teams = session.exec(
        select(Team, Institution.name)
        .join(Institution, col(Institution.id) == col(Team.institution_id), isouter=True)
        .where(Team.tournament_id == tournament.id)
        .order_by(col(Team.name))
    ).all()
    members: dict[int, list[SheetPerson]] = defaultdict(list)
    for team_id, debater in session.exec(
        select(TeamMember.team_id, Debater)
        .join(Debater, col(Debater.id) == col(TeamMember.debater_id))
        .join(Team, col(Team.id) == col(TeamMember.team_id))
        .where(Team.tournament_id == tournament.id)
        .order_by(col(TeamMember.id))
    ).all():
        members[team_id].append(SheetPerson(id=debater.id, name=_name(debater)))
    played: dict[int, int] = defaultdict(int)
    for debate in session.exec(
        select(Debate.prop_team_id, Debate.opp_team_id)
        .join(Round, col(Round.id) == col(Debate.round_id))
        .where(Round.tournament_id == tournament.id)
    ).all():
        for team_id in debate:
            played[team_id] += 1
    return [
        TeamRow(
            id=team.id,
            name=team.name,
            institution_id=team.institution_id,
            institution_name=institution,
            members=members.get(team.id, []),
            debates=played.get(team.id, 0),
        )
        for team, institution in teams
    ]
