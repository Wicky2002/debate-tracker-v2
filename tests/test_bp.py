"""British Parliamentary support: importing a BP tab, the result rules, and the identity
upkeep (merge, split, delete) that every new debater / judge FK needs."""

from datetime import date

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.models import (
    BPBallot,
    BPBallotTeam,
    BPDebate,
    BPDebateJudge,
    BPDebateTeam,
    BPPosition,
    BPSide,
    BPSpeakerScore,
    Debate,
    DebateFormat,
    Debater,
    Judge,
    Round,
    Team,
    TeamMember,
    Tournament,
)
from app.services import merge, results, split
from app.services.bp import bp_points_for_rank, recompute_bp_result
from app.services.tabbycat import import_tournament

BASE_URL = "https://bp.example.com"
SLUG = "bp-open"


def u(path: str) -> str:
    return f"{BASE_URL}{path}"


def t(path: str) -> str:
    return u(f"/api/v1/tournaments/{SLUG}{path}")


INSTITUTIONS = [
    {"id": 1, "url": u("/api/v1/institutions/1"), "name": "University of Colombo", "code": "UoC"},
    {"id": 2, "url": u("/api/v1/institutions/2"), "name": "University of Moratuwa", "code": "UoM"},
]


def _speaker(id_: int, name: str) -> dict:
    return {"id": id_, "url": t(f"/speakers/{id_}"), "name": name, "email": None, "gender": None}


def _team(id_: int, name: str, institution: int, speakers: list[dict]) -> dict:
    return {
        "id": id_,
        "url": t(f"/teams/{id_}"),
        "institution": INSTITUTIONS[institution]["url"],
        "short_name": name,
        "long_name": name,
        "speakers": speakers,
    }


TEAMS = [
    _team(1, "Colombo A", 0, [_speaker(11, "Amaya Perera"), _speaker(12, "Binura Silva")]),
    _team(2, "Colombo B", 0, [_speaker(21, "Chathu Fernando"), _speaker(22, "Dilan Jayasuriya")]),
    _team(3, "Moratuwa A", 1, [_speaker(31, "Eshan Wickrama"), _speaker(32, "Fathima Rizwan")]),
    _team(4, "Moratuwa B", 1, [_speaker(41, "Gayan Bandara"), _speaker(42, "Hiruni Dias")]),
]
ADJS = [
    {"id": 101, "url": t("/adjudicators/101"), "name": "Ishara Gunaratne", "institution": None},
    {"id": 102, "url": t("/adjudicators/102"), "name": "Janith Kumara", "institution": None},
]
ROUNDS = [
    {"id": 1, "url": t("/rounds/1"), "seq": 1, "name": "Round 1", "abbreviation": "R1", "stage": "P",
     "completed": True, "starts_at": "2026-03-28T09:00:00+05:30"},
    {"id": 2, "url": t("/rounds/2"), "seq": 2, "name": "Grand Final", "abbreviation": "GF", "stage": "E",
     "completed": True, "starts_at": "2026-03-29T15:00:00+05:30"},
]
SIDES = ["og", "oo", "cg", "co"]


def _pairing(id_: int, order: list[int]) -> dict:
    return {
        "id": id_,
        "url": t(f"/rounds/{id_}/pairings/{id_}"),
        "venue": None,
        "teams": [{"team": TEAMS[i]["url"], "side": side} for i, side in zip(order, SIDES)],
        "adjudicators": {"chair": ADJS[0]["url"], "panellists": [ADJS[1]["url"]], "trainees": []},
    }


# Round 1: Colombo A (OG) 1st, Moratuwa A (OO) 3rd, Colombo B (CG) 2nd, Moratuwa B (CO) 4th.
R1_POINTS = {0: 3, 2: 1, 1: 2, 3: 0}


def _r1_ballot() -> dict:
    teams = []
    for i, side in zip([0, 2, 1, 3], SIDES):
        speakers = TEAMS[i]["speakers"]
        teams.append({
            "side": side,
            "points": R1_POINTS[i],
            "win": False,
            "score": 150.0,
            "team": TEAMS[i]["url"],
            "speeches": [{"ghost": False, "score": 75.0, "speaker": s["url"]} for s in speakers],
        })
    return {"id": 1, "version": 1, "confirmed": True, "discarded": False, "result": {"sheets": [{"teams": teams}]}}


def _gf_ballot() -> dict:
    # Only who won: no points, no speaks (how Tabbycat records a BP final).
    teams = [
        {"side": side, "points": None, "win": i == 1, "score": None, "team": TEAMS[i]["url"]}
        for i, side in zip([0, 1, 2, 3], SIDES)
    ]
    return {"id": 2, "version": 1, "confirmed": True, "discarded": False, "result": {"sheets": [{"teams": teams}]}}


def register_bp_routes() -> None:
    respx.get(t("")).mock(return_value=httpx.Response(200, json={"id": 9, "name": "BP Open 2026", "short_name": "BPO", "slug": SLUG}))
    respx.get(u("/api/v1/institutions")).mock(return_value=httpx.Response(200, json=INSTITUTIONS))
    respx.get(t("/teams")).mock(return_value=httpx.Response(200, json=TEAMS))
    respx.get(t("/adjudicators")).mock(return_value=httpx.Response(200, json=ADJS))
    respx.get(t("/venues")).mock(return_value=httpx.Response(200, json=[]))
    respx.get(t("/score-criteria")).mock(return_value=httpx.Response(200, json=[]))
    respx.get(t("/motions")).mock(return_value=httpx.Response(200, json=[]))
    respx.get(t("/rounds")).mock(return_value=httpx.Response(200, json=ROUNDS))
    respx.get(t("/rounds/1/pairings")).mock(return_value=httpx.Response(200, json=[_pairing(1, [0, 2, 1, 3])]))
    respx.get(t("/rounds/2/pairings")).mock(return_value=httpx.Response(200, json=[_pairing(2, [0, 1, 2, 3])]))
    respx.get(t("/rounds/1/pairings/1/ballots"), params={"confirmed": "true"}).mock(
        return_value=httpx.Response(200, json=[_r1_ballot()])
    )
    respx.get(t("/rounds/2/pairings/2/ballots"), params={"confirmed": "true"}).mock(
        return_value=httpx.Response(200, json=[_gf_ballot()])
    )


# --- Import ---------------------------------------------------------------------------------


def test_bp_tab_imports_as_four_team_debates(session: Session) -> None:
    with respx.mock:
        register_bp_routes()
        report = import_tournament(BASE_URL, SLUG, session=session)

    assert report.format == DebateFormat.BP
    assert report.blocking == []
    assert (report.teams, report.debaters, report.judges) == (4, 8, 2)
    assert (report.debates, report.ballots, report.speaker_scores) == (2, 2, 8)
    codes = {i.code for i in report.issues}
    assert "team_size" not in codes  # two speakers is a full BP side
    assert "debates_without_result" not in codes

    tournament = session.exec(select(Tournament).where(Tournament.slug == SLUG)).one()
    assert tournament.format == DebateFormat.BP
    assert tournament.date == date(2026, 3, 28)
    assert session.exec(select(Debate)).all() == []  # nothing in the two-team tables

    rounds = {r.abbr: r for r in session.exec(select(Round).where(Round.tournament_id == tournament.id)).all()}
    names = {team.id: team.name for team in session.exec(select(Team)).all()}

    def result(abbr: str) -> dict[str, tuple]:
        debate = session.exec(select(BPDebate).where(BPDebate.round_id == rounds[abbr].id)).one()
        rows = session.exec(select(BPDebateTeam).where(BPDebateTeam.bp_debate_id == debate.id)).all()
        return {names[r.team_id]: (r.side, r.rank, r.points, r.advanced) for r in rows}

    assert result("R1") == {
        "Colombo A": (BPSide.OG, 1, 3, None),
        "Moratuwa A": (BPSide.OO, 3, 1, None),
        "Colombo B": (BPSide.CG, 2, 2, None),
        "Moratuwa B": (BPSide.CO, 4, 0, None),
    }
    assert result("GF") == {
        "Colombo A": (BPSide.OG, None, None, False),
        "Colombo B": (BPSide.OO, None, None, True),
        "Moratuwa A": (BPSide.CG, None, None, False),
        "Moratuwa B": (BPSide.CO, None, None, False),
    }
    # The consensus sheet is credited to the chair; speeches keep their side and order.
    ballot = session.exec(select(BPBallot).join(BPDebate).where(BPDebate.round_id == rounds["R1"].id)).one()
    assert session.get(Judge, ballot.judge_id).full_name == "Ishara Gunaratne"
    positions = session.exec(select(BPSpeakerScore.side, BPSpeakerScore.position).where(BPSpeakerScore.bp_ballot_id == ballot.id)).all()
    assert sorted(positions) == sorted((side, pos) for side in BPSide for pos in BPPosition)


def test_bp_import_is_rolled_back_on_dry_run(session: Session) -> None:
    with respx.mock:
        register_bp_routes()
        report = import_tournament(BASE_URL, SLUG, session=session, dry_run=True)
    assert report.debates == 2
    assert session.exec(select(BPDebate)).all() == []
    assert session.exec(select(Tournament)).all() == []



def test_side_break_elims_are_left_out(session: Session) -> None:
    """Only the open break's elims are tracked: a novice final is skipped without fetching its
    draw (respx fails on any request that isn't mocked)."""
    open_, novice = t("/break-categories/1"), t("/break-categories/2")
    rounds = [dict(ROUNDS[0]), dict(ROUNDS[1], break_category=open_)]
    rounds.append(dict(ROUNDS[1], id=3, url=t("/rounds/3"), seq=3, name="Novice Final", abbreviation="NF", break_category=novice))
    with respx.mock:
        register_bp_routes()
        respx.get(t("/rounds")).mock(return_value=httpx.Response(200, json=rounds))
        respx.get(t("/break-categories")).mock(return_value=httpx.Response(200, json=[
            {"id": 1, "url": open_, "name": "Open", "slug": "open", "is_general": True},
            {"id": 2, "url": novice, "name": "Novice", "slug": "novice", "is_general": False},
        ]))
        report = import_tournament(BASE_URL, SLUG, session=session)

    assert report.blocking == []
    assert (report.rounds, report.debates) == (2, 2)
    skipped = next(i for i in report.issues if i.code == "side_break_rounds_skipped")
    assert "NF" in skipped.message
    assert sorted(session.exec(select(Round.abbr)).all()) == ["GF", "R1"]


# --- Result rules ---------------------------------------------------------------------------


def _bp_fixture(session: Session, *, slug: str = "bp", judges: int = 3) -> dict:
    """A one-debate BP tournament: four teams of two, a panel (the first judge chairs)."""
    tournament = Tournament(name=f"BP {slug}", slug=slug, format=DebateFormat.BP, date=date(2026, 3, 1))
    session.add(tournament)
    session.flush()
    round_ = Round(tournament_id=tournament.id, seq=1, abbr="R1")
    session.add(round_)
    session.flush()
    debate = BPDebate(round_id=round_.id)
    session.add(debate)
    session.flush()
    teams, debaters = {}, {}
    for side in BPSide:
        team = Team(tournament_id=tournament.id, name=f"{slug} {side.value}")
        session.add(team)
        session.flush()
        teams[side] = team
        session.add(BPDebateTeam(bp_debate_id=debate.id, team_id=team.id, side=side))
        for position in BPPosition:
            debater = Debater(full_name=f"{slug} {side.value} {position.value}")
            session.add(debater)
            session.flush()
            session.add(TeamMember(team_id=team.id, debater_id=debater.id))
            debaters[(side, position)] = debater
    panel = []
    for i in range(judges):
        judge = Judge(full_name=f"{slug} judge {i}")
        session.add(judge)
        session.flush()
        session.add(BPDebateJudge(bp_debate_id=debate.id, judge_id=judge.id, is_chair=i == 0))
        panel.append(judge)
    session.flush()
    return {"tournament": tournament, "debate": debate, "teams": teams, "debaters": debaters, "judges": panel}


def _ballot(session: Session, fx: dict, judge: Judge, *, ranks=None, advanced=None, scores=True, discarded=False) -> BPBallot:
    ballot = BPBallot(bp_debate_id=fx["debate"].id, judge_id=judge.id, discarded=discarded)
    session.add(ballot)
    session.flush()
    for side in BPSide:
        if ranks is not None:
            session.add(BPBallotTeam(bp_ballot_id=ballot.id, side=side, rank=ranks[side]))
        else:
            session.add(BPBallotTeam(bp_ballot_id=ballot.id, side=side, advanced=advanced[side]))
        if scores:
            for position in BPPosition:
                session.add(BPSpeakerScore(
                    bp_ballot_id=ballot.id, debater_id=fx["debaters"][(side, position)].id,
                    side=side, position=position, final_score=75.0,
                ))
    session.flush()
    return ballot


def _team_result(session: Session, fx: dict) -> dict[BPSide, tuple]:
    rows = session.exec(select(BPDebateTeam).where(BPDebateTeam.bp_debate_id == fx["debate"].id)).all()
    return {r.side: (r.rank, r.points, r.advanced) for r in rows}


OG, OO, CG, CO = BPSide.OG, BPSide.OO, BPSide.CG, BPSide.CO


def test_points_for_rank() -> None:
    assert [bp_points_for_rank(r) for r in (1, 2, 3, 4)] == [3, 2, 1, 0]
    with pytest.raises(ValueError):
        bp_points_for_rank(5)


def test_voting_panel_combines_ranks_and_the_chair_breaks_ties(session: Session) -> None:
    fx = _bp_fixture(session)
    chair, p1, p2 = fx["judges"]
    _ballot(session, fx, chair, ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    _ballot(session, fx, p1, ranks={OG: 2, OO: 1, CG: 3, CO: 4})
    _ballot(session, fx, p2, ranks={OG: 3, OO: 1, CG: 2, CO: 4}, discarded=True)  # ignored
    recompute_bp_result(session, fx["debate"])
    # OG and OO both total 3: the chair had OG first.
    assert _team_result(session, fx) == {OG: (1, 3, None), OO: (2, 2, None), CG: (3, 1, None), CO: (4, 0, None)}


def test_advance_only_sheets_go_by_majority(session: Session) -> None:
    fx = _bp_fixture(session)
    chair, p1, p2 = fx["judges"]
    _ballot(session, fx, chair, advanced={OG: True, OO: True, CG: False, CO: False}, scores=False)
    _ballot(session, fx, p1, advanced={OG: True, OO: False, CG: True, CO: False}, scores=False)
    _ballot(session, fx, p2, advanced={OG: True, OO: False, CG: True, CO: False}, scores=False)
    recompute_bp_result(session, fx["debate"])
    assert _team_result(session, fx) == {
        OG: (None, None, True), OO: (None, None, False), CG: (None, None, True), CO: (None, None, False),
    }


def test_no_counted_ballot_clears_the_result(session: Session) -> None:
    fx = _bp_fixture(session)
    ballot = _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    recompute_bp_result(session, fx["debate"])
    ballot.discarded = True
    session.add(ballot)
    recompute_bp_result(session, fx["debate"])
    assert set(_team_result(session, fx).values()) == {(None, None, None)}


# --- Identity upkeep: merge, split, delete ---------------------------------------------------


def test_debater_merge_moves_bp_speeches(session: Session) -> None:
    fx = _bp_fixture(session)
    _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    source = fx["debaters"][(OG, BPPosition.FIRST)]
    target = Debater(full_name="Someone Else")
    session.add(target)
    session.commit()

    merge.merge_debaters(session, source.id, target.id)
    assert len(session.exec(select(BPSpeakerScore).where(BPSpeakerScore.debater_id == target.id)).all()) == 1


def test_debater_merge_refuses_two_speakers_on_one_bp_ballot(session: Session) -> None:
    fx = _bp_fixture(session)
    _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    session.commit()
    a, b = fx["debaters"][(OG, BPPosition.FIRST)], fx["debaters"][(OG, BPPosition.SECOND)]
    with pytest.raises(merge.MergeConflict):
        merge.merge_debaters(session, a.id, b.id)


def test_judge_merge_moves_bp_panels_and_refuses_one_panel(session: Session) -> None:
    fx = _bp_fixture(session)
    _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    outsider = Judge(full_name="Outside Judge")
    session.add(outsider)
    session.commit()
    chair, panellist = fx["judges"][0], fx["judges"][1]

    with pytest.raises(merge.MergeConflict):
        merge.merge_judges(session, panellist.id, chair.id)

    merge.merge_judges(session, chair.id, outsider.id)
    assert session.exec(select(BPBallot.judge_id)).all() == [outsider.id]
    assert outsider.id in session.exec(select(BPDebateJudge.judge_id)).all()


def test_debater_split_moves_bp_speeches_of_the_chosen_tournament(session: Session) -> None:
    first = _bp_fixture(session, slug="one")
    second = _bp_fixture(session, slug="two")
    for fx in (first, second):
        _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    # One person in both: merge the second tournament's OG first speaker into the first's.
    person = first["debaters"][(OG, BPPosition.FIRST)]
    session.commit()
    merge.merge_debaters(session, second["debaters"][(OG, BPPosition.FIRST)].id, person.id)

    info = {row.tournament_id: row.counts for row in split.split_info_debater(session, person.id)}
    assert info[second["tournament"].id] == {"teams": 1, "speeches": 1}

    result = split.split_debater(
        session, person.id, split.DebaterSplitRequest(tournament_ids=[second["tournament"].id])
    )
    assert result.moved["speeches"] == 1
    assert len(session.exec(select(BPSpeakerScore).where(BPSpeakerScore.debater_id == result.target_id)).all()) == 1


def test_judge_split_moves_bp_panels_and_ballots(session: Session) -> None:
    first = _bp_fixture(session, slug="one", judges=1)
    second = _bp_fixture(session, slug="two", judges=1)
    for fx in (first, second):
        _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    session.commit()
    judge = first["judges"][0]
    merge.merge_judges(session, second["judges"][0].id, judge.id)

    result = split.split_judge(session, judge.id, split.JudgeSplitRequest(tournament_ids=[second["tournament"].id]))
    assert (result.moved["panels"], result.moved["ballots"]) == (1, 1)


def test_delete_guards_count_bp_history(client: TestClient, session: Session) -> None:
    fx = _bp_fixture(session)
    _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    session.commit()
    debater = fx["debaters"][(OG, BPPosition.FIRST)]
    assert client.delete(f"/api/v1/debaters/{debater.id}").status_code == 409
    assert client.delete(f"/api/v1/judges/{fx['judges'][1].id}").status_code == 409  # on the panel only


def test_tournament_delete_removes_bp_rows(session: Session) -> None:
    fx = _bp_fixture(session)
    _ballot(session, fx, fx["judges"][0], ranks={OG: 1, OO: 2, CG: 3, CO: 4})
    session.commit()

    info = results.delete_info(session, fx["tournament"])
    assert (info.teams, info.debates, info.ballots, info.speaker_scores) == (4, 1, 1, 8)

    results.delete_tournament(session, fx["tournament"])
    session.commit()
    for model in (BPDebate, BPDebateTeam, BPDebateJudge, BPBallot, BPBallotTeam, BPSpeakerScore):
        assert session.exec(select(model)).all() == [], model.__name__
