from datetime import date as Date, datetime, timezone
from typing import TYPE_CHECKING

from sqlmodel import Field, Relationship, SQLModel, UniqueConstraint

from app.models.enums import DebateFormat

if TYPE_CHECKING:
    from app.models.round import Round
    from app.models.team import Team


class TournamentBase(SQLModel):
    name: str
    abbr: str | None = None
    base_url: str | None = None
    # Unique per Tabbycat site, not globally: two tab sites can use the same slug
    # (`apiitisdc2026` is both the schools ISDC and the university IUDC).
    slug: str = Field(index=True)
    date: Date | None = None
    format: DebateFormat = DebateFormat.TWO_TEAM


class Tournament(TournamentBase, table=True):
    # NULLS NOT DISTINCT so two hand-made tournaments (no base_url) can't share a slug either.
    __table_args__ = (
        UniqueConstraint("base_url", "slug", name="uq_tournament_source", postgresql_nulls_not_distinct=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    rounds: list["Round"] = Relationship(
        back_populates="tournament",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )
    teams: list["Team"] = Relationship(
        back_populates="tournament",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )


class TournamentCreate(TournamentBase):
    pass


class TournamentPublic(TournamentBase):
    id: int
    created_at: datetime


class TournamentUpdate(SQLModel):
    name: str | None = None
    abbr: str | None = None
    slug: str | None = None
    base_url: str | None = None
    date: Date | None = None
