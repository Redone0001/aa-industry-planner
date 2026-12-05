from collections import Counter, defaultdict
from dataclasses import dataclass

from django.db.models import Count
from django.db.models.functions import Coalesce

from aa_industry_planner.models import (
    Asset,
    IndustryJob,
    InventorySource,
    JobAllocation,
    ManualStock,
)
from aa_industry_planner.providers import missing_scopes

from .locations import is_station_id


def authorized_sources(user):
    """Recheck local AA ownership and permissions on reads, not only at connection time."""
    from allianceauth.authentication.models import CharacterOwnership

    sources = (
        InventorySource.objects.filter(user=user, enabled=True)
        .select_related("token")
        .prefetch_related("token__scopes")
    )
    owned = {
        o.character.character_id: (o.owner_hash, o.character.corporation_id)
        for o in CharacterOwnership.objects.filter(user=user).select_related("character")
    }
    allowed = []
    for source in sources:
        if source.kind == "manual":
            allowed.append(source.pk)
            continue
        token = source.token
        if not token or token.user_id != user.pk or token.character_id not in owned:
            continue
        owner_hash, corporation_id = owned[token.character_id]
        if owner_hash != token.character_owner_hash or missing_scopes(token, source.kind):
            continue
        if source.kind == "corporation":
            if (
                not user.has_perm("aa_industry_planner.use_corporation_data")
                or corporation_id != source.owner_id
            ):
                continue
        elif token.character_id != source.owner_id:
            continue
        allowed.append(source.pk)
    return InventorySource.objects.filter(pk__in=allowed)


def asset_snapshot_dates(sources):
    return dict(sources.values_list("pk", Coalesce("assets_modified_at", "last_assets_sync")))


def assets_at_locations(sources, known_locations, *, include_stations=False):
    """Resolve imported items through their containers and corporation offices."""
    if not known_locations and not include_stations:
        return
    rows = list(
        Asset.objects.filter(source__in=sources).values(
            "source_id",
            "item_id",
            "type_id",
            "quantity",
            "location_id",
            "location_flag",
            "is_blueprint_copy",
        )
    )
    parents = {(r["source_id"], r["item_id"]): r["location_id"] for r in rows}
    # Asset Safety Wrap (SDE type 60) can be inside a station hangar before recovery.
    safety = {
        (row["source_id"], row["item_id"])
        for row in rows
        if row["type_id"] == 60 or row["location_flag"] == "AssetSafety"
    }
    roots = {}

    def root(source_id, location_id):
        trail, seen = [], set()
        current = location_id
        while True:
            key = (source_id, current)
            if key in safety:
                current = None
                break
            if current in known_locations or (include_stations and is_station_id(current)):
                break
            if key in roots:
                current = roots[key]
                break
            if key in seen or key not in parents:
                current = None
                break
            seen.add(key)
            trail.append(key)
            current = parents[key]
        for key in trail:
            roots[key] = current
        return current

    for row in rows:
        if (row["source_id"], row["item_id"]) in safety:
            continue
        location = root(row["source_id"], row["location_id"])
        # OfficeFolder entries locate corp hangars; they are not consumable items.
        if location is not None and row["location_flag"] != "OfficeFolder":
            yield row, location


def manual_stock_at_locations(sources, known_locations):
    return ManualStock.objects.filter(source__in=sources, facility__structure_id__in=known_locations)


def stock_at_locations(sources, known_locations, assets):
    if not known_locations:
        return {}
    totals = defaultdict(lambda: defaultdict(int))
    for row, location in assets:
        if location in known_locations and not row["is_blueprint_copy"]:
            totals[row["type_id"]][location] += row["quantity"]
    manual = manual_stock_at_locations(sources, known_locations)
    for row in manual.values("item_type_id", "facility__structure_id", "quantity"):
        totals[row["item_type_id"]][row["facility__structure_id"]] += row["quantity"]
    return {tid: dict(amounts) for tid, amounts in totals.items()}


@dataclass
class PlanningStock:
    by_location: dict
    imported: dict
    asset_dates: dict


def planning_stock(user, locations, *, job_sources=None, assets=None):
    """Build the shared inventory view, removing draws newer than an asset snapshot."""
    from .scheduling import job_materials

    if job_sources is None:
        job_sources = authorized_sources(user)
    asset_dates = asset_snapshot_dates(job_sources)
    sources = job_sources.filter(include_in_planning=True)
    if assets is None:
        assets = assets_at_locations(sources, locations)
    declared = defaultdict(Counter)
    for tid, location, timestamp, quantity in manual_stock_at_locations(
        sources, locations
    ).values_list("item_type_id", "facility__structure_id", "declared_at", "quantity"):
        declared[tid, location][timestamp] += quantity
    imported = defaultdict(Counter)
    for asset, location in assets:
        if location in locations and not asset["is_blueprint_copy"]:
            imported[asset["source_id"], location][asset["type_id"]] += asset["quantity"]

    installs = (
        JobAllocation.objects.filter(
            step__plan__user=user,
            job__source_id__in=asset_dates,
            job__status__in=["active", "paused", "ready", "delivered"],
            job__facility_id__in=locations,
        )
        .select_related("job", "step__plan")
        .defer("step__plan__snapshot", "step__plan__refresh_backup")
        .order_by("job__start_date", "job__job_id")
    )
    for allocation in installs:
        job, step = allocation.job, allocation.step
        source_id = job.corporation_asset_source_id or job.source_id
        asset_date = asset_dates.get(source_id)
        if job.blueprint_type_id != step.blueprint_type_id or (
            asset_date and job.start_date <= asset_date
        ):
            continue
        # With no ESI timestamp, use plan creation as the baseline for installed jobs.
        piles = (
            imported[source_id, job.facility_id]
            if job.start_date > (asset_date or step.plan.created_at)
            else Counter()
        )
        for tid, amount in job_materials(step, job.runs).items():
            used = min(amount, piles[tid])
            if used:
                piles[tid] -= used
            remaining = amount - used
            declared_piles = declared.get((tid, job.facility_id), {})
            dated_piles = sorted(
                declared_piles, key=lambda timestamp: timestamp or step.plan.calculated_at
            )
            for timestamp in dated_piles:
                if not remaining or (timestamp or step.plan.calculated_at) >= job.start_date:
                    break
                used = min(remaining, declared_piles[timestamp])
                declared_piles[timestamp] -= used
                remaining -= used

    stock = defaultdict(Counter)
    for (tid, location), amounts in declared.items():
        if quantity := sum(amounts.values()):
            stock[tid][location] += quantity
    for (_, location), piles in imported.items():
        for tid, quantity in piles.items():
            if quantity:
                stock[tid][location] += quantity
    return PlanningStock(stock, imported, asset_dates)


def inventory_by_location(user, locations=None, *, include_elsewhere=False):
    from .locations import InventoryLocations

    locations = locations or InventoryLocations(user)
    known_locations = locations.transfer_names if include_elsewhere else locations.names
    sources = authorized_sources(user).filter(include_in_planning=True)
    return stock_at_locations(
        sources, known_locations, assets_at_locations(sources, known_locations)
    )


def inventory_totals(user, locations=None, *, stock=None):
    from .locations import InventoryLocations

    locations = locations or InventoryLocations(user)
    if stock is None:
        stock = inventory_by_location(user, locations)
    totals = {}
    locations.prime_items(stock)
    for tid, amounts in stock.items():
        allowed = set(locations.item_scope(tid).location_ids)
        total = sum(quantity for loc, quantity in amounts.items() if loc in allowed)
        if total:
            totals[tid] = total
    return totals


def source_overview(user):
    """Connection counts are separate from manual stock and AA character ownership."""
    allowed = set(authorized_sources(user).values_list("pk", flat=True))
    sources = list(
        InventorySource.objects.filter(user=user)
        .select_related("token")
        .prefetch_related("token__scopes")
        .order_by("kind", "name")
    )
    job_counts = dict(
        IndustryJob.objects.filter(user=user)
        .values("source_id")
        .annotate(total=Count("pk"))
        .values_list("source_id", "total")
    )
    for source in sources:
        source.missing_scopes = missing_scopes(source.token, source.kind)
        source.connected = source.pk in allowed and source.kind != "manual"
        source.needs_reconnection = source.kind != "manual" and source.pk not in allowed
        source.imported_jobs = job_counts.get(source.pk, 0)
    return {
        "sources": sources,
        "connected_characters": sum(s.connected and s.kind == "character" for s in sources),
        "connected_corporations": sum(s.connected and s.kind == "corporation" for s in sources),
        "pending_syncs": sum(bool(s.last_error) and not s.sync_failed_at for s in sources),
        "failed_syncs": sum(bool(s.sync_failed_at) for s in sources),
    }
