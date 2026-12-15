"""The two-team public site is two-team only: adding a BP tournament (one that shares a
debater, a judge and a school with the two-team data) changes no public response, and the
people, schools and tournament seen only at BP don't get two-team pages."""

import re

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.main import app
from app.models import BPDebateJudge, BPPosition, BPSide, Debater, Institution, Judge, Team, TeamMember
from app.services.bp import recompute_bp_result
from app.services.public_site import cache
from tests.helpers import build_tournament
from tests.test_bp import _ballot, _bp_fixture

PARAM = re.compile(r"\{(\w+)\}")
VOLATILE = {"generated_at", "updated_at", "computed_at", "as_of", "cached_at"}


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _public_paths(ids: dict[str, list[int]], q: str, filters: dict[str, int]) -> list[str]:
    paths = []
    for path, methods in app.openapi()["paths"].items():
        if "get" not in methods or not path.startswith("/api/v1/public/") or path.startswith("/api/v1/public/bp/"):
            continue
        names = PARAM.findall(path)
        if any(name not in ids for name in names):
            continue
        if not names:
            if not path.endswith("/search"):  # needs a query: added below
                paths.append(path)
            continue
        for i in range(max(len(ids[name]) for name in names)):
            filled = path
            for name in names:
                filled = filled.replace(f"{{{name}}}", str(ids[name][min(i, len(ids[name]) - 1)]))
            paths.append(filled)
    paths += [f"/api/v1/public/{page}?q={q}" for page in ("search", "debaters", "judges", "institutions", "tournaments")]
    paths += [f"/api/v1/public/debates?{name}={value}" for name, value in filters.items()]
    return paths


def _snapshot(anon: TestClient, session: Session, paths: list[str]) -> dict[str, tuple]:
    cache.invalidate(session.get_bind())
    out = {}
    for path in paths:
        resp = anon.get(path)
        out[path] = (resp.status_code, _strip(resp.json()) if resp.headers.get("content-type", "").startswith("application/json") else resp.text)
    return out


def test_a_bp_tournament_changes_no_two_team_public_response(
    client: TestClient, anon_client: TestClient, session: Session
) -> None:
    built = build_tournament(client, teams=4, prelim_rounds=2, elim_rounds=1, slug="two-team-cup")
    school = Institution(name="Shared College", code="SC")
    session.add(school)
    session.flush()
    two_team = session.get(Team, built["teams"][0]["team"]["id"])
    two_team.institution_id = school.id
    session.add(two_team)
    session.commit()

    shared_debater = session.get(Debater, built["teams"][0]["debaters"][0]["id"])
    shared_judge = session.get(Judge, built["judges"][0]["id"])
    ids = {
        "tournament_id": [built["tournament"]["id"]],
        "debater_id": [shared_debater.id, built["teams"][1]["debaters"][0]["id"]],
        "judge_id": [shared_judge.id],
        "institution_id": [school.id],
        "team_id": [two_team.id],
        "debate_id": [built["prelim_rounds"][0]["debates"][0]["debate"]["id"]],
        "round_id": [built["prelim_rounds"][0]["round"]["id"]],
    }
    filters = {"debater_id": shared_debater.id, "judge_id": shared_judge.id, "institution_id": school.id}
    paths = _public_paths(ids, "cup", filters)
    before = _snapshot(anon_client, session, paths)
    assert {path: status for path, (status, _) in before.items() if status != 200} == {}

    # A BP tournament: the shared debater, judge and school take part, alongside BP-only ones.
    fx = _bp_fixture(session, slug="bp-cup", judges=2)
    og = fx["teams"][BPSide.OG]
    og.institution_id = school.id
    bp_school = Institution(name="BP University", code="BPU")
    session.add(bp_school)
    session.flush()
    fx["teams"][BPSide.OO].institution_id = bp_school.id
    replaced = fx["debaters"][(BPSide.OG, BPPosition.FIRST)]
    member = session.exec(select(TeamMember).where(TeamMember.debater_id == replaced.id)).one()
    member.debater_id = shared_debater.id
    fx["debaters"][(BPSide.OG, BPPosition.FIRST)] = shared_debater
    session.add_all([og, fx["teams"][BPSide.OO], member])
    session.add(BPDebateJudge(bp_debate_id=fx["debate"].id, judge_id=shared_judge.id))
    fx["judges"][1].institution_id = school.id  # a BP-only judge from the shared school
    session.add(fx["judges"][1])
    session.delete(replaced)
    session.flush()
    _ballot(session, fx, fx["judges"][0], ranks={BPSide.OG: 1, BPSide.OO: 2, BPSide.CG: 3, BPSide.CO: 4})
    recompute_bp_result(session, fx["debate"])
    session.commit()

    after = _snapshot(anon_client, session, paths)
    changed = [path for path in paths if before[path] != after[path]]
    assert len(paths) > 20  # the walk found the public pages
    assert changed == []

    bp_only_debater = fx["debaters"][(BPSide.CO, BPPosition.FIRST)]
    for path in (
        f"/api/v1/public/tournaments/{fx['tournament'].id}",
        f"/api/v1/public/debaters/{bp_only_debater.id}",
        f"/api/v1/public/judges/{fx['judges'][0].id}",
        f"/api/v1/public/judges/{fx['judges'][0].id}/debates",
        f"/api/v1/public/institutions/{bp_school.id}",
    ):
        assert anon_client.get(path).status_code == 404, path
