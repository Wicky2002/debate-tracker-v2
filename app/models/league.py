"""The DC Schools League: which tournaments count each season, who hosted them, and the results
the board enters by hand (tournaments that were never imported, or a tab that is wrong).

Kept apart from `Tournament` because `TournamentPublic` is served by the open API, and because a
league tournament need not be imported at all (`tournament_id` is null then)."""

from datetime import date as Date

from sqlmodel import Field, SQLModel, UniqueConstraint

from app.models.enums import DebateFormat, LeagueFinish
from app.models.membership import YEAR_MAX, YEAR_MIN


class LeagueTournamentBase(SQLModel):
    season: int = Field(ge=YEAR_MIN, le=YEAR_MAX, index=True)
    name: str = Field(min_length=1)
    # The column header on the league table ("AC-VV"); falls back to the tournament's abbr.
    label: str | None = None
    date: Date | None = None
    # Who ran it when no school did ("Organised by an external club"): no host rows then.
    organizer_note: str | None = None
    # The size the hosting points go by (24-29 / 30-35 / 36+), entered by the board.
    team_count: int | None = Field(default=None, ge=0)


class LeagueTournament(LeagueTournamentBase, table=True):
    id: int | None = Field(default=None, primary_key=True)
    # Which league: the Schools League (two-team) or the BP league. Set when it is added
    # (from the linked tournament, if any) and never changed.
    format: DebateFormat = DebateFormat.TWO_TEAM
    # The imported tab, when there is one. A deleted tournament leaves a manual league entry.
    tournament_id: int | None = Field(
        default=None, foreign_key="tournament.id", unique=True, ondelete="SET NULL"
    )


class LeagueTournamentCreate(SQLModel):
    """`name`, `date`, `season` and `format` default from the linked tournament."""

    format: DebateFormat | None = None
    season: int | None = Field(default=None, ge=YEAR_MIN, le=YEAR_MAX)
    name: str | None = Field(default=None, min_length=1)
    label: str | None = None
    date: Date | None = None
    organizer_note: str | None = None
    team_count: int | None = Field(default=None, ge=0)
    tournament_id: int | None = None
    host_ids: list[int] = []


class LeagueTournamentUpdate(SQLModel):
    season: int | None = Field(default=None, ge=YEAR_MIN, le=YEAR_MAX)
    name: str | None = Field(default=None, min_length=1)
    label: str | None = None
    date: Date | None = None
    organizer_note: str | None = None
    team_count: int | None = Field(default=None, ge=0)
    tournament_id: int | None = None
    # Replaces the hosts when given; an empty list means an external organizer.
    host_ids: list[int] | None = None


class LeagueHost(SQLModel, table=True):
    """A school that hosted (or co-hosted) a league tournament; the hosting points are split
    equally between a tournament's hosts."""

    __table_args__ = (UniqueConstraint("league_tournament_id", "institution_id"),)

    id: int | None = Field(default=None, primary_key=True)
    league_tournament_id: int = Field(
        foreign_key="leaguetournament.id", index=True, ondelete="CASCADE"
    )
    institution_id: int = Field(foreign_key="institution.id", index=True)


class LeagueResultBase(SQLModel):
    finish: LeagueFinish
    team_name: str | None = None
    note: str | None = None


class LeagueResult(LeagueResultBase, table=True):
    """A school's knockout finish entered by hand: the whole result list of a tournament that
    was never imported, or an override of one school's computed finish at an imported one."""

    __table_args__ = (UniqueConstraint("league_tournament_id", "institution_id"),)

    id: int | None = Field(default=None, primary_key=True)
    league_tournament_id: int = Field(
        foreign_key="leaguetournament.id", index=True, ondelete="CASCADE"
    )
    institution_id: int = Field(foreign_key="institution.id", index=True)


class LeagueResultIn(LeagueResultBase):
    institution_id: int


class LeagueAdjustmentBase(SQLModel):
    season: int = Field(ge=YEAR_MIN, le=YEAR_MAX, index=True)
    points: float
    reason: str = Field(min_length=1)


class LeagueAdjustment(LeagueAdjustmentBase, table=True):
    """Points outside the rules (a penalty, a board decision). With no tournament it goes in
    the table's "Other" column."""

    format: DebateFormat = DebateFormat.TWO_TEAM


    id: int | None = Field(default=None, primary_key=True)
    institution_id: int = Field(foreign_key="institution.id", index=True)
    league_tournament_id: int | None = Field(
        default=None, foreign_key="leaguetournament.id", ondelete="SET NULL"
    )


class LeagueAdjustmentCreate(LeagueAdjustmentBase):
    format: DebateFormat = DebateFormat.TWO_TEAM  # the league it counts in
    institution_id: int
    league_tournament_id: int | None = None


class LeagueAdjustmentPublic(LeagueAdjustmentBase):
    id: int
    format: DebateFormat
    institution_id: int
    league_tournament_id: int | None


class LeagueAdjustmentUpdate(SQLModel):
    season: int | None = Field(default=None, ge=YEAR_MIN, le=YEAR_MAX)
    points: float | None = None
    reason: str | None = Field(default=None, min_length=1)
    institution_id: int | None = None
    league_tournament_id: int | None = None
