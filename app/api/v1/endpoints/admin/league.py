from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.crud import ListParams, add_crud_routes
from app.api.deps import SessionDep, get_or_404
from app.models import (
    DebateFormat,
    Institution,
    LeagueAdjustment,
    LeagueAdjustmentCreate,
    LeagueAdjustmentPublic,
    LeagueAdjustmentUpdate,
    LeagueResultIn,
    LeagueTournament,
    LeagueTournamentCreate,
    LeagueTournamentUpdate,
)
from app.models.membership import YEAR_MAX, YEAR_MIN
from app.services import league as league_service
from app.services.public_site.schemas import TournamentRef

router = APIRouter()

views = APIRouter(prefix="/league", tags=["admin: league"])

SeasonQuery = Query(ge=YEAR_MIN, le=YEAR_MAX)
# Which league: the Schools League (two_team, the default) or the BP league (bp).
FormatQuery = Query(default=DebateFormat.TWO_TEAM, alias="format")


@contextmanager
def league_errors() -> Iterator[None]:
    try:
        yield
    except league_service.LeagueNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except league_service.LeagueInvalid as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except league_service.LeagueConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@views.get("/tournaments", response_model=list[league_service.LeagueTournamentAdmin])
def list_league_tournaments(
    session: SessionDep, season: int = SeasonQuery, fmt: DebateFormat = FormatQuery
) -> list[league_service.LeagueTournamentAdmin]:
    """The season's league tournaments in date order, with hosts and hosting points."""
    return league_service.admin_tournaments(session, season, fmt)


@views.get("/candidates", response_model=list[TournamentRef])
def league_candidates(
    session: SessionDep, season: int = SeasonQuery, fmt: DebateFormat = FormatQuery
) -> list[TournamentRef]:
    """Imported tournaments of that season and format that aren't in a league yet."""
    return league_service.candidates(session, season, fmt)


@views.get("/issues", response_model=list[league_service.LeagueIssue])
def league_issues(
    session: SessionDep, season: int = SeasonQuery, fmt: DebateFormat = FormatQuery
) -> list[league_service.LeagueIssue]:
    """What keeps the season's table from being right: teams with a finish but no school,
    tabs with no final, hosted tournaments with no team count, manual ones with no results."""
    return league_service.league_issues(session, season, fmt)


@views.post(
    "/tournaments",
    response_model=league_service.LeagueTournamentAdmin,
    status_code=status.HTTP_201_CREATED,
)
def create_league_tournament(
    body: LeagueTournamentCreate, session: SessionDep
) -> league_service.LeagueTournamentAdmin:
    """Add a tournament to the league: link an imported one (`tournament_id`; name, date and
    season default from it) or give a name for one that was never imported. `host_ids` empty
    means an external organizer."""
    with league_errors():
        lt = league_service.create_league_tournament(session, body)
    return league_service.admin_tournament(session, lt)


@views.patch("/tournaments/{league_tournament_id}", response_model=league_service.LeagueTournamentAdmin)
def update_league_tournament(
    league_tournament_id: int, body: LeagueTournamentUpdate, session: SessionDep
) -> league_service.LeagueTournamentAdmin:
    """`host_ids`, when given, replaces the hosts."""
    lt = get_or_404(session, LeagueTournament, league_tournament_id)
    with league_errors():
        lt = league_service.update_league_tournament(session, lt, body)
    return league_service.admin_tournament(session, lt)


@views.delete("/tournaments/{league_tournament_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_league_tournament(league_tournament_id: int, session: SessionDep) -> Response:
    """Removes it from the league with its hosts and manual results. Its adjustments move to
    the "Other" column."""
    league_service.delete_league_tournament(session, get_or_404(session, LeagueTournament, league_tournament_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@views.get("/tournaments/{league_tournament_id}/results", response_model=league_service.LeagueResults)
def league_results(league_tournament_id: int, session: SessionDep) -> league_service.LeagueResults:
    """Each school's computed best finish (imported tournaments) next to its manual entry."""
    return league_service.admin_results(session, get_or_404(session, LeagueTournament, league_tournament_id))


@views.put("/tournaments/{league_tournament_id}/results", response_model=league_service.LeagueResults)
def set_league_results(
    league_tournament_id: int, body: list[LeagueResultIn], session: SessionDep
) -> league_service.LeagueResults:
    """Replaces every manual result of the tournament. For an imported tournament a manual
    result overrides that school's computed finish; leave a school out to use the tab again."""
    lt = get_or_404(session, LeagueTournament, league_tournament_id)
    with league_errors():
        league_service.set_results(session, lt, body)
    return league_service.admin_results(session, lt)


router.include_router(views)


class AdjustmentFilters(ListParams):
    season: int | None = None
    format: DebateFormat | None = None
    institution_id: int | None = None


adjustments = APIRouter(prefix="/league-adjustments", tags=["admin: league"])
add_crud_routes(
    adjustments,
    noun="league_adjustment",
    model=LeagueAdjustment,
    create_schema=LeagueAdjustmentCreate,
    public_schema=LeagueAdjustmentPublic,
    update_schema=LeagueAdjustmentUpdate,
    filters=AdjustmentFilters,
    order_by=(LeagueAdjustment.season.desc(), LeagueAdjustment.id),
    parents={"institution_id": Institution, "league_tournament_id": LeagueTournament},
)
router.include_router(adjustments)
