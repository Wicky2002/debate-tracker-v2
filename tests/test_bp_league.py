"""The BP league: the Schools League's rules on BP tabs, kept apart from the Schools League.

The mocked tab (`test_bp`) is in March 2026: Colombo B (University of Colombo) wins the grand
final against Colombo A, Moratuwa A and Moratuwa B, so Colombo is champion (8) and Moratuwa
runner-up (6)."""

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.models import Debater, Institution
from app.services.public_site.bp import bp_bracket
from tests.helpers import build_tournament
from tests.test_bp_public import _import

API = "/api/v1"
ADMIN = f"{API}/admin/league"


def _school(session: Session, name: str) -> int:
    return session.exec(select(Institution.id).where(Institution.name == name)).one()


def _add_bp_tab(client: TestClient, session: Session, **extra) -> dict:
    tournament = _import(session)
    resp = client.post(f"{ADMIN}/tournaments", json={"tournament_id": tournament.id, **extra})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_bp_league_scores_the_final(client: TestClient, anon_client: TestClient, session: Session) -> None:
    lt = _add_bp_tab(client, session, team_count=30)
    colombo = _school(session, "University of Colombo")
    client.patch(f"{ADMIN}/tournaments/{lt['id']}", json={"host_ids": [colombo]})
    assert (lt["format"], lt["season"]) == ("bp", 2026)

    table = anon_client.get(f"{API}/public/bp/league").json()
    assert (table["format"], table["season"], table["seasons"]) == ("bp", 2026, [2026])
    rows = {r["institution"]["name"]: r for r in table["rows"]}
    assert (rows["University of Colombo"]["knockout"], rows["University of Colombo"]["hosting"]) == (8, 4)
    assert rows["University of Colombo"]["total"] == 12
    assert rows["University of Colombo"]["cells"][0]["team_name"] == "Colombo B"
    assert rows["University of Moratuwa"]["knockout"] == 6  # the final's other teams are runners-up
    assert [r["rank"] for r in table["rows"]] == [1, 2]

    # The Schools League doesn't see it.
    schools = anon_client.get(f"{API}/public/league?season=2026").json()
    assert (schools["format"], schools["tournaments"], schools["rows"]) == ("two_team", [], [])


def test_admin_views_are_per_league(client: TestClient, session: Session) -> None:
    tournament = _import(session)
    assert [t["id"] for t in client.get(f"{ADMIN}/candidates?season=2026&format=bp").json()] == [tournament.id]
    assert client.get(f"{ADMIN}/candidates?season=2026").json() == []

    client.post(f"{ADMIN}/tournaments", json={"tournament_id": tournament.id})
    assert len(client.get(f"{ADMIN}/tournaments?season=2026&format=bp").json()) == 1
    assert client.get(f"{ADMIN}/tournaments?season=2026").json() == []
    assert client.get(f"{ADMIN}/issues?season=2026&format=bp").json() == []


def test_a_tab_only_joins_its_own_league(client: TestClient, session: Session) -> None:
    bp_tab = _import(session)
    resp = client.post(f"{ADMIN}/tournaments", json={"tournament_id": bp_tab.id, "format": "two_team"})
    assert resp.status_code == 422
    assert "Schools League" in resp.json()["detail"]

    two_team = build_tournament(client, teams=2, prelim_rounds=1, elim_rounds=1, slug="schools-cup")
    resp = client.post(f"{ADMIN}/tournaments", json={"tournament_id": two_team["tournament"]["id"], "format": "bp"})
    assert resp.status_code == 422
    manual_bp = client.post(f"{ADMIN}/tournaments", json={"name": "Manual BP", "season": 2026, "format": "bp"}).json()
    resp = client.patch(f"{ADMIN}/tournaments/{manual_bp['id']}", json={"tournament_id": two_team["tournament"]["id"]})
    assert resp.status_code == 422


def test_manual_tournaments_and_adjustments_stay_in_their_league(
    client: TestClient, anon_client: TestClient, session: Session
) -> None:
    school = Institution(name="University of Kelaniya")
    session.add(school)
    session.commit()
    lt = client.post(f"{ADMIN}/tournaments", json={"name": "Kelaniya Open", "season": 2026, "format": "bp"}).json()
    assert lt["format"] == "bp"
    resp = client.put(
        f"{ADMIN}/tournaments/{lt['id']}/results",
        json=[{"institution_id": school.id, "finish": "semi", "team_name": "Kelaniya A"}],
    )
    assert resp.status_code == 200, resp.text
    adj = client.post(
        f"{API}/admin/league-adjustments",
        json={"season": 2026, "format": "bp", "institution_id": school.id, "points": -1, "reason": "late"},
    )
    assert adj.status_code == 201 and adj.json()["format"] == "bp"
    client.post(
        f"{API}/admin/league-adjustments",
        json={"season": 2026, "institution_id": school.id, "points": 5, "reason": "schools league only"},
    )

    (row,) = anon_client.get(f"{API}/public/bp/league?season=2026").json()["rows"]
    assert (row["knockout"], row["adjustments"], row["total"]) == (4, -1, 3)
    (schools_row,) = anon_client.get(f"{API}/public/league?season=2026").json()["rows"]
    assert (schools_row["knockout"], schools_row["adjustments"]) == (0, 5)
    listed = client.get(f"{API}/admin/league-adjustments?format=bp").json()
    assert [a["reason"] for a in (listed["items"] if isinstance(listed, dict) else listed)] == ["late"]


def test_debater_page_shows_bp_league_points(client: TestClient, anon_client: TestClient, session: Session) -> None:
    _add_bp_tab(client, session)
    champion = session.exec(select(Debater.id).where(Debater.full_name == "Chathu Fernando")).one()
    page = anon_client.get(f"{API}/public/bp/debaters/{champion}").json()
    (entry,) = page["league"]
    assert (entry["finish"], entry["points"], entry["team_name"]) == ("champion", 8, "Colombo B")
    (season,) = page["league_seasons"]
    assert (season["points"], season["school_total"], season["school_rank"]) == (8, 8, 1)


def test_bp_bracket_depths() -> None:
    # Partial octos (2 debates) feeding quarters (4), semis (2) and a final (1).
    po = [[(1, True), (2, True), (3, False), (4, False)], [(5, True), (6, True), (7, False), (8, False)]]
    qf = [[(1, True), (2, False), (9, True), (10, False)], [(5, True), (11, True), (12, False), (13, False)],
          [(6, False), (14, True), (15, True), (16, False)], [(17, False), (18, False), (19, True), (20, True)]]
    sf = [[(1, True), (9, True), (5, False), (11, False)], [(14, True), (15, False), (19, True), (20, False)]]
    gf = [[(1, False), (9, True), (14, False), (19, False)]]
    bracket = bp_bracket([po, qf, sf, gf])
    assert bracket.champion == 9
    assert sorted(bracket.finalists) == [1, 14, 19]
    assert (bracket.depths[5], bracket.depths[2], bracket.depths[3]) == (1, 2, 3)

    undecided = bp_bracket([qf, sf])  # no final yet: the semis' advancing teams reached it
    assert undecided.champion is None
    assert (undecided.depths[1], undecided.depths[5], undecided.depths[2]) == (0, 1, 2)
    assert not bp_bracket([]).has_elims
