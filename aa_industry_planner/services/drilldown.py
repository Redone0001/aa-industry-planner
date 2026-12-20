"""Full build estimates and actual job progress for a saved production plan."""

from collections import Counter, defaultdict
from decimal import Decimal

from django.conf import settings
from django.utils.dateparse import parse_datetime

from aa_industry_planner.engine import PlanningError
from aa_industry_planner.models import Activity, JobAllocation

from .costs import (
    fee_estimate,
    installation_fee_recipients,
    market_value,
    purchase_quantities,
    saved_market_prices,
    total_cost,
)
from .inventory import authorized_sources
from .jobs import job_outputs
from .planning import calculate_targets, saved_blueprint_overrides
from .scheduling import remaining_work, stock_consumption_since, target_production


def full_production(user, production):
    """Read the stock-free estimate, with the original fallback for older plans."""
    saved = production.snapshot
    full = saved.get("full_production")
    legacy_estimate = full is None
    if legacy_estimate:
        _, calculated = calculate_targets(
            user,
            {item.pk: amount for item, amount in production.targets},
            use_inventory=False,
            default_me=production.default_material_efficiency,
            default_te=production.default_time_efficiency,
            blueprint_overrides=saved_blueprint_overrides(production),
            buy_item_ids=set(map(int, saved.get("purchase_choices", {}))),
            save_full_estimate=True,
            intermediate_quantities={
                int(tid): amount for tid, amount in saved.get("intermediate_quantities", {}).items()
            },
        )
        full = calculated["full_production"]
    if "error" in full:
        raise PlanningError(full["error"])
    return full, legacy_estimate


def plan_drilldown(user, production, steps):
    """Price the whole chain, then overlay the saved plan's current and historical work."""
    saved = production.snapshot
    quotes = saved.get("market_prices", {})
    markets = saved_market_prices(quotes)
    full, legacy_estimate = full_production(user, production)
    work, _ = remaining_work(
        steps,
        target_demand=target_production(saved),
        stock_consumption=stock_consumption_since(steps, production.calculated_at),
    )
    allocations = list(
        JobAllocation.objects.filter(
            step__plan=production,
            job__source__in=authorized_sources(user),
            job__status__in=["active", "paused", "ready", "delivered"],
        )
        .select_related("job", "step__item_type")
        .defer("step__details")
        .order_by("-job__start_date", "-job__job_id")
    )
    outputs = job_outputs([allocation.job for allocation in allocations])
    jobs_by_step = defaultdict(list)
    for allocation in allocations:
        allocation.actual_output = outputs[allocation.job_id] or allocation.quantity
        jobs_by_step[allocation.step.item_type_id].append(allocation)

    nodes = full["nodes"]
    order = [tid for tid in full["order"] if nodes[str(tid)]["runs"]]
    positions = {tid: number for number, tid in enumerate(order, 1)}
    rows = []
    for tid, position in positions.items():
        node = nodes[str(tid)]
        jobs = jobs_by_step.pop(tid, [])
        completed = sum(allocation.actual_output for allocation in jobs if allocation.job.finished)
        current = work.get(tid)
        pending = current.pending_runs if current else 0
        ongoing = current.ongoing if current else 0
        if ongoing:
            state, label = "active", "In jobs"
        elif pending:
            state, label = "blocked", "To produce"
        elif completed:
            state, label = "complete", "Completed"
        else:
            state, label = "stock", "Covered"
        ccp_fee, owner_fee = installation_fee_recipients(node)
        estimated_fee = node.get("estimated_job_cost")
        rows.append(
            dict(
                id=tid,
                position=position,
                name=node["name"],
                activity=Activity(node["recipe"]["activity"]).label,
                facility=node["context"]["facility"],
                output=node["output"],
                runs=node["runs"],
                batch_counts=Counter(node["batches"]).items(),
                batch_total=len(node["batches"]),
                remaining_batches=current.batches.items() if current else (),
                completed=completed,
                ongoing=ongoing,
                pending=pending * current.output_per_run if pending else 0,
                state=state,
                state_label=label,
                estimated_fee=Decimal(estimated_fee) if estimated_fee is not None else None,
                ccp_fee=ccp_fee,
                owner_fee=owner_fee,
                recorded_fee=fee_estimate([allocation.job.cost for allocation in jobs]),
                jobs=jobs,
                inputs=[
                    dict(
                        id=child,
                        name=nodes[child]["name"],
                        quantity=quantity,
                        step=positions.get(int(child)),
                        markets={
                            side: dict(
                                unit=prices.get(child),
                                total=prices[child] * quantity if child in prices else None,
                            )
                            for side, prices in markets.items()
                        },
                    )
                    for child, quantity in node["materials"].items()
                ],
                input_totals={
                    side: market_value(node["materials"], prices)
                    for side, prices in markets.items()
                },
            )
        )

    states = Counter(row["state"] for row in rows)
    fetched_at = quotes.get("fetched_at")
    estimated_fee = fee_estimate([row["estimated_fee"] for row in rows])
    # This is the stock-free chain, so only raw inputs and purchases need market pricing.
    purchases = purchase_quantities(nodes)
    build_cost = {}
    for side, prices in markets.items():
        materials = market_value(purchases, prices)
        build_cost[side] = dict(materials=materials, total=total_cost(materials, estimated_fee))
    return dict(
        steps=rows,
        legacy_estimate=legacy_estimate,
        completed=states["complete"],
        covered=states["stock"],
        outstanding=states["active"] + states["blocked"],
        planned_jobs=sum(row["batch_total"] for row in rows),
        planned_runs=sum(row["runs"] for row in rows),
        build_cost=build_cost,
        estimated_fee=estimated_fee,
        ccp_fee=fee_estimate([row["ccp_fee"] for row in rows]),
        owner_fee=fee_estimate([row["owner_fee"] for row in rows]),
        recorded_fee=fee_estimate([row.job.cost for row in allocations]),
        recorded_jobs=len(allocations),
        other_jobs=[job for jobs in jobs_by_step.values() for job in jobs],
        prices_fetched_at=parse_datetime(fetched_at) if fetched_at else None,
        price_refresh_failed=quotes.get("refresh_failed", False),
        janice_configured=bool(getattr(settings, "JANICE_API_KEY", "")),
        missing_material_prices=(
            any(cost["materials"].missing for cost in build_cost.values())
            or any(estimate.missing for row in rows for estimate in row["input_totals"].values())
        ),
    )
