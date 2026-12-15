from typing import TYPE_CHECKING

from sqlmodel import CheckConstraint, Field, Relationship, SQLModel, UniqueConstraint

from app.models.enums import BPSide

if TYPE_CHECKING:
    from app.models.bp_ballot import BPBallot
    from app.models.bp_debate_judge import BPDebateJudge
    from app.models.round import Round
    from app.models.team import Team


class BPDebateBase(SQLModel):
    room: str | None = None


class BPDebate(BPDebateBase, table=True):
    """A British Parliamentary debate: four teams (`BPDebateTeam`), ranked rather than won."""

    id: int | None = Field(default=None, primary_key=True)
    round_id: int = Field(foreign_key="round.id", index=True)

    round: "Round" = Relationship(back_populates="bp_debates")
    teams: list["BPDebateTeam"] = Relationship(
        back_populates="bp_debate",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )
    judge_links: list["BPDebateJudge"] = Relationship(
        back_populates="bp_debate",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )
    ballots: list["BPBallot"] = Relationship(
        back_populates="bp_debate",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )


class BPDebateTeamBase(SQLModel):
    side: BPSide
    # The debate's result for this team, derived from the counted ballots
    # (`app/services/bp.py::recompute_bp_result`). Prelims carry a 1-4 rank and its 3/2/1/0
    # points; elimination rounds usually record only who went through, so `advanced` is set
    # instead and rank / points stay None rather than inventing a placement.
    rank: int | None = Field(default=None, ge=1, le=4)
    points: int | None = Field(default=None, ge=0, le=3)
    advanced: bool | None = None


class BPDebateTeam(BPDebateTeamBase, table=True):
    __table_args__ = (
        UniqueConstraint("bp_debate_id", "side"),
        UniqueConstraint("bp_debate_id", "team_id"),
        CheckConstraint("rank IS NULL OR (rank >= 1 AND rank <= 4)"),
        CheckConstraint("points IS NULL OR (points >= 0 AND points <= 3)"),
    )

    id: int | None = Field(default=None, primary_key=True)
    bp_debate_id: int = Field(foreign_key="bpdebate.id", index=True)
    team_id: int = Field(foreign_key="team.id", index=True)

    bp_debate: "BPDebate" = Relationship(back_populates="teams")
    team: "Team" = Relationship(back_populates="bp_debate_links")


class BPDebateTeamCreate(SQLModel):
    team_id: int
    side: BPSide


class BPDebateTeamPublic(BPDebateTeamBase):
    id: int
    bp_debate_id: int
    team_id: int


class BPDebateCreate(SQLModel):
    room: str | None = None
    teams: list[BPDebateTeamCreate]


class BPDebatePublic(BPDebateBase):
    id: int
    round_id: int


class BPDebateUpdate(SQLModel):
    room: str | None = None
