"""Feature-monitor API with explicit authentication and authorization seams.

The application must supply its session-authentication dependency. Mutation
routes enforce operator/admin authorization regardless of the caller's UI.
The dependency is also responsible for validating CSRF on cookie mutations.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Callable, FrozenSet, Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from app.domain.freshness import FreshnessPolicy, Materialization, identifier, IncidentTransition, compute_sla_compliance, SlaReport
from app.services.freshness_store import FreshnessStore, NotFoundError, ConflictError
from app.services.webhook_dispatcher import WebhookSender, default_http_sender


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: FrozenSet[str]

    def __post_init__(self):
        identifier(self.subject, "subject")
        object.__setattr__(self, "roles", frozenset(self.roles))


class PolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    expected_partitions: list[str] = Field(min_length=1, max_length=1000)
    max_age_seconds: float = Field(gt=0)
    grace_seconds: float = Field(default=0, ge=0)
    expected_version: int = Field(default=0, ge=0, strict=True)


class MaterializationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    event_id: str = Field(min_length=1, max_length=200)
    partition: str = Field(min_length=1, max_length=200)
    source_watermark: datetime
    completed_at: datetime
    row_count: int = Field(ge=0, strict=True)


class WebhookInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    target_url: str = Field(min_length=1, max_length=500)
    events: list[Literal["opened", "resolved"]] = Field(
        default_factory=lambda: ["opened", "resolved"], min_length=1, max_length=2
    )
    signing_secret: str = Field(min_length=8, max_length=200)


def current_time() -> datetime:
    return datetime.now(timezone.utc)


def invoke_domain(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except NotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ConflictError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


def require_role(principal: Principal, roles: set[str]):
    if not isinstance(principal, Principal) or not principal.roles.intersection(roles):
        raise HTTPException(403, "This action requires an authorized role")


def evaluation_payload(evaluation):
    return {**asdict(evaluation), "healthy": evaluation.healthy, "coverage": evaluation.coverage,
            "stale_count": sum(p.status == "stale" for p in evaluation.partitions),
            "missing_count": sum(p.status == "missing" for p in evaluation.partitions)}


def create_router(
    store: FreshnessStore,
    authenticate: Callable,
    clock: Callable[[], datetime] = current_time,
    webhook_sender: WebhookSender = default_http_sender,
) -> APIRouter:
    """Mount with a real session dependency; there is no anonymous fallback."""
    router = APIRouter(prefix="/api", tags=["feature-freshness"])

    @router.get("/features")
    def features(principal: Principal = Depends(authenticate)):
        require_role(principal, {"viewer", "operator", "admin"})
        return {"features": store.policies()}

    @router.put("/features/{feature_set}")
    def save_policy(feature_set: str, body: PolicyInput, principal: Principal = Depends(authenticate)):
        require_role(principal, {"operator", "admin"})
        policy = invoke_domain(FreshnessPolicy, feature_set, tuple(body.expected_partitions), body.max_age_seconds, body.grace_seconds)
        version = invoke_domain(store.save_policy, policy, principal.subject, clock(), body.expected_version)
        return {"feature_set": feature_set, "version": version}

    @router.post("/features/{feature_set}/materializations", status_code=201)
    def ingest(feature_set: str, body: MaterializationInput, principal: Principal = Depends(authenticate)):
        require_role(principal, {"operator", "admin"})
        event = invoke_domain(Materialization, body.event_id, feature_set, body.partition, body.source_watermark, body.completed_at, body.row_count)
        created = invoke_domain(store.record_materialization, event, principal.subject, clock())
        return {"event_id": body.event_id, "created": created}

    @router.post("/features/{feature_set}/materializations/batch", status_code=201)
    def ingest_batch(feature_set: str, items: list[MaterializationInput], principal: Principal = Depends(authenticate)):
        require_role(principal, {"operator", "admin"})
        if not items:
            raise HTTPException(422, "Batch must contain at least one materialization")
        if len(items) > 500:
            raise HTTPException(422, "Batch size exceeds limit of 500 items")
        events = [
            invoke_domain(Materialization, item.event_id, feature_set, item.partition, item.source_watermark, item.completed_at, item.row_count)
            for item in items
        ]
        created, replayed = invoke_domain(store.record_batch, events, principal.subject, clock())
        return {"total": len(items), "created": created, "replayed": replayed, "event_ids": [m.event_id for m in items]}

    @router.get("/features/{feature_set}/materializations")
    def list_materializations(
        feature_set: str,
        partition: str | None = None,
        limit: int = Query(default=50, ge=1, le=500),
        principal: Principal = Depends(authenticate),
    ):
        require_role(principal, {"viewer", "operator", "admin"})
        rows = invoke_domain(store.materializations, feature_set, partition, limit)
        return {"materializations": rows}

    @router.get("/features/{feature_set}/webhooks")
    def list_webhooks(feature_set: str, principal: Principal = Depends(authenticate)):
        require_role(principal, {"viewer", "operator", "admin"})
        return {"webhooks": invoke_domain(store.webhooks, feature_set)}

    @router.post("/features/{feature_set}/webhooks", status_code=201)
    def register_webhook(feature_set: str, body: WebhookInput, principal: Principal = Depends(authenticate)):
        require_role(principal, {"operator", "admin"})
        return invoke_domain(
            store.register_webhook,
            feature_set,
            body.target_url,
            tuple(body.events),
            body.signing_secret,
            principal.subject,
            clock(),
        )

    @router.delete("/features/{feature_set}/webhooks/{webhook_id}")
    def delete_webhook(feature_set: str, webhook_id: str, principal: Principal = Depends(authenticate)):
        require_role(principal, {"operator", "admin"})
        invoke_domain(store.delete_webhook, feature_set, webhook_id, principal.subject, clock())
        return {"deleted": True, "webhook_id": webhook_id}

    @router.get("/features/{feature_set}/webhooks/deliveries")
    def list_webhook_deliveries(
        feature_set: str,
        limit: int = Query(default=50, ge=1, le=500),
        after: int = Query(default=0, ge=0),
        principal: Principal = Depends(authenticate),
    ):
        require_role(principal, {"viewer", "operator", "admin"})
        return {"deliveries": invoke_domain(store.webhook_deliveries, feature_set, limit, after)}
    @router.post("/features/{feature_set}/webhooks/deliveries/{delivery_id}/retry")
    def retry_webhook_delivery(
        feature_set: str,
        delivery_id: int,
        principal: Principal = Depends(authenticate),
    ):
        require_role(principal, {"operator", "admin"})
        return invoke_domain(
            store.retry_webhook_delivery,
            feature_set,
            delivery_id,
            principal.subject,
            clock(),
            webhook_sender,
        )

    @router.get("/features/{feature_set}/export")
    def export_snapshot(feature_set: str, principal: Principal = Depends(authenticate)):
        require_role(principal, {"viewer", "operator", "admin"})
        policy_info = invoke_domain(store.policy_by_name, feature_set)
        evaluation = invoke_domain(store.snapshot, feature_set, clock())
        incidents = invoke_domain(store.incidents, feature_set)
        return {
            "feature_set": feature_set,
            "exported_at": clock().isoformat(),
            "policy": policy_info,
            "health": evaluation_payload(evaluation),
            "incidents": [asdict(i) for i in incidents],
        }

    @router.get("/features/{feature_set}/health")
    def health(feature_set: str, principal: Principal = Depends(authenticate)):
        require_role(principal, {"viewer", "operator", "admin"})
        return evaluation_payload(invoke_domain(store.snapshot, feature_set, clock()))

    @router.post("/features/{feature_set}/evaluate")
    def run_evaluation(feature_set: str, principal: Principal = Depends(authenticate)):
        require_role(principal, {"operator", "admin"})
        evaluation, incidents, transitions = invoke_domain(store.evaluate, feature_set, principal.subject, clock(), webhook_sender)
        return {"evaluation": evaluation_payload(evaluation), "incidents": [asdict(i) for i in incidents], "transitions": [asdict(t) for t in transitions]}

    @router.get("/features/{feature_set}/incidents")
    def incidents(feature_set: str, active_only: bool = True, principal: Principal = Depends(authenticate)):
        require_role(principal, {"viewer", "operator", "admin"})
        records = invoke_domain(store.incidents, feature_set)
        return {"incidents": [asdict(i) for i in records if not active_only or i.resolved_at is None]}

    @router.get("/features/{feature_set}/timeline")
    def timeline(feature_set: str, after: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=1000), principal: Principal = Depends(authenticate)):
        require_role(principal, {"viewer", "operator", "admin"})
        rows = store.timeline(feature_set, after, limit)
        return {"events": rows, "next_cursor": rows[-1]["sequence"] if rows else after}

    @router.get("/features/{feature_set}/audit")
    def audit(feature_set: str, after: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=1000), principal: Principal = Depends(authenticate)):
        require_role(principal, {"admin"})
        return {"events": store.audit(feature_set, after, limit)}
    @router.get("/features/{feature_set}/sla")
    def sla_compliance(
        feature_set: str,
        window_start: str = Query(..., description="Window start (ISO 8601, inclusive)"),
        window_end: str = Query(..., description="Window end (ISO 8601, exclusive)"),
        principal: Principal = Depends(authenticate),
    ):
        require_role(principal, {"viewer", "operator", "admin"})
        try:
            # Normalize timezone format to avoid URL + being decoded as space by parse_qs
            # Convert Z or +00:00/-00:00 to Z suffix for safe query parameter transmission
            def _parse_ts(raw: str) -> datetime:
                normalized = raw.replace("Z", "+00:00")
                if "+00:00" in normalized or "-00:00" in normalized:
                    # Strip trailing +HH:MM or -HH:MM (6 chars) and use Z
                    base = normalized[:-6]
                    normalized = base + "Z"
                return datetime.fromisoformat(normalized)
            ws = _parse_ts(window_start)
            we = _parse_ts(window_end)
        except ValueError as e:
            raise HTTPException(422, f"Invalid timestamp format: {e}") from e
        # Get policy for expected partitions
        policy_info = invoke_domain(store.policy_by_name, feature_set)
        expected_partitions = tuple(policy_info["expected_partitions"])
        # Get all timeline events
        timeline_rows = store.timeline_all(feature_set)
        timeline_events = [
            IncidentTransition(
                r["incident_id"],
                r["action"],
                datetime.fromisoformat(r["occurred_at"]),
                r["feature_set"],
                r["partition_name"],
                r["condition"],
            )
            for r in timeline_rows
        ]
        report = invoke_domain(compute_sla_compliance, timeline_events, ws, we, expected_partitions)
        # Convert to serializable format (use Z suffix for ISO 8601 compliance)
        ws = report.window_start.isoformat().replace("+00:00", "Z")
        we = report.window_end.isoformat().replace("+00:00", "Z")
        return {
            "feature_set": report.feature_set,
            "window_start": ws,
            "window_end": we,
            "overall_compliance_ratio": report.overall_compliance_ratio,
            "partitions": [
                {
                    "partition": p.partition,
                    "total_breach_seconds": p.total_breach_seconds,
                    "window_seconds": p.window_seconds,
                    "compliance_ratio": p.compliance_ratio,
                    "incident_count": p.incident_count,
                }
                for p in report.partitions
            ],
        }

    return router
