"""Fair and bounded job claiming (DESIGN 8.5, ADR point 4).

Everything runs in ONE transaction that is rolled back. claim_job takes a transaction-level advisory
lock, so the app's own worker threads cannot claim these rows, and they cannot see them anyway.
"""

from __future__ import annotations

import psycopg

from app.db.repositories.builds import claim_job


def seed(conn: psycopg.Connection, tenant: str, n_queued: int, n_running: int = 0) -> None:
    conn.execute(
        "INSERT INTO registry.datasets (tenant_id, dataset, latest_version) VALUES (%s, 'd', 1)", (tenant,)
    )
    conn.execute(
        "INSERT INTO registry.dataset_versions "
        "(tenant_id, dataset, version, design, design_hash, change_type) "
        "VALUES (%s, 'd', 1, '[]', 'h', 'first_version')",
        (tenant,),
    )
    for _ in range(n_running):
        conn.execute(
            "INSERT INTO registry.build_jobs (tenant_id, dataset, version, status) "
            "VALUES (%s, 'd', 1, 'running')",
            (tenant,),
        )
    # Distinct versions would be needed for several queued rows of one dataset (one queued per version),
    # so use distinct datasets.
    for i in range(n_queued):
        ds = f"q{i}"
        conn.execute(
            "INSERT INTO registry.datasets (tenant_id, dataset, latest_version) VALUES (%s, %s, 1)",
            (tenant, ds),
        )
        conn.execute(
            "INSERT INTO registry.dataset_versions "
            "(tenant_id, dataset, version, design, design_hash, change_type) "
            "VALUES (%s, %s, 1, '[]', 'h', 'first_version')",
            (tenant, ds),
        )
        conn.execute(
            "INSERT INTO registry.build_jobs (tenant_id, dataset, version, created_at) "
            "VALUES (%s, %s, 1, now() + make_interval(secs => %s))",
            (tenant, ds, i),
        )


def test_per_tenant_cap_and_fairness(raw_dsn: str) -> None:
    with psycopg.connect(raw_dsn) as conn:
        try:
            seed(conn, "fair_a", n_queued=3)
            seed(conn, "fair_b", n_queued=2)
            seed(conn, "fair_c", n_queued=1, n_running=1)  # already at the cap
            order = []
            for _ in range(10):
                job = claim_job(conn, per_tenant_cap=1)
                if job is None:
                    break
                order.append(job["tenant_id"])
            # With cap 1: a and b each get one running job; c is at its cap; nobody gets a second.
            assert sorted(order) == ["fair_a", "fair_b"]
            # At cap 2 every tenant (each now has 1 running) may start exactly one more.
            order = []
            for _ in range(10):
                job = claim_job(conn, per_tenant_cap=2)
                if job is None:
                    break
                order.append(job["tenant_id"])
            assert sorted(order) == ["fair_a", "fair_b", "fair_c"]
        finally:
            conn.rollback()


def test_one_tenants_backlog_does_not_starve_another(raw_dsn: str) -> None:
    with psycopg.connect(raw_dsn) as conn:
        try:
            seed(conn, "bulk", n_queued=5)
            seed(conn, "small", n_queued=1)
            first = claim_job(conn, per_tenant_cap=2)
            second = claim_job(conn, per_tenant_cap=2)
            assert {first["tenant_id"], second["tenant_id"]} == {"bulk", "small"}
        finally:
            conn.rollback()


def test_groups_take_turns_even_when_jobs_complete(raw_dsn: str) -> None:
    """With cap 1 every finished group is back at zero running, so age alone must not decide."""
    with psycopg.connect(raw_dsn) as conn:
        try:
            seed(conn, "turn_a", n_queued=3)
            seed(conn, "turn_b", n_queued=3)
            seed(conn, "turn_c", n_queued=1)
            conn.execute(
                "UPDATE registry.build_jobs SET created_at = now() + interval '1 hour' "
                "WHERE tenant_id = 'turn_c'"
            )
            order = []
            for _ in range(7):
                job = claim_job(conn, per_tenant_cap=1)
                order.append(job["tenant_id"][-1])
                conn.execute(
                    "UPDATE registry.build_jobs SET status = 'succeeded' WHERE id = %s", (job["id"],)
                )
            # c's only job is the newest of all, yet it runs in the first round, not after both backlogs.
            assert sorted(order[:3]) == ["a", "b", "c"]
            assert sorted(order[3:5]) == sorted(order[5:]) == ["a", "b"]
        finally:
            conn.rollback()


def test_a_version_already_building_is_not_claimed_twice(raw_dsn: str) -> None:
    with psycopg.connect(raw_dsn) as conn:
        try:
            seed(conn, "same", n_queued=1)
            first = claim_job(conn, per_tenant_cap=5)
            conn.execute(
                "INSERT INTO registry.build_jobs (tenant_id, dataset, version) VALUES ('same', %s, %s)",
                (first["dataset"], first["version"]),
            )
            assert claim_job(conn, per_tenant_cap=5) is None
        finally:
            conn.rollback()
