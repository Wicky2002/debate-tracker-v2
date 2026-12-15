"""Which format a figure is about.

Tournaments, teams, team members, people and schools are shared by both formats, so a query
that reads them across the board (a season's tournaments, a school's teams, a debater's
latest school) would mix BP into two-team figures. Each such query scopes itself with these.
The two-team public site, profiles and the Schools League use `TWO_TEAM`.
"""

from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, col, select

from app.models import (
    Ballot,
    BPBallot,
    BPDebateJudge,
    DebateFormat,
    DebateJudge,
    Debater,
    Institution,
    Judge,
    Team,
    TeamMember,
    Tournament,
)

TWO_TEAM = DebateFormat.TWO_TEAM


def format_tournament_ids(fmt: DebateFormat = TWO_TEAM):
    """`SELECT tournament.id` of one format, for `IN (...)` filters."""
    return select(Tournament.id).where(Tournament.format == fmt)


def tournament_is(fmt: DebateFormat = TWO_TEAM) -> ColumnElement[bool]:
    """For queries that already have `Tournament` in FROM."""
    return col(Tournament.format) == fmt


def team_is(fmt: DebateFormat = TWO_TEAM) -> ColumnElement[bool]:
    """For queries over `Team` without `Tournament` joined."""
    return col(Team.tournament_id).in_(format_tournament_ids(fmt))


# --- People and schools seen only at BP tournaments ------------------------------------------
# The two-team public site leaves these out (lists, search, counts and their own pages) until
# there are BP pages to show them on: their two-team pages would be empty. Anyone with any
# two-team history, or with no history at all, is unaffected.


def _members_of(fmt: DebateFormat):
    return (
        select(TeamMember.debater_id)
        .join(Team, col(Team.id) == col(TeamMember.team_id))
        .where(team_is(fmt))
    )


def bp_only_debater() -> ColumnElement[bool]:
    return col(Debater.id).in_(_members_of(DebateFormat.BP)) & col(Debater.id).not_in(_members_of(TWO_TEAM))


def bp_only_judge() -> ColumnElement[bool]:
    bp = select(BPDebateJudge.judge_id).union(select(BPBallot.judge_id))
    two_team = select(DebateJudge.judge_id).union(select(Ballot.judge_id))
    return col(Judge.id).in_(bp) & col(Judge.id).not_in(two_team)


def _schools_of(fmt: DebateFormat):
    # NOT IN over a NULL matches nothing, so schoolless teams are left out of the subquery.
    return select(Team.institution_id).where(team_is(fmt), col(Team.institution_id).is_not(None))


def bp_only_institution() -> ColumnElement[bool]:
    return col(Institution.id).in_(_schools_of(DebateFormat.BP)) & col(Institution.id).not_in(_schools_of(TWO_TEAM))


_BP_ONLY = {Debater: bp_only_debater, Judge: bp_only_judge, Institution: bp_only_institution}


def two_team_visible(session: Session, model: type[Debater] | type[Judge] | type[Institution], id_: int):
    """The row, unless it is missing or BP-only (one query, like `session.get`)."""
    return session.exec(select(model).where(model.id == id_, ~_BP_ONLY[model]())).first()
