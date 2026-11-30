from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from aa_industry_planner.models import (
    AdjustedPrice,
    Asset,
    Facility,
    IndustryJob,
    InventorySource,
    SystemCostIndex,
)
from aa_industry_planner.providers import ESI, missing_scopes, required_scopes

from .inventory import authorized_sources
from .jobs import reconcile_jobs, update_progress
from .notifications import notify_job_finished, remind_overdue_jobs

TERMINAL_JOB_STATUSES = {"delivered", "cancelled", "reverted"}


def is_current_job_report(job, status, reported_at):
    if job is None:
        return True
    previous = job.status_reported_at
    if previous and reported_at and reported_at < previous:
        return False
    if job.status == "ready" and status in {"active", "paused"}:
        return False
    if job.status in TERMINAL_JOB_STATUSES and job.status != status:
        return status in TERMINAL_JOB_STATUSES and bool(
            previous and reported_at and reported_at > previous
        )
    return True


def validate_source(source, api):
    if not source.user.is_active or not source.user.has_perm("aa_industry_planner.access_planner"):
        raise PermissionDenied("Planner access has been revoked.")
    if not authorized_sources(source.user).filter(pk=source.pk).exists():
        missing = missing_scopes(source.token, source.kind)
        if missing:
            raise PermissionDenied(
                f"Missing ESI permissions: {', '.join(missing)}. Reconnect this source."
            )
        raise PermissionDenied(
            "Character ownership, token or corporation access has changed. Reconnect this source."
        )
    from esi.models import Token

    token = (
        Token.objects.filter(pk=source.token_id, user=source.user)
        .require_scopes(required_scopes(source.kind))
        .require_valid()
        .first()
    )
    if not token:
        raise PermissionDenied("The source requires a valid token with the requested scopes.")
    # require_valid may rotate credentials on a different Token instance.
    source.token = token
    if source.kind == "corporation":
        character = api.character(source.token.character_id)
        if character["corporation_id"] != source.owner_id:
            raise PermissionDenied("The authorized character has left this corporation.")
        if "Director" not in api.roles(source.token).get("roles", []):
            raise PermissionDenied("Corporation asset access requires the Director role.")


def rehome_corporation_jobs(source):
    """Keep a shared job and its allocation when its character source goes away."""
    if source.kind == InventorySource.Kind.CHARACTER:
        IndustryJob.objects.filter(
            source=source,
            corporation_asset_source__in=authorized_sources(source.user).filter(
                kind=InventorySource.Kind.CORPORATION
            ),
        ).update(source_id=F("corporation_asset_source_id"))


@transaction.atomic
def disconnect_source(source):
    get_user_model().objects.select_for_update().get(pk=source.user_id)
    if current := InventorySource.objects.select_for_update().filter(pk=source.pk).first():
        rehome_corporation_jobs(current)
        current.delete()
        update_progress(source.user)


def sync_source(source, api=None):
    api = api or ESI()
    source._sync_stage = "authorization"
    validate_source(source, api)
    # Fetch every page of both datasets before replacing any stored asset snapshot.
    source._sync_stage = "fetching assets"
    assets = api.assets(source)
    metadata = getattr(api, "assets_metadata", None)
    assets_modified_at = metadata.get("source_modified_at") if isinstance(metadata, dict) else None
    source._sync_stage = "fetching jobs"
    jobs = api.jobs(source)
    metadata = getattr(api, "jobs_metadata", None)
    jobs_modified_at = metadata.get("source_modified_at") if isinstance(metadata, dict) else None
    timestamp = timezone.now()
    source._sync_stage = "saving assets and jobs"
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=source.user_id)
        if not InventorySource.objects.select_for_update().filter(
            pk=source.pk, enabled=True, token_id=source.token_id
        ).exists():
            return
        allowed = set(authorized_sources(source.user).values_list("pk", flat=True))
        if source.pk not in allowed:
            return
        Asset.objects.filter(source=source).delete()
        Asset.objects.bulk_create(
            [
                Asset(
                    source=source,
                    item_id=a["item_id"],
                    type_id=a["type_id"],
                    quantity=max(int(bool(a.get("is_blueprint_copy"))), a["quantity"]),
                    location_id=a["location_id"],
                    # The SDK represents omitted optional properties as None.
                    location_flag=a.get("location_flag") or "",
                    is_blueprint_copy=bool(a.get("is_blueprint_copy")),
                )
                for a in assets
            ],
            batch_size=1000,
        )
        for data in jobs:
            fields = {
                key: data.get(key)
                for key in [
                    "installer_id",
                    "activity_id",
                    "blueprint_type_id",
                    "product_type_id",
                    "facility_id",
                    "runs",
                    "successful_runs",
                    "status",
                    "cost",
                ]
            }
            fields.update(
                blueprint_item_id=data.get("blueprint_id"),
                start_date=parse_datetime(data["start_date"]),
                end_date=parse_datetime(data["end_date"]),
            )
            existing = (
                IndustryJob.objects.filter(user=source.user, job_id=data["job_id"])
                .select_related("source")
                .first()
            )
            if not is_current_job_report(existing, fields["status"], jobs_modified_at):
                fields = {}
            elif jobs_modified_at:
                fields["status_reported_at"] = jobs_modified_at
            if fields and (completed := data.get("completed_date")):
                fields["completed_date"] = parse_datetime(completed)
            if source.kind == InventorySource.Kind.CORPORATION:
                fields["corporation_asset_source"] = source
            # A personal endpoint and corporate endpoint can report the same job.
            fields["source"] = (
                existing.source
                if (
                    existing
                    and existing.source.kind == "character"
                    and existing.source_id in allowed
                    and source.kind == "corporation"
                )
                else source
            )
            job, _ = IndustryJob.objects.update_or_create(
                user=source.user, job_id=data["job_id"], defaults=fields
            )
            newly_finished = (existing and not existing.finished) or (
                not existing and source.last_jobs_sync and job.end_date >= source.last_jobs_sync
            )
            if job.finished and newly_finished:
                notify_job_finished(job)
        InventorySource.objects.filter(pk=source.pk).update(
            last_assets_sync=timestamp,
            assets_modified_at=assets_modified_at,
            last_jobs_sync=timestamp,
            last_error="",
            sync_error_since=None,
            sync_failed_at=None,
        )
    source._sync_stage = "checking job delivery reminders"
    remind_overdue_jobs(user=source.user, now=timestamp)
    source._sync_stage = "updating plan progress"
    reconcile_jobs(source.user)
    from .watches import evaluate_watches

    source._sync_stage = "evaluating inventory targets"
    evaluate_watches(source.user)
    from .capacity import evaluate_slot_warnings

    source._sync_stage = "checking job slot warnings"
    evaluate_slot_warnings(source.user)
    from aa_industry_planner.tasks import resolve_entity_names

    source._sync_stage = "queueing name lookup"
    resolve_entity_names.delay(source.user_id)


def refresh_indices(api=None, now=None):
    api, now = api or ESI(), now or timezone.now()
    systems = set(Facility.objects.filter(active=True).values_list("solar_system_id", flat=True))
    sample = now.replace(minute=0, second=0, microsecond=0)
    rows = api.indices() if systems else []
    metadata = getattr(api, "indices_metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    with transaction.atomic():
        for system in rows:
            if system["solar_system_id"] not in systems:
                continue
            for index in system["cost_indices"]:
                SystemCostIndex.objects.update_or_create(
                    solar_system_id=system["solar_system_id"],
                    activity=index["activity"],
                    recorded_at=sample,
                    defaults={
                        "cost_index": Decimal(str(index["cost_index"])),
                        "retrieved_at": now,
                        **metadata,
                    },
                )
        SystemCostIndex.objects.filter(recorded_at__lt=now - timezone.timedelta(days=90)).delete()


def refresh_prices(api=None):
    api = api or ESI()
    rows, now = api.prices(), timezone.now()
    metadata = getattr(api, "prices_metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    prices = [
        AdjustedPrice(
            type_id=row["type_id"],
            adjusted_price=Decimal(str(row["adjusted_price"]))
            if row.get("adjusted_price") is not None
            else None,
            updated_at=now,
            **metadata,
        )
        for row in rows
    ]
    options = {
        "update_conflicts": True,
        "update_fields": ["adjusted_price", "updated_at", "source_modified_at", "cache_expires_at"],
    }
    if connection.features.supports_update_conflicts_with_target:
        options["unique_fields"] = ["type_id"]
    with transaction.atomic():
        AdjustedPrice.objects.bulk_create(prices, batch_size=1000, **options)
        AdjustedPrice.objects.exclude(type_id__in=[row["type_id"] for row in rows]).delete()
