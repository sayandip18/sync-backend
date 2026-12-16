"""Check a suggestion, and let a person approve it (DESIGN 8.1, 8.4).

Services own the transaction: one `pool.connection()` block is one commit.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from typing import Any
from uuid import UUID

from psycopg_pool import ConnectionPool

from app.api.errors import ProblemError, not_found
from app.api.schemas import ApprovalIn, SuggestionIn
from app.db.repositories import profiler, raw, suggestions, versions
from app.domain import checks as ck
from app.domain.diff import Change, diff
from app.domain.models import Column, UnknownOverrideColumn, apply_overrides, validate_columns
from app.domain.profile import Profile
from app.services.limits import Limits
from app.services.profile_cache import ProfileCache
from app.tenancy import TenantContext

log = logging.getLogger(__name__)

# Stored status for each automatic decision; an approved one is moved to 'approved' once saved.
_STATUS = {"approved": "open", "needs_review": "open", "rejected": "rejected"}


def result_body(
    suggestion_id: UUID | str,
    dataset: str,
    decision: str,
    version: int | None,
    change_type: str | None,
    checks: list[dict[str, Any]],
) -> dict[str, Any]:
    """SuggestionResult as openapi.yaml defines it (stored-only fields are dropped)."""
    api_checks = [{k: v for k, v in c.items() if k != "failing_values"} for c in checks]
    return {
        "suggestion_id": str(suggestion_id),
        "dataset": dataset,
        "decision": decision,
        "version": version,
        "change_type": change_type,
        "checks": api_checks,
    }


def _parse_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError:
        raise not_found("The suggestion") from None


def _approvable(s: dict[str, Any] | None) -> dict[str, Any]:
    if s is None:
        raise not_found("The suggestion")
    if s["status"] == "approved":
        raise ProblemError(
            409,
            "already_approved",
            "This suggestion is already approved"
            + (f" as version {s['resulting_version']}." if s["resulting_version"] else "."),
        )
    if s["decision"] != "needs_review":
        raise ProblemError(
            409,
            "not_approvable",
            f"Only a suggestion that needs review can be approved; this one is {s['decision']}. "
            "Fix the design and submit a new suggestion.",
        )
    return s


class SuggestionService:
    def __init__(
        self,
        pool: ConnectionPool,
        check_pool: ConnectionPool,
        limits: Limits,
        cache: ProfileCache | None = None,
    ) -> None:
        self.pool, self.check_pool, self.limits, self.cache = pool, check_pool, limits, cache

    def _check(self, ctx: TenantContext, dataset: str, columns: list[Column]) -> list[ck.CheckResult]:
        """Read every raw row and evaluate the design: minutes for millions of rows. It takes its turn, on
        connections of its own, and no lock or other transaction is held meanwhile."""
        if self.cache is None:
            return ck.evaluate(columns, self._scan(ctx, dataset, columns))
        with self.pool.connection() as conn:
            fingerprint = raw.profile_fingerprint(conn, ctx, dataset)
        have = self.cache.load(ctx.tenant_id, dataset, fingerprint, columns)
        missing = {c.source_name for c in columns if c.source_name not in have.columns}
        need_ids = any(c.part_of_id for c in columns) and have.ids is None
        if missing or need_ids:
            # Read only what is not cached. A column kept just for the ID is read as part of the ID and,
            # since it is read anyway, cached too.
            work = [
                replace(c, part_of_id=need_ids and c.part_of_id)
                for c in columns
                if c.source_name in missing or (need_ids and c.part_of_id)
            ]
            fresh = self._scan(ctx, dataset, work)
            self.cache.store(ctx.tenant_id, dataset, fingerprint, work, dict(fresh.columns), fresh.ids)
            have.columns.update(fresh.columns)
            have.ids = fresh.ids if need_ids else have.ids
        log.info(
            "profile cache",
            extra={
                "fields": {
                    "dataset": dataset,
                    "columns": len(columns),
                    "read": len(missing),
                    "id_read": need_ids,
                }
            },
        )
        return ck.evaluate(columns, Profile(columns=have.columns, ids=have.ids))

    def _scan(self, ctx: TenantContext, dataset: str, columns: list[Column]) -> Profile:
        with self.limits.checks.slot(ctx.tenant_id), self.check_pool.connection() as conn:
            return profiler.profile_dataset(conn, ctx.tenant_id, dataset, columns)

    # -- POST /suggestions -----------------------------------------------------------------------
    def submit(self, ctx: TenantContext, body: SuggestionIn) -> dict[str, Any]:
        if body.tenant_id is not None and body.tenant_id != ctx.tenant_id:
            raise ProblemError(
                422,
                "invalid_suggestion",
                "tenant_id in the body must match the tenant in the path (or be left out).",
            )
        columns = [Column.from_dict(c.model_dump()) for c in body.columns]
        problems = validate_columns(columns)
        if problems:
            raise ProblemError(422, "invalid_suggestion", "; ".join(problems))
        dataset = body.dataset

        with self.pool.connection() as conn:
            if not raw.dataset_exists(conn, ctx, dataset):
                raise not_found(f"Dataset '{dataset}'")
        results = self._check(ctx, dataset, columns)
        with self.pool.connection() as conn:
            change = diff(versions.latest_columns(conn, ctx, dataset), columns)
            decision = ck.decide(results, change.needs_person)
            stored = [r.to_stored() for r in results]
            sid = uuid.uuid4()
            suggestions.insert(
                conn,
                ctx,
                sid,
                dataset,
                body.model_dump(mode="json"),
                decision,
                change.change_type,
                stored,
                _STATUS[decision],
            )
            version: int | None = None
            change_type = change.change_type
            if decision == "approved":
                # The version save re-checks under the dataset lock: if another request changed the
                # latest design meanwhile and the change now needs a person, it refuses.
                saved = versions.save_version(conn, ctx, dataset, columns, sid, allow_person_change=False)
                if saved is None:
                    decision = "needs_review"
                    suggestions.mark_decided(conn, ctx, sid, decision, "open", None, change_type, stored)
                else:
                    version, change_type = saved.version, saved.change_type
                    suggestions.mark_decided(
                        conn, ctx, sid, decision, "approved", version, change_type, stored
                    )
            return result_body(sid, dataset, decision, version, change_type, stored)

    # -- GET /suggestions/{id} -------------------------------------------------------------------
    def get(self, ctx: TenantContext, suggestion_id: str) -> dict[str, Any]:
        sid = _parse_uuid(suggestion_id)
        with self.pool.connection() as conn:
            r = suggestions.get(conn, ctx, sid)
        if r is None:
            raise not_found("The suggestion")
        return result_body(
            sid, r["dataset"], r["decision"], r["resulting_version"], r["change_type"], r["checks"]
        )

    # -- POST /suggestions/{id}/approve ----------------------------------------------------------
    def approve(self, ctx: TenantContext, suggestion_id: str, body: ApprovalIn) -> dict[str, Any]:
        sid = _parse_uuid(suggestion_id)
        with self.pool.connection() as conn:
            s = _approvable(suggestions.get(conn, ctx, sid))

        dataset = s["dataset"]
        original = [Column.from_dict(c) for c in s["payload"]["columns"]]
        overrides = [o.given() for o in body.columns]
        try:
            columns = apply_overrides(original, overrides)
        except UnknownOverrideColumn as e:
            raise ProblemError(422, "invalid_override", str(e)) from None
        problems = validate_columns(columns)
        if problems:
            raise ProblemError(422, "invalid_override", "; ".join(problems))

        # Re-run the profile, evaluation and diff with the person's changes applied.
        results = self._check(ctx, dataset, columns)
        with self.pool.connection() as conn:
            # Locked, and asked again: someone else may have approved it while the rows were read.
            _approvable(suggestions.get(conn, ctx, sid, lock=True))
            change: Change = diff(versions.latest_columns(conn, ctx, dataset), columns)
            stored = [r.to_stored() for r in results]

            if not ck.data_checks_pass(results):
                # A person may accept a judgement flag, never a failing data check. Nothing is saved.
                failed = ck.failing_columns(results) or ["the ID"]
                raise ProblemError(
                    409,
                    "checks_failed",
                    "A data check still fails after your changes (column(s): "
                    + ", ".join(failed)
                    + "). Fix the data or the design and approve again.",
                    extra={
                        "result": result_body(
                            sid,
                            dataset,
                            ck.decide(results, change.needs_person),
                            None,
                            change.change_type,
                            stored,
                        )
                    },
                )

            saved = versions.save_version(conn, ctx, dataset, columns, sid, allow_person_change=True)
            assert saved is not None
            suggestions.mark_decided(
                conn,
                ctx,
                sid,
                "approved",
                "approved",
                saved.version,
                saved.change_type,
                stored,
                overrides=overrides,
                decided_by=body.approved_by,
            )
            return result_body(sid, dataset, "approved", saved.version, saved.change_type, stored)
