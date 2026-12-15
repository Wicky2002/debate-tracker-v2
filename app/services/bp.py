"""British Parliamentary results: the one copy of the rules that turn BP ballots into a
debate's result (used by the importer, and by any BP ballot editor).

A BP debate has no winner. Prelim sheets rank the four teams 1-4, worth 3/2/1/0 team points.
Elimination sheets usually say only who went through (two of four teams in a quarter or semi,
one in a grand final), so a team gets `advanced` instead of a rank and no points are invented.
"""

from collections import defaultdict

from sqlmodel import Session, select

from app.models import BPBallot, BPBallotTeam, BPDebate, BPDebateJudge, BPDebateTeam, BPSide


def bp_points_for_rank(rank: int) -> int:
    """1st -> 3 points, 2nd -> 2, 3rd -> 1, 4th -> 0."""
    if rank not in (1, 2, 3, 4):
        raise ValueError(f"a BP rank is 1-4, got {rank}")
    return 4 - rank


def recompute_bp_result(session: Session, bp_debate: BPDebate) -> None:
    """Write the debate's result onto its `BPDebateTeam` rows from the counted (non-discarded)
    ballots, like `results.recompute_debate_winner` does for two-team debates.

    - **Ranked sheets** (prelims): one counted sheet is the result. Several (a voting panel)
      are combined by total rank, lowest first; a tie between teams goes to the order on the
      chair's sheet, and with no counted chair sheet the tied teams keep no rank.
    - **Advance-only sheets** (elims): a team advances on a majority of the sheets that mark
      it; a tie follows the chair's sheet, else it stays unknown.
    - No counted sheet clears the result.
    """
    debate_teams = session.exec(select(BPDebateTeam).where(BPDebateTeam.bp_debate_id == bp_debate.id)).all()
    for debate_team in debate_teams:
        debate_team.rank = None
        debate_team.points = None
        debate_team.advanced = None
        session.add(debate_team)

    ballots = session.exec(
        select(BPBallot).where(BPBallot.bp_debate_id == bp_debate.id, BPBallot.discarded == False)  # noqa: E712
    ).all()
    if not ballots:
        session.flush()
        return
    chair_ids = set(
        session.exec(
            select(BPDebateJudge.judge_id).where(
                BPDebateJudge.bp_debate_id == bp_debate.id, BPDebateJudge.is_chair == True  # noqa: E712
            )
        ).all()
    )
    chair_ballot_id = next((b.id for b in ballots if b.judge_id in chair_ids), None)
    rows = session.exec(
        select(BPBallotTeam).where(BPBallotTeam.bp_ballot_id.in_([b.id for b in ballots]))
    ).all()

    ranks_by_ballot: dict[int, dict[BPSide, int]] = defaultdict(dict)
    votes: dict[BPSide, list[bool]] = defaultdict(list)
    chair_votes: dict[BPSide, bool] = {}
    for row in rows:
        if row.rank is not None:
            ranks_by_ballot[row.bp_ballot_id][row.side] = row.rank
        elif row.advanced is not None:
            votes[row.side].append(row.advanced)
            if row.bp_ballot_id == chair_ballot_id:
                chair_votes[row.side] = row.advanced
    full = {ballot_id: ranks for ballot_id, ranks in ranks_by_ballot.items() if len(ranks) == 4}

    by_side = {team.side: team for team in debate_teams}
    if full:
        rank_by_side = _combined_ranks(full, full.get(chair_ballot_id))
        for side, rank in rank_by_side.items():
            team = by_side.get(side)
            if team is not None:
                team.rank = rank
                team.points = bp_points_for_rank(rank)
    else:
        for side, side_votes in votes.items():
            team = by_side.get(side)
            if team is None:
                continue
            yes = sum(side_votes)
            no = len(side_votes) - yes
            team.advanced = True if yes > no else False if no > yes else chair_votes.get(side)
    for team in debate_teams:
        session.add(team)
    session.flush()


def _combined_ranks(sheets: dict[int, dict[BPSide, int]], chair: dict[BPSide, int] | None) -> dict[BPSide, int]:
    if len(sheets) == 1:
        return dict(next(iter(sheets.values())))
    totals: dict[BPSide, int] = defaultdict(int)
    for ranks in sheets.values():
        for side, rank in ranks.items():
            totals[side] += rank
    tie_break = chair or {}
    ordered = sorted(totals, key=lambda side: (totals[side], tie_break.get(side, 5)))
    result: dict[BPSide, int] = {}
    for position, side in enumerate(ordered, start=1):
        tied = [other for other in ordered if other != side and totals[other] == totals[side]]
        if tied and not chair:
            continue  # can't separate them without the chair's sheet
        result[side] = position
    return result
