"""Location-aware readiness from inventory and linked jobs."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from aa_industry_planner.engine import material_quantity


def remaining_materials(step):
    materials = {int(t): amount for t, amount in step.details.get("materials", {}).items()}
    completed = getattr(step, "completed_quantity", 0)
    recipe = step.details.get("recipe") or {}
    if not completed or not recipe.get("materials"):
        return materials
    needed = max(0, step.output_quantity - completed - step.ongoing_quantity)
    runs = (needed + recipe["output"] - 1) // recipe["output"]
    cap = max(step.details.get("batches") or [step.runs])
    batches = [cap] * (runs // cap) + ([runs % cap] if runs % cap else [])
    context = step.details.get("context") or {}
    efficiency = Decimal(context.get("material_multiplier", "1"))
    if step.activity == "manufacturing":
        efficiency *= 1 - Decimal(context.get("me", 0)) / 100
    return {
        int(t): sum(material_quantity(base, batch, efficiency) for batch in batches)
        for t, base in recipe["materials"].items()
    }


@dataclass
class JobInputs:
    awaiting_delivery: dict[int, Counter] = field(default_factory=lambda: defaultdict(Counter))
    delivered: dict[int, Counter] = field(default_factory=lambda: defaultdict(Counter))
    running: dict[int, Counter] = field(default_factory=lambda: defaultdict(Counter))


@dataclass
class InputReservation:
    stock: dict[int, Counter] = field(default_factory=lambda: defaultdict(Counter))
    job_output: Counter = field(default_factory=Counter)
    needs_haul: bool = False
    needs_delivery: bool = False


def job_inputs_for_plan(steps, asset_dates, location_ids, target_demand):
    inputs = JobInputs()
    for step in steps:
        # Set aside output requested as a target before offering it to downstream steps.
        target = target_demand.get(step.item_type_id, 0)
        for allocation in sorted(step.allocations.all(), key=lambda a: not a.job.finished):
            job = allocation.job
            if not allocation.quantity or job.source_id not in asset_dates:
                continue
            asset_source_id = job.corporation_asset_source_id or job.source_id
            asset_date = asset_dates.get(asset_source_id)
            if job.status == "ready":
                supply = inputs.awaiting_delivery
            elif job.status in {"active", "paused"}:
                supply = inputs.running
            elif (
                job.status == "delivered"
                and job.completed_date
                and asset_source_id in asset_dates
                and (asset_date is None or asset_date < job.completed_date)
            ):
                supply = inputs.delivered
            else:
                continue
            reserved = min(target, allocation.quantity)
            target -= reserved
            if job.facility_id in location_ids and allocation.quantity > reserved:
                supply[step.item_type_id][job.facility_id] += allocation.quantity - reserved
    return inputs


def reserve_inputs(materials, destination, locations, stock, job_inputs, *, include_running=False):
    """Reserve a whole set of inputs and report which ones need delivery or hauling."""
    locations = sorted(set(locations), key=lambda loc: (loc != destination, loc))
    supplies = (stock, job_inputs.delivered, job_inputs.awaiting_delivery)
    pools = [(loc, supply) for loc in locations for supply in supplies]
    if include_running:
        pools.extend((loc, job_inputs.running) for loc in locations)
    if any(
        sum(supply.get(tid, {}).get(loc, 0) for loc, supply in pools) < amount
        for tid, amount in materials.items()
    ):
        return None

    reservation = InputReservation()
    for tid, amount in materials.items():
        for loc, supply in pools:
            piles = supply.get(tid, {})
            used = min(amount, piles.get(loc, 0))
            if not used:
                continue
            piles[loc] -= used
            amount -= used
            if supply is stock:
                reservation.stock[tid][loc] += used
            else:
                reservation.job_output[tid] += used
            reservation.needs_delivery |= supply is job_inputs.awaiting_delivery
            reservation.needs_haul |= loc != destination
            if not amount:
                break
    return reservation


def annotate_steps(
    steps, stock, checked=(), available_services=None, *, job_inputs=None, materials_by_step=None
):
    """Set readiness and return its reservations, removing used quantities from job inputs."""
    available = {int(t): dict(piles) for t, piles in stock.items()}
    job_inputs = job_inputs or JobInputs()
    reservations = {}
    shortages = []
    for step in steps:
        context = step.details.get("context") or {}
        destination = context.get("structure_id")
        service_available = available_services is None or step.service_id in available_services
        step.needs_haul = False
        step.checked = step.item_type_id in checked
        if step.progress == 100:
            step.state, step.state_label = "complete", "Completed"
        elif step.ongoing_quantity:
            step.state, step.state_label = "active", "Job active"
        else:
            step.state, step.state_label = "blocked", "Missing inputs"
            if not destination or not service_available:
                continue
            materials = (
                remaining_materials(step)
                if materials_by_step is None
                else materials_by_step.get(step.item_type_id)
            )
            if materials is None:
                continue
            locations = context.get("stock_location_ids", ())
            reservation = reserve_inputs(materials, destination, locations, available, job_inputs)
            if reservation is None:
                shortages.append((step, materials, destination, locations))
                continue
            step.state, step.state_label = "ready", "Ready to craft"
            reservations[step.item_type_id] = reservation
            step.needs_haul = reservation.needs_haul
            if reservation.needs_delivery:
                step.state_label += " · deliver inputs"

    # Reserve materials for steps that can start first, then share running output once.
    if job_inputs.running:
        for step, materials, destination, locations in shortages:
            reservation = reserve_inputs(
                materials, destination, locations, available, job_inputs, include_running=True
            )
            if reservation is not None:
                reservations[step.item_type_id] = reservation
                step.state, step.state_label = "waiting", "Waiting for jobs"
    return reservations


def multibuy_line(row):
    name = str(row["name"]).replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return f"{name} {int(row['missing'])}"


def multibuy_text(inputs):
    """EVE Multibuy accepts an item name and an ungrouped integer per line."""
    return "\n".join(
        multibuy_line(row)
        for row in sorted(inputs, key=lambda r: r["name"].casefold())
        if row["missing"] > 0
    )
