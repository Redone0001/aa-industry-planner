"""Readable tree metadata and a layered dependency graph from a saved plan."""

from collections import Counter, defaultdict, deque

from django.utils.dateparse import parse_datetime

from aa_industry_planner.engine import (
    StockScope,
    allocate_location_stock,
    locate_stock_elsewhere,
    stock_requirement,
)

from .costs import installation_fee_recipients
from .scheduling import (
    remaining_work,
    saved_targets,
    stock_consumption_since,
    target_production,
)

NODE_WIDTH = 240
NODE_HEIGHT = 136
ROW_GAP = 26
COLUMN_GAP = 92
PADDING = 32


def plan_progress(steps):
    """Count steps in the current production calculation."""
    states = Counter(step.state for step in steps)
    total = len(steps)
    completed, in_jobs = states["complete"], states["active"]
    return dict(total=total, completed=completed, in_jobs=in_jobs, waiting=total - completed - in_jobs)


def retained_step_status(snapshot, item_type_id):
    key = str(item_type_id)
    node = snapshot.get("nodes", {}).get(key, {})
    if node.get("from_stock") and not node.get("missing"):
        return "stock", "In stock"
    if key in snapshot.get("purchase_choices", {}):
        return "purchase", "Planned purchase"
    if node.get("missing"):
        return "buy", "Buy / import"
    if snapshot.get("before_purchases", {}).get(key, {}).get("runs"):
        return "covered", "Covered by purchase"
    return "covered", "No longer needed"


def fee_presentation(details):
    context = details.get("context") or {}
    cost = details.get("cost_details") or {}
    ccp_fee, owner_fee = installation_fee_recipients(details)

    def date(value):
        try:
            return parse_datetime(value) if value else None
        except (TypeError, ValueError):
            return None

    return dict(
        breakdown=cost,
        ccp_fee=ccp_fee,
        owner_fee=owner_fee,
        index_retrieved_at=date(context.get("index_retrieved_at")),
        index_source_modified_at=date(context.get("index_source_modified_at")),
        index_cache_expires_at=date(context.get("index_cache_expires_at")),
        index_sample_at=date(context.get("index_recorded_at")),
        prices_retrieved_at=date(cost.get("prices_retrieved_at")),
        prices_source_modified_at=date(cost.get("prices_source_modified_at")),
        prices_cache_expires_at=date(cost.get("prices_cache_expires_at")),
    )


def visible_stock_details(details, transfer_names):
    return dict(
        details,
        stock_elsewhere=[
            dict(pile, name=transfer_names[pile["location_id"]])
            for pile in details.get("stock_elsewhere", [])
            if pile["location_id"] in transfer_names
        ],
    )


def remaining_piles(piles, quantity, used=0):
    remaining = []
    for pile in piles:
        deducted = min(used, pile["quantity"])
        used -= deducted
        amount = min(quantity, pile["quantity"] - deducted)
        if amount:
            remaining.append(dict(pile, quantity=amount))
            quantity -= amount
    return remaining


def remaining_inventory(
    node, demand, stock_consumption, *, stock=None, stock_names=None, live_requirements=None
):
    if not demand:
        return
    requirements = (
        node.get("inventory_requirements", []) if live_requirements is None else live_requirements
    )
    if not requirements:
        # Older plans saved one pooled stock allocation per item.
        demand = {None: sum(demand.values())}
        stock_consumption = {None: sum(stock_consumption.values())}
        requirements = [dict(consumer_id=None, from_stock=node["from_stock"])]
        stock = None
    if stock is not None:
        # Reallocate what is on hand across all unstarted consumers of this material.
        stock = {loc: amount for loc, amount in stock.items() if loc in stock_names}
        requirements = [
            dict(
                row,
                quantity=demand[row["consumer_id"]],
                location_ids=list(stock_names.keys() & set(row["location_ids"])),
                from_stock=0,
                allocations={},
                elsewhere={},
            )
            for row in requirements
            if row["consumer_id"] in demand
        ]
        allocate_location_stock(requirements, stock)
        locate_stock_elsewhere(requirements, stock)
        names = visible = stock_names
        stock_consumption = {}
    else:
        names = {pile["location_id"]: pile["name"] for pile in node.get("stock_locations", [])}
        visible = {pile["location_id"]: pile["name"] for pile in node.get("stock_elsewhere", [])}
    for row in requirements:
        consumer = row["consumer_id"]
        future = demand.get(consumer, 0)
        if not future:
            continue
        # Installed jobs can have used the stock saved for this consumer.
        used = stock_consumption.get(consumer, 0)
        stock = min(future, max(0, row["from_stock"] - used))
        destination = row.get("destination_id")
        allocations = [
            dict(
                location_id=loc,
                name=names[loc],
                quantity=amount,
                transfer=bool(destination and loc != destination),
            )
            for loc, amount in sorted(
                ((int(key), amount) for key, amount in row.get("allocations", {}).items()),
                key=lambda pile: (pile[0] != destination, pile[0]),
            )
            if loc in names
        ]
        elsewhere = [
            dict(location_id=loc, name=visible[loc], quantity=amount)
            for key, amount in row.get("elsewhere", {}).items()
            if (loc := int(key)) in visible
        ]
        yield consumer, dict(
            type_id=node["type_id"],
            name=node["name"],
            required=future,
            from_stock=stock,
            missing=future - stock,
            allocations=remaining_piles(allocations, stock, used),
            stock_elsewhere=remaining_piles(elsewhere, future - stock),
        )


def plan_materials(
    snapshot,
    steps,
    calculated_at,
    *,
    buy_stock=None,
    stock_names=None,
    live_intermediates=False,
    live_locations=None,
):
    """Project the saved plan onto the work that still needs to start."""
    consumed = stock_consumption_since(steps, calculated_at)
    work, _ = remaining_work(
        steps,
        target_demand=target_production(snapshot),
        include_external=True,
        stock_consumption=consumed,
    )
    demand, step_inputs = defaultdict(dict), defaultdict(list)
    stock_consumption = defaultdict(dict)
    for consumer, materials in consumed.items():
        for item, amount in materials.items():
            stock_consumption[item][consumer] = amount
    targets = saved_targets(snapshot)
    for target in targets:
        demand[target["type_id"]][None] = target["quantity"]
    materials = {
        tid: {str(item): amount for item, amount in row.remaining_inputs().items() if amount}
        for tid, row in work.items()
    }
    for consumer, inputs in materials.items():
        for item, amount in inputs.items():
            demand[int(item)][consumer] = amount

    scopes = {}
    if live_locations is not None:
        live_locations.prime_items(target["type_id"] for target in targets)
        scopes = {
            tid: live_locations.scope_at(
                row.step.activity, (row.step.details.get("context") or {}).get("structure_id")
            )
            for tid, row in work.items()
        }

    remaining = {}
    for key, node in snapshot.get("nodes", {}).items():
        tid = int(key)
        stock = (
            buy_stock.get(tid, {})
            if buy_stock is not None and (live_intermediates or not node["runs"])
            else None
        )
        live_requirements = (
            [
                stock_requirement(
                    amount,
                    live_locations.item_scope(tid) if consumer is None else scopes[consumer],
                    consumer,
                )
                for consumer, amount in demand[tid].items()
            ]
            if stock is not None and live_locations is not None
            else None
        )
        rows = list(
            remaining_inventory(
                node,
                demand[tid],
                stock_consumption[tid],
                stock=stock,
                stock_names=stock_names,
                live_requirements=live_requirements,
            )
        )
        for consumer, row in rows:
            if consumer is not None:
                step_inputs[consumer].append(row)
        required = sum(demand[tid].values())
        stock = sum(row["from_stock"] for _, row in rows)
        pending = work.get(tid)
        remaining[key] = dict(
            node,
            required=required,
            from_stock=stock,
            missing=required - stock,
            stock_locations=[pile for _, row in rows for pile in row["allocations"]],
            stock_elsewhere=[pile for _, row in rows for pile in row["stock_elsewhere"]],
            materials=materials.get(tid, {}),
            pending_runs=pending.pending_runs if pending else node.get("runs", 0),
            pending_output=(
                pending.pending_runs * pending.output_per_run if pending else node.get("output", 0)
            ),
        )
    return remaining, step_inputs, consumed


def step_inventory(
    steps, remaining, stock, location_names, allowed_locations, reservations, job_inputs
):
    """Show total holdings and allocate coverage once across the remaining steps."""
    inputs = defaultdict(list)
    uncovered = defaultdict(list)
    for step in steps:
        tid = step.item_type_id
        context = step.details.get("context") or {}
        destination = context.get("structure_id")
        eligible = allowed_locations.keys() & set(context.get("stock_location_ids", ()))
        scope = StockScope(tuple(eligible), destination)
        reservation = reservations.get(tid)
        for material, amount in remaining.get(str(tid), {}).get("materials", {}).items():
            item_id = int(material)
            piles = stock.get(item_id, {})
            row = dict(
                type_id=item_id,
                name=remaining.get(material, {}).get("name"),
                required=amount,
                in_stock=sum(piles.values()),
                at_production=piles.get(destination, 0),
                job_output=reservation.job_output.get(item_id, 0) if reservation else 0,
                missing=0,
                stock_elsewhere=[
                    dict(name=location_names[loc], quantity=quantity)
                    for loc, quantity in sorted(
                        piles.items(),
                        key=lambda pile: (location_names[pile[0]].casefold(), pile[0]),
                    )
                    if loc != destination and quantity > 0
                ],
            )
            inputs[tid].append(row)
            if reservation is None:
                uncovered[item_id].append((row, stock_requirement(amount, scope)))

    committed = defaultdict(Counter)
    for reservation in reservations.values():
        for item_id, piles in reservation.stock.items():
            committed[item_id].update(piles)
    for item_id, pairs in uncovered.items():
        requirements = [requirement for _, requirement in pairs]
        available = Counter(stock.get(item_id, {})) - committed[item_id]
        allocate_location_stock(requirements, available)
        job_supply = Counter(job_inputs.delivered.get(item_id, {}))
        job_supply.update(job_inputs.awaiting_delivery.get(item_id, {}))
        job_supply.update(job_inputs.running.get(item_id, {}))
        job_requirements = [
            dict(req, quantity=req["quantity"] - req["from_stock"], from_stock=0, allocations={})
            for req in requirements
        ]
        allocate_location_stock(job_requirements, job_supply)
        for (row, req), job_req in zip(pairs, job_requirements, strict=True):
            row["job_output"] = job_req["from_stock"]
            req["quantity"] -= row["job_output"]
        # Match transfers against the demand still uncovered by local inputs or jobs.
        locate_stock_elsewhere(requirements, available)
        for row, requirement in pairs:
            row["missing"] = (
                requirement["quantity"]
                - requirement["from_stock"]
                - sum(requirement["elsewhere"].values())
            )
    return inputs


def plan_buy_inputs(remaining, checked, choices):
    return sorted(
        (
            dict(
                node,
                checked=int(tid) in checked,
                planned_purchase=tid in choices,
            )
            for tid, node in remaining.items()
            if node["required"] and not node["runs"]
        ),
        key=lambda row: row["name"].casefold(),
    )


def plan_views(snapshot, steps, checked=(), *, remaining=None):
    raw = snapshot.get("nodes", {})
    if remaining is None:
        remaining = raw
    baseline = snapshot.get("before_purchases", {})
    purchases = snapshot.get("purchase_choices", {})
    roots = [int(row["type_id"]) for row in snapshot.get("targets", [])] or [
        int(snapshot["product_id"])
    ]
    intermediate_roots = [int(row["type_id"]) for row in snapshot.get("intermediate_targets", [])]
    outputs = [*roots, *intermediate_roots]
    output_ids = set(outputs)
    nodes = {}
    for key in raw | baseline:
        tid = int(key)
        saved = raw.get(key, {})
        row = remaining.get(key, {})
        original = baseline.get(key, {})
        required = row.get("required", 0)
        covered_quantity = max(0, original.get("required", 0) - saved.get("required", 0))
        if tid not in output_ids and not (required or covered_quantity):
            continue
        context = row.get("context") or {}
        recipe = row.get("recipe") or {}
        step = steps.get(tid, {})
        kind = (
            recipe.get("activity") if row.get("runs") else "buy" if row.get("missing") else "stock"
        )
        elsewhere = row.get("stock_elsewhere", [])
        state = step.get(
            "state",
            "stock"
            if kind == "stock"
            else "buy"
            if kind == "buy"
            else "complete"
            if step.get("progress") == 100
            else "blocked",
        )
        if not required and covered_quantity:
            kind = original.get("activity") or "buy"
            state = "covered"
        elif kind == "buy":
            state = "purchase" if key in purchases else "elsewhere" if elsewhere else "buy"
        nodes[tid] = {
            "id": tid,
            "name": row.get("name") or original.get("name") or str(tid),
            "required": required,
            "stock": row.get("from_stock", 0),
            "stock_locations": row.get("stock_locations", []),
            "stock_elsewhere": elsewhere,
            "elsewhere_quantity": sum(allocation["quantity"] for allocation in elsewhere),
            "covered_quantity": covered_quantity,
            "covered_step": bool(original.get("runs") and not row.get("runs") and covered_quantity),
            "removed_runs": max(0, original.get("runs", 0) - row.get("runs", 0)),
            "missing": row.get("missing", 0),
            "output": row.get("pending_output", row.get("output", 0)),
            "kind": kind,
            "kind_label": {
                "manufacturing": "Manufacture",
                "reaction": "Reaction",
                "buy": "Buy / import",
                "stock": "From stock",
            }.get(kind, "Produce"),
            "facility": context.get("facility", ""),
            "system": context.get("system", ""),
            "seconds": row.get("estimated_seconds", 0),
            "runs": row.get("pending_runs", row.get("runs", 0)),
            "step": step.get("position"),
            "progress": step.get("progress", 0),
            "ongoing": step.get("ongoing", 0),
            "ongoing_quantity": step.get("ongoing_quantity", 0),
            "state": state,
            "state_label": {
                "stock": "In stock",
                "complete": "Completed",
                "ready": step.get("state_label", "Ready to craft"),
                "active": "Job active",
                "buy": "Buy / import",
                "blocked": "Missing inputs",
                "waiting": "Waiting for jobs",
                "elsewhere": "Stock in wrong location",
                "purchase": "Planned purchase",
                "covered": "Covered by purchase",
            }[state],
            "checked": tid in checked,
            "me": context.get("me", 0),
            "te": context.get("te", 0),
            "width": NODE_WIDTH,
            "height": NODE_HEIGHT,
        }
    edges, children, parents = [], defaultdict(list), defaultdict(list)
    active_inputs = set()
    connected = output_ids.copy()
    pending = outputs.copy()
    for tid in pending:
        row = remaining.get(str(tid), {})
        saved = raw.get(str(tid), {})
        materials = row.get("materials", {})
        original = baseline.get(str(tid), {}).get("materials", {})
        if saved.get("runs") and not nodes[tid]["runs"]:
            original = {}  # All jobs that could use these inputs have already started.
        for child in original | materials:
            amount = materials.get(child, 0)
            covered = max(0, original.get(child, 0) - saved.get("materials", {}).get(child, 0))
            child = int(child)
            if child in nodes and (amount or covered):
                if child not in connected:
                    connected.add(child)
                    pending.append(child)
                edge = {"source": tid, "target": child, "quantity": amount}
                if covered:
                    edge["covered_quantity"] = covered
                edges.append(edge)
                children[tid].append((child, edge))
                parents[child].append(tid)
                if amount:
                    active_inputs.add(child)
    nodes = {tid: node for tid, node in nodes.items() if tid in connected}
    independent_intermediates = set(intermediate_roots) - active_inputs
    roots.extend(tid for tid in intermediate_roots if tid in independent_intermediates)
    indegree = {tid: len(parents[tid]) for tid in nodes}
    queue = deque(tid for tid in nodes if not indegree[tid])
    depth = dict.fromkeys(nodes, 0)
    while queue:
        tid = queue.popleft()
        for child, _ in children[tid]:
            depth[child] = max(depth[child], depth[tid] + 1)
            indegree[child] -= 1
            if not indegree[child]:
                queue.append(child)
    columns = defaultdict(list)
    for tid in nodes:
        columns[depth[tid]].append(tid)
    # Keep adjacent layers in a similar order to reduce crossing connections.
    rank = {}
    for level in sorted(columns):
        column = columns[level]
        if level:
            column.sort(
                key=lambda tid: (
                    sum(rank.get(p, 0.5) for p in parents[tid]) / max(1, len(parents[tid])),
                    nodes[tid]["name"].casefold(),
                )
            )
        for index, tid in enumerate(column):
            rank[tid] = (index + 0.5) / len(column)
    height = (
        max((len(c) for c in columns.values()), default=1) * (NODE_HEIGHT + ROW_GAP)
        - ROW_GAP
        + 2 * PADDING
    )
    width = (max(columns, default=0) + 1) * (NODE_WIDTH + COLUMN_GAP) - COLUMN_GAP + 2 * PADDING
    for level, column in columns.items():
        column_height = len(column) * (NODE_HEIGHT + ROW_GAP) - ROW_GAP
        for index, tid in enumerate(column):
            nodes[tid].update(
                x=PADDING + level * (NODE_WIDTH + COLUMN_GAP),
                y=(height - column_height) / 2 + index * (NODE_HEIGHT + ROW_GAP),
                depth=level,
                shared=len(parents[tid]) + (tid in output_ids) > 1,
            )
    seen = set()

    def branch(tid, edge=None, level=0):
        reference = tid in seen or (
            edge is not None
            and not edge["quantity"]
            and (tid in active_inputs or tid in independent_intermediates)
        )
        if not reference:
            seen.add(tid)
        return {
            "item": nodes[tid],
            "reference": reference,
            "edge_quantity": edge["quantity"] if edge else None,
            "edge_covered": edge.get("covered_quantity", 0) if edge else 0,
            "depth": level,
            "children": []
            if reference
            else [
                branch(child, child_edge, level + 1)
                for child, child_edge in sorted(
                    children[tid], key=lambda pair: not pair[1]["quantity"]
                )
            ],
        }

    tree = branch(roots[0])
    tree["additional_targets"] = [branch(tid) for tid in roots[1:]]
    graph = {
        "root": roots[0],
        "roots": roots,
        "nodes": list(nodes.values()),
        "edges": edges,
        "width": width,
        "height": height,
    }
    return tree, graph
