"""Tenant isolation, auth and error shape (R17, R18)."""

from __future__ import annotations

import pytest

from tests.support import GV, SR, build, col

PROBLEM = "application/problem+json"


def is_problem(r) -> None:
    assert r.headers["content-type"].startswith(PROBLEM), r.headers
    body = r.json()
    assert {"type", "title", "status", "detail", "request_id"} <= body.keys()
    assert "Traceback" not in r.text and 'File "' not in r.text


@pytest.fixture
def world(gv, make_dataset):
    """A green_valley dataset with an approved, built version, a suggestion and a job."""
    ds = make_dataset(GV, [{"Code": f"S{i}", "Marks": "x" if i == 1 else "5"} for i in range(1, 1100)])
    cols = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)]
    ok = gv.suggest(ds, cols)
    job = build(gv, ds, ok["version"])
    review = gv.suggest(ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "text")])
    return {"ds": ds, "v": ok["version"], "sid": ok["suggestion_id"], "job": job["job_id"], "rev": review}


def test_every_endpoint_answers_404_for_the_other_tenant(sr, gv, world) -> None:
    ds, v = world["ds"], world["v"]
    cases = [
        ("get", f"/suggestions/{world['sid']}", None),
        ("post", f"/suggestions/{world['rev']['suggestion_id']}/approve", {}),
        ("get", f"/datasets/{ds}/versions", None),
        ("get", f"/datasets/{ds}/versions/{v}", None),
        ("post", f"/datasets/{ds}/builds", {"version": v}),
        ("get", f"/jobs/{world['job']}", None),
        ("get", f"/datasets/{ds}/rows?version={v}", None),
        ("get", f"/datasets/{ds}/rejected?version={v}", None),
        ("post", "/suggestions", {"dataset": ds, "columns": [col("Code", "student_id")]}),
        (
            "post",
            "/joins/check",
            {"left": {"dataset": ds, "column": "marks"}, "right": {"dataset": ds, "column": "marks"}},
        ),
    ]
    for method, path, body in cases:
        r = getattr(sr, method)(path, **({"json": body} if body is not None else {}))
        # joins arrive in Phase 3; until then the route itself is absent, also a 404 problem.
        assert r.status_code == 404, (method, path, r.status_code, r.text[:200])
        is_problem(r)
    # And nothing changed for the owner.
    assert len(gv.get(f"/datasets/{ds}/versions").json()["versions"]) == 1


def test_a_key_on_another_tenants_path_is_404_not_403(client, gv) -> None:
    r = gv.c.get(f"/v1/tenants/{SR}/datasets/students/versions", headers=gv.headers)
    assert r.status_code == 404
    is_problem(r)
    r = gv.c.get("/v1/tenants/no_such_school/datasets/students/versions", headers=gv.headers)
    assert r.status_code == 404  # same answer as a real tenant that is not yours


@pytest.mark.parametrize("key", [None, "", "wrong", "gv_live_7f3a9c51e2 ", "GV_LIVE_7F3A9C51E2"])
def test_missing_or_unknown_key_is_401(client, key) -> None:
    headers = {} if key is None else {"X-Api-Key": key}
    r = client.get(f"/v1/tenants/{GV}/datasets/students/versions", headers=headers)
    assert r.status_code == 401
    is_problem(r)


def test_401_comes_before_404_so_existence_is_not_probed(client) -> None:
    r = client.get("/v1/tenants/no_such_school/datasets/x/versions")
    assert r.status_code == 401


def test_unknown_route_and_method_are_problem_json(client, gv) -> None:
    r = gv.get("/nonsense")
    assert r.status_code == 404
    is_problem(r)
    r = gv.c.delete(f"/v1/tenants/{GV}/suggestions", headers=gv.headers)
    assert r.status_code == 405
    is_problem(r)


def test_request_id_is_echoed_and_unsafe_ids_are_replaced(client, gv) -> None:
    r = gv.c.get(f"/v1/tenants/{GV}/datasets/x/versions", headers={**gv.headers, "X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123" and r.json()["request_id"] == "abc-123"
    r = gv.c.get(
        f"/v1/tenants/{GV}/datasets/x/versions", headers={**gv.headers, "X-Request-ID": "bad id\twith spaces"}
    )
    assert r.headers["x-request-id"] != "bad id\twith spaces"


def test_unexpected_errors_are_500_problem_json_without_a_stack_trace(raw_dsn) -> None:
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    from tests.support import ROOT

    app = create_app(Settings(database_url=raw_dsn, tenants_file=ROOT / "seed" / "tenants.json"))

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("secret internal detail")

    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/boom")
    assert r.status_code == 500
    is_problem(r)
    assert "secret internal detail" not in r.text and r.json()["type"].endswith("internal_error")
    assert r.headers["x-request-id"] == r.json()["request_id"]


def test_service_answers_404_not_500_when_raw_records_is_missing(raw_dsn) -> None:
    import psycopg
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    from tests.support import KEYS, RAW_DDL, ROOT

    with psycopg.connect(raw_dsn, autocommit=True) as conn:
        conn.execute("ALTER TABLE raw_records RENAME TO raw_records_hidden")
    try:
        app = create_app(Settings(database_url=raw_dsn, tenants_file=ROOT / "seed" / "tenants.json"))
        with TestClient(app, raise_server_exceptions=False) as c:
            h = {"X-Api-Key": KEYS[GV]}
            r = c.post(
                f"/v1/tenants/{GV}/suggestions",
                headers=h,
                json={"dataset": "students", "columns": [col("A", "other")]},
            )
            assert r.status_code == 404
            is_problem(r)
            assert c.get(f"/v1/tenants/{GV}/datasets/students/versions", headers=h).status_code == 404
    finally:
        with psycopg.connect(raw_dsn, autocommit=True) as conn:
            conn.execute("ALTER TABLE raw_records_hidden RENAME TO raw_records")
    assert RAW_DDL  # imported for symmetry with the fixture that created the table
