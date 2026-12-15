"""The public BP pages, on the mocked BP tab from `test_bp`: Round 1 ranks Colombo A (OG) 1st,
Colombo B (CG) 2nd, Moratuwa A (OO) 3rd and Moratuwa B (CO) 4th; Colombo B wins the grand
final. Every speech is 75."""

import respx
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.models import BPDebate, BPSide, BPSpeakerScore, Debater, Institution, Judge, Round, Tournament
from app.services.bp import recompute_bp_result
from app.services.tabbycat import import_tournament
from tests.helpers import build_tournament, count_queries
from tests.test_bp import BASE_URL, SLUG, _ballot, _bp_fixture, register_bp_routes

BP = "/api/v1/public/bp"


def _import(session: Session) -> Tournament:
    with respx.mock:
        register_bp_routes()
        import_tournament(BASE_URL, SLUG, session=session)
    session.commit()
    return session.exec(select(Tournament).where(Tournament.slug == SLUG)).one()


def _id(session: Session, model, name: str) -> int:
    column = model.name if model is Institution else model.full_name
    return session.exec(select(model.id).where(column == name)).one()


def test_tournament_page_ranks_teams_on_points(anon_client: TestClient, session: Session) -> None:
    tournament = _import(session)
    page = anon_client.get(f"{BP}/tournaments/{tournament.id}").json()

    standings = [(s["rank"], s["team"]["name"], s["points"], s["finish"]) for s in page["standings"]]
    assert standings == [
        (1, "Colombo A", 3, "finalist"),
        (2, "Colombo B", 2, "champion"),
        (3, "Moratuwa A", 1, "finalist"),
        (4, "Moratuwa B", 0, "finalist"),
    ]
    first = page["standings"][0]
    assert first["placings"] == {"first": 1, "second": 0, "third": 0, "fourth": 0}
    assert (first["total_speaks"], first["average_speaks"]) == (150.0, 75.0)
    assert first["elim"]["losses"] == 1
    assert page["standings"][1]["elim"]["wins"] == 1

    assert page["champion"]["name"] == "Colombo B"
    assert sorted(t["name"] for t in page["finalists"]) == ["Colombo A", "Moratuwa A", "Moratuwa B"]

    # The tab: one prelim, so one speech qualifies; every speech is 75, so all tie for 1st.
    assert page["minimum_speeches"] == 1
    assert len(page["speakers"]) == 8
    assert {s["rank"] for s in page["speakers"]} == {1}

    r1, gf = page["rounds"]
    sides = {cell["side"]: cell for cell in r1["sides"]}
    assert (sides["og"]["points"], sides["co"]["points"]) == (3, 0)
    assert sides["cg"]["placings"]["second"] == 1
    assert sides["og"]["average_speaks"] == 150.0
    gf_sides = {cell["side"]: cell for cell in gf["sides"]}
    assert (gf_sides["oo"]["elims"], gf_sides["oo"]["advanced"], gf_sides["og"]["advanced"]) == (1, 1, 0)

    summary = page["summary"]
    assert (summary["teams"], summary["debaters"], summary["debates"], summary["institutions"]) == (4, 8, 2, 2)
    assert (summary["prelim_rounds"], summary["elim_rounds"], summary["mean_speaker_score"]) == (1, 1, 75.0)
    assert [j["judge"]["name"] for j in page["judges"]][0] == "Ishara Gunaratne"
    assert page["judges"][0]["chaired"] == 2

    # Debates list the benches in order with their results.
    r1_row = next(d for d in page["debates"] if d["round"]["abbr"] == "R1")
    assert [(t["side"], t["team"]["name"], t["rank"]) for t in r1_row["teams"]] == [
        ("og", "Colombo A", 1),
        ("oo", "Moratuwa A", 3),
        ("cg", "Colombo B", 2),
        ("co", "Moratuwa B", 4),
    ]
    assert r1_row["chair"]["name"] == "Ishara Gunaratne"


def test_tournament_list(anon_client: TestClient, session: Session) -> None:
    tournament = _import(session)
    listing = anon_client.get(f"{BP}/tournaments").json()
    assert listing["total"] == 1
    row = listing["items"][0]
    assert (row["tournament"]["id"], row["teams"], row["debates"], row["champion"]["name"]) == (
        tournament.id, 4, 2, "Colombo B"
    )


def test_debate_page_shows_ranks_benches_and_speeches(anon_client: TestClient, session: Session) -> None:
    tournament = _import(session)
    r1 = session.exec(select(Round).where(Round.tournament_id == tournament.id, Round.seq == 1)).one()
    debate = session.exec(select(BPDebate).where(BPDebate.round_id == r1.id)).one()
    page = anon_client.get(f"{BP}/debates/{debate.id}").json()

    assert [(t["side"], t["rank"], t["points"], t["total"]) for t in page["teams"]] == [
        ("og", 1, 3, 150.0),
        ("oo", 3, 1, 150.0),
        ("cg", 2, 2, 150.0),
        ("co", 4, 0, 150.0),
    ]
    assert [(s["side"], s["position"]) for s in page["speakers"]][:2] == [("og", 1), ("og", 2)]
    assert page["speakers"][0]["debater"]["name"] == "Amaya Perera"
    assert page["speakers"][0]["average"] == 75.0
    chair = page["panel"][0]
    assert (chair["judge"]["name"], chair["is_chair"], chair["submitted"]) == ("Ishara Gunaratne", True, True)


def test_debater_page(anon_client: TestClient, session: Session) -> None:
    _import(session)
    page = anon_client.get(f"{BP}/debaters/{_id(session, Debater, 'Amaya Perera')}").json()

    summary = page["summary"]
    assert (summary["tournaments"], summary["debates"], summary["speeches"]) == (1, 2, 1)
    assert (summary["average"], summary["points"], summary["points_per_debate"]) == (75.0, 3, 3.0)
    assert summary["placings"]["first"] == 1
    assert (summary["elim"]["wins"], summary["elim"]["losses"]) == (0, 1)
    assert page["institution"]["name"] == "University of Colombo"

    (row,) = page["tournaments"]
    assert (row["team"]["name"], row["team_rank"], row["teams"], row["points"], row["finish"]) == (
        "Colombo A", 1, 4, 3, "finalist"
    )
    assert [p["name"] for p in row["partners"]] == ["Binura Silva"]
    assert page["partners"][0]["debater"]["name"] == "Binura Silva"

    cells = {(c["side"], c["position"]): c for c in page["positions"]}
    assert (cells[("og", 1)]["average"], cells[("og", 1)]["count"]) == (75.0, 1)
    assert cells[("co", 2)]["count"] == 0
    (speech,) = page["speeches"]
    assert (speech["side"], speech["position"], speech["rank"], speech["points"]) == ("og", 1, 1, 3)


def test_judge_page(anon_client: TestClient, session: Session) -> None:
    _import(session)
    page = anon_client.get(f"{BP}/judges/{_id(session, Judge, 'Ishara Gunaratne')}").json()
    summary = page["summary"]
    assert (summary["tournaments"], summary["debates"], summary["chaired"], summary["ballots_cast"]) == (1, 2, 2, 2)
    assert summary["average"] == 75.0
    (row,) = page["tournaments"]
    assert row["highest_round"]["abbr"] == "GF"
    assert [d["debate"]["round"]["abbr"] for d in page["debates"]] == ["GF", "R1"]

    panellist = anon_client.get(f"{BP}/judges/{_id(session, Judge, 'Janith Kumara')}").json()
    assert (panellist["summary"]["panellist"], panellist["summary"]["ballots_cast"]) == (2, 0)


def test_school_page(anon_client: TestClient, session: Session) -> None:
    _import(session)
    page = anon_client.get(f"{BP}/institutions/{_id(session, Institution, 'University of Colombo')}").json()
    summary = page["summary"]
    assert (summary["tournaments"], summary["teams"], summary["debaters"]) == (1, 2, 4)
    assert (summary["points"], summary["points_per_debate"], summary["breaks"], summary["finals"], summary["titles"]) == (
        5, 2.5, 2, 2, 1
    )
    assert summary["placings"] == {"first": 1, "second": 1, "third": 0, "fourth": 0}
    assert [(t["team"]["name"], t["rank"]) for t in page["teams"]] == [("Colombo A", 1), ("Colombo B", 2)]
    assert {r["debater"]["name"] for r in page["roster"]} == {
        "Amaya Perera", "Binura Silva", "Chathu Fernando", "Dilan Jayasuriya"
    }


def test_pages_404_without_bp_history(client: TestClient, anon_client: TestClient, session: Session) -> None:
    built = build_tournament(client, teams=2, prelim_rounds=1, elim_rounds=0, slug="two-team")
    debater = built["teams"][0]["debaters"][0]["id"]
    judge = built["judges"][0]["id"]
    for path in (
        f"{BP}/tournaments/{built['tournament']['id']}",
        f"{BP}/debaters/{debater}",
        f"{BP}/judges/{judge}",
        f"{BP}/debaters/999999",
        f"{BP}/debates/999999",
        f"{BP}/institutions/999999",
    ):
        assert anon_client.get(path).status_code == 404, path
    assert anon_client.get(f"{BP}/tournaments").json()["total"] == 0


def test_a_voting_panel_counts_only_counted_ballots(anon_client: TestClient, session: Session) -> None:
    fx = _bp_fixture(session, slug="panel", judges=2)
    ranks = {BPSide.OG: 1, BPSide.OO: 2, BPSide.CG: 3, BPSide.CO: 4}
    _ballot(session, fx, fx["judges"][0], ranks=ranks)
    discarded = _ballot(session, fx, fx["judges"][1], ranks=ranks, discarded=True)
    for score in session.exec(select(BPSpeakerScore).where(BPSpeakerScore.bp_ballot_id == discarded.id)).all():
        score.final_score = 60.0  # left out of the average
        session.add(score)
    recompute_bp_result(session, fx["debate"])
    session.commit()

    page = anon_client.get(f"{BP}/debates/{fx['debate'].id}").json()
    sheet = page["speakers"][0]
    assert sheet["average"] == 75.0
    assert sorted(j["discarded"] for j in sheet["by_judge"]) == [False, True]
    assert [m["discarded"] for m in page["panel"]] == [False, True]


def test_page_query_counts_dont_grow_with_the_tab(anon_client: TestClient, session: Session) -> None:
    """A one-debate tab and the four-team tab with a final run the same number of queries."""
    small = _bp_fixture(session, slug="small", judges=1)
    school = Institution(name="Small School")  # like the large tab, its teams have a school
    session.add(school)
    session.flush()
    for team in small["teams"].values():
        team.institution_id = school.id
        session.add(team)
    _ballot(session, small, small["judges"][0], ranks={BPSide.OG: 1, BPSide.OO: 2, BPSide.CG: 3, BPSide.CO: 4})
    recompute_bp_result(session, small["debate"])
    session.commit()
    large = _import(session)

    counts = []
    for tid in (small["tournament"].id, large.id):
        session.expire_all()
        with count_queries(session) as statements:
            assert anon_client.get(f"{BP}/tournaments/{tid}").status_code == 200
        counts.append(len(statements))
    assert counts[1] <= counts[0], counts


def test_tournament_list_query_count_doesnt_grow(anon_client: TestClient, session: Session) -> None:
    _import(session)
    with count_queries(session) as one:
        assert anon_client.get(f"{BP}/tournaments").json()["total"] == 1
    for slug in ("extra-a", "extra-b"):
        fx = _bp_fixture(session, slug=slug, judges=1)
        _ballot(session, fx, fx["judges"][0], ranks={BPSide.OG: 1, BPSide.OO: 2, BPSide.CG: 3, BPSide.CO: 4})
        recompute_bp_result(session, fx["debate"])
    session.commit()
    session.expire_all()
    with count_queries(session) as three:
        assert anon_client.get(f"{BP}/tournaments").json()["total"] == 3
    assert len(three) <= len(one), (len(one), len(three))
