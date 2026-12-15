from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import SessionDep, get_or_404
from app.models import BPDebate, DebateFormat, Debater, Institution, Judge
from app.models.membership import YEAR_MAX, YEAR_MIN
from app.services import league as league_service
from app.services.public_site import bp

# British Parliamentary pages. A debater, judge or school with no BP history 404s here, as
# one with only BP history does on the two-team pages.
router = APIRouter(prefix="/bp", tags=["public"])


def _not_found(kind: str, id_: int) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=f"No British Parliamentary record for {kind} {id_}")


@router.get("/league", response_model=league_service.League)
def get_bp_league(
    session: SessionDep,
    season: int | None = Query(default=None, ge=YEAR_MIN, le=YEAR_MAX),
) -> league_service.League:
    """The BP league table for a season (defaults to the latest), on the Schools League's rules:
    each school's best knockout finish per league tournament, hosting points and adjustments."""
    return league_service.league(session, season, DebateFormat.BP)


@router.get("/tournaments", response_model=bp.BPTournamentList)
def list_bp_tournaments(session: SessionDep) -> bp.BPTournamentList:
    return bp.list_bp_tournaments(session)


@router.get("/tournaments/{tournament_id}", response_model=bp.PublicBPTournament)
def get_bp_tournament(tournament_id: int, session: SessionDep) -> bp.PublicBPTournament:
    page = bp.bp_tournament(session, tournament_id)
    if page is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"BP tournament {tournament_id} not found")
    return page


@router.get("/debates/{debate_id}", response_model=bp.PublicBPDebate)
def get_bp_debate(debate_id: int, session: SessionDep) -> bp.PublicBPDebate:
    return bp.build_bp_debate(session, get_or_404(session, BPDebate, debate_id))


@router.get("/debaters/{debater_id}", response_model=bp.PublicBPDebater)
def get_bp_debater(debater_id: int, session: SessionDep) -> bp.PublicBPDebater:
    get_or_404(session, Debater, debater_id)
    team_ids = bp.bp_team_ids_of_debater(session, debater_id)
    if not team_ids:
        raise _not_found("debater", debater_id)
    return bp.build_bp_debater(session, debater_id, team_ids)


@router.get("/judges/{judge_id}", response_model=bp.PublicBPJudge)
def get_bp_judge(judge_id: int, session: SessionDep) -> bp.PublicBPJudge:
    judge = get_or_404(session, Judge, judge_id)
    if not bp.bp_judge_has_history(session, judge_id):
        raise _not_found("judge", judge_id)
    return bp.build_bp_judge(session, judge)


@router.get("/institutions/{institution_id}", response_model=bp.PublicBPInstitution)
def get_bp_institution(institution_id: int, session: SessionDep) -> bp.PublicBPInstitution:
    institution = get_or_404(session, Institution, institution_id)
    team_ids = bp.bp_team_ids_of_institution(session, institution_id)
    if not team_ids:
        raise _not_found("institution", institution_id)
    return bp.build_bp_institution(session, institution, team_ids)
