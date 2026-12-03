"""Deterministic production DAG. No Django, network or database side effects."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from math import ceil

D = Decimal
MAX_PLAN_QUANTITY = 10**12


class PlanningError(ValueError):
    pass


@dataclass(frozen=True)
class Recipe:
    product_id: int
    blueprint_id: int
    activity: str
    output: int
    seconds: int
    materials: dict[int, int]
    max_runs: int = 100000


@dataclass(frozen=True)
class ProductionContext:
    service_id: int | None = None
    facility: str = "Unassigned"
    structure_id: int | None = None
    system: str = ""
    index: Decimal | None = None
    index_recorded_at: str | None = None
    index_retrieved_at: str | None = None
    index_source_modified_at: str | None = None
    index_cache_expires_at: str | None = None
    material_multiplier: Decimal = D(1)
    time_multiplier: Decimal = D(1)
    cost_multiplier: Decimal = D(1)
    facility_tax: Decimal = D("0.0025")
    scc_surcharge: Decimal = D("0.04")
    alpha_tax: Decimal = D(0)
    me: int = 0
    te: int = 0
    reaction_runs: int = 1
    reaction_hours: int | None = None
    bonus_source: str = "Unassigned facility"
    facility_fit: dict | None = None
    stock_location_ids: tuple[int, ...] = ()
    max_runs_per_job: int | None = None


@dataclass(frozen=True)
class StockScope:
    location_ids: tuple[int, ...] = ()
    destination_id: int | None = None
    activity: str = ""


def stock_requirement(quantity, scope, consumer_id=None):
    return dict(
        quantity=quantity,
        location_ids=list(scope.location_ids),
        destination_id=scope.destination_id,
        activity=scope.activity,
        consumer_id=consumer_id,
        from_stock=0,
        allocations={},
    )


def allocate_location_stock(requirements, available, *, physical_location=None):
    """Maximum stock coverage with shared storage capacities; each pile is used once."""
    locations = sorted(loc for loc, quantity in available.items() if quantity > 0)
    location_set = set(locations)
    sink = 1 + len(requirements) + len(locations)
    edges = [[] for _ in range(sink + 1)]

    def edge(start, end, capacity):
        forward = [end, capacity, len(edges[end])]
        backward = [start, 0, len(edges[start])]
        edges[start].append(forward)
        edges[end].append(backward)
        return forward

    location_nodes = {loc: 1 + len(requirements) + i for i, loc in enumerate(locations)}
    links = []
    for index, requirement in enumerate(requirements, 1):
        edge(0, index, requirement["quantity"])
        # Prefer stock already at the destination before drawing from storage.
        eligible = sorted(
            set(requirement["location_ids"]) & location_set,
            key=lambda loc: (
                (physical_location(loc) if physical_location else loc)
                != requirement["destination_id"],
                loc,
            ),
        )
        for loc in eligible:
            link = edge(index, location_nodes[loc], requirement["quantity"])
            links.append((requirement, loc, link))
    for loc, node in location_nodes.items():
        edge(node, sink, available[loc])
    while True:
        previous = {0: None}
        queue = deque([0])
        while queue and sink not in previous:
            start = queue.popleft()
            for index, (end, capacity, _) in enumerate(edges[start]):
                if capacity and end not in previous:
                    previous[end] = (start, index)
                    queue.append(end)
        if sink not in previous:
            break
        amount, end = None, sink
        while end:
            start, index = previous[end]
            amount = (
                edges[start][index][1] if amount is None else min(amount, edges[start][index][1])
            )
            end = start
        end = sink
        while end:
            start, index = previous[end]
            link = edges[start][index]
            link[1] -= amount
            edges[end][link[2]][1] += amount
            end = start
    for requirement, loc, link in links:
        allocated = requirement["quantity"] - link[1]
        if allocated:
            requirement["allocations"][loc] = allocated
            requirement["from_stock"] += allocated
    return sum(requirement["from_stock"] for requirement in requirements)


def locate_stock_elsewhere(requirements, stock):
    remaining = Counter(stock)
    for requirement in requirements:
        remaining.subtract(requirement["allocations"])
    outside = [
        stock_requirement(
            row["quantity"] - row["from_stock"],
            StockScope(tuple(remaining.keys() - set(row["location_ids"]))),
        )
        for row in requirements
    ]
    allocate_location_stock(outside, remaining)
    for row, match in zip(requirements, outside, strict=True):
        row["elsewhere"] = match["allocations"]


@dataclass
class Node:
    type_id: int
    required: int
    from_stock: int
    missing: int
    runs: int = 0
    output: int = 0
    batches: list[int] = field(default_factory=list)
    materials: dict[int, int] = field(default_factory=dict)
    recipe: Recipe | None = None
    context: ProductionContext | None = None
    estimated_job_cost: Decimal | None = None
    cost_details: dict | None = None
    estimated_seconds: int = 0
    warnings: list[str] = field(default_factory=list)
    inventory_requirements: list[dict] = field(default_factory=list)


@dataclass
class Result:
    nodes: dict[int, Node]
    order: list[int]  # Inputs first, final product last.


def material_quantity(base, runs, efficiency):
    # EVE rounds to two decimals before ceiling and requires at least one unit/run.
    adjusted = (D(base) * runs * efficiency).quantize(D("0.01"), rounding=ROUND_HALF_UP)
    return max(runs, int(adjusted.to_integral_value(rounding=ROUND_CEILING)))


def installation_cost(recipe, batches, ctx, prices):
    """Keep the estimate and its audit trail on the same calculation path."""
    materials = [
        dict(type_id=t, quantity=base, adjusted_price=prices[t], value=D(base) * prices[t])
        for t, base in recipe.materials.items()
    ]
    eiv = sum((m["value"] for m in materials), D(0))
    groups = []
    for runs, jobs in Counter(batches).items():
        value = eiv * runs
        system = (value * ctx.index * ctx.cost_multiplier).to_integral_value(rounding=ROUND_FLOOR)
        taxes = (value * (ctx.facility_tax + ctx.scc_surcharge + ctx.alpha_tax)).to_integral_value(
            rounding=ROUND_FLOOR
        )
        groups.append(
            dict(
                runs=runs,
                jobs=jobs,
                eiv=value,
                system_fee=system,
                tax_fee=taxes,
                total=system + taxes,
            )
        )
    total_eiv = eiv * sum(batches)
    system_fee = sum((g["system_fee"] * g["jobs"] for g in groups), D(0))
    tax_fee = sum((g["tax_fee"] * g["jobs"] for g in groups), D(0))
    return dict(
        materials=materials,
        eiv_per_run=eiv,
        eiv=total_eiv,
        batches=groups,
        system_fee=system_fee,
        tax_fee=tax_fee,
        total=system_fee + tax_fee,
        facility_tax=total_eiv * ctx.facility_tax,
        scc=total_eiv * ctx.scc_surcharge,
        alpha=total_eiv * ctx.alpha_tax,
    )


def plan(
    product_id,
    quantity,
    recipe_for,
    context_for,
    stock=None,
    buy=None,
    prices=None,
    *,
    stock_by_location=None,
    root_stock_scope=None,
):
    return plan_targets(
        {product_id: quantity},
        recipe_for,
        context_for,
        stock,
        buy,
        prices,
        stock_by_location=stock_by_location,
        target_scopes={product_id: root_stock_scope or StockScope()},
    )


def plan_targets(
    targets,
    recipe_for,
    context_for,
    stock=None,
    buy=None,
    prices=None,
    *,
    stock_by_location=None,
    target_scopes=None,
    intermediate_quantities=None,
):
    if not targets:
        raise PlanningError("Add at least one item to the plan.")
    intermediate_quantities = intermediate_quantities or {}
    if targets.keys() & intermediate_quantities.keys():
        raise PlanningError("Edit final output quantities in the final outputs section.")
    if any(not 0 < quantity <= MAX_PLAN_QUANTITY for quantity in targets.values()) or any(
        type(quantity) is not int or not 1 <= quantity <= MAX_PLAN_QUANTITY
        for quantity in intermediate_quantities.values()
    ):
        raise PlanningError(f"Quantity must be between 1 and {MAX_PLAN_QUANTITY:,}.")
    stock, buy, prices = stock or {}, set(buy or ()), prices or {}
    recipes, graph, visiting = {}, {}, set()

    def visit(type_id):
        if type_id in visiting:
            raise PlanningError(
                f"Recipe cycle detected at type {type_id}. Mark an item as buy/import."
            )
        if type_id in graph:
            return
        if len(graph) > 1500 or len(visiting) > 100:
            raise PlanningError("Production chain is too large.")
        visiting.add(type_id)
        recipe = None if type_id in buy else recipe_for(type_id)
        if recipe and (
            recipe.output <= 0
            or recipe.seconds <= 0
            or not recipe.materials
            or any(v <= 0 for v in recipe.materials.values())
        ):
            raise PlanningError(f"Incomplete recipe for type {type_id}. Refresh the SDE.")
        recipes[type_id] = recipe
        graph[type_id] = tuple(recipe.materials) if recipe else ()
        for child in graph[type_id]:
            visit(child)
        visiting.remove(type_id)

    for product_id in (*targets, *intermediate_quantities):
        visit(product_id)
    indegree = defaultdict(int)
    for children in graph.values():
        for child in children:
            indegree[child] += 1
    queue = deque(t for t in graph if not indegree[t])
    order = []
    while queue:
        type_id = queue.popleft()
        order.append(type_id)
        for child in graph[type_id]:
            indegree[child] -= 1
            if not indegree[child]:
                queue.append(child)

    demand, nodes = defaultdict(int, targets), {}
    requirements = defaultdict(list)
    target_scopes = target_scopes or {}
    if stock_by_location is not None:
        for product_id, quantity in targets.items():
            scope = target_scopes.get(product_id, StockScope())
            requirements[product_id].append(stock_requirement(quantity, scope))
    for type_id in order:
        required = demand[type_id]
        # Consumer demand is already known here, including demand from other overrides.
        extra = intermediate_quantities.get(type_id, 0) - required
        if extra > 0:
            required += extra
            if stock_by_location is not None:
                scope = target_scopes.get(type_id, StockScope())
                requirements[type_id].append(stock_requirement(extra, scope))
        allocated = (
            allocate_location_stock(requirements[type_id], stock_by_location.get(type_id, {}))
            if stock_by_location is not None
            else min(required, max(0, stock.get(type_id, 0)))
        )
        node = Node(type_id, required, allocated, required - allocated, recipe=recipes[type_id])
        if node.missing and stock_by_location and type_id in stock_by_location:
            locate_stock_elsewhere(requirements[type_id], stock_by_location[type_id])
        node.inventory_requirements = requirements[type_id]
        nodes[type_id] = node
        if not node.missing or not node.recipe:
            continue
        recipe = node.recipe
        ctx = node.context = context_for(type_id, recipe)
        node.runs = ceil(node.missing / recipe.output)
        per_run = D(recipe.seconds) * ctx.time_multiplier
        if recipe.activity == "manufacturing":
            per_run *= 1 - D(ctx.te) / 100
        if recipe.activity == "reaction":
            batch = (
                max(1, int(D(ctx.reaction_hours * 3600) / per_run))
                if ctx.reaction_hours
                else max(1, ctx.reaction_runs)
            )
        else:
            batch = ctx.max_runs_per_job or node.runs
        # Respect the SDE production limit and EVE's 30-day installation limit.
        limit = min(max(1, recipe.max_runs), max(1, int(D(30 * 86400) / per_run)))
        batch = min(batch, limit)
        if ceil(node.runs / batch) > 10000:
            raise PlanningError("This plan requires too many jobs. Reduce the requested quantity.")
        remaining = node.runs
        while remaining:
            size = min(remaining, batch)
            node.batches.append(size)
            remaining -= size
        node.output = node.runs * recipe.output
        efficiency = ctx.material_multiplier
        if recipe.activity == "manufacturing":
            efficiency *= 1 - D(ctx.me) / 100
        for material, base in recipe.materials.items():
            amount = sum(material_quantity(base, size, efficiency) for size in node.batches)
            node.materials[material] = amount
            demand[material] += amount
            if stock_by_location is not None:
                requirements[material].append(
                    stock_requirement(
                        amount,
                        StockScope(ctx.stock_location_ids, ctx.structure_id, recipe.activity),
                        type_id,
                    )
                )
        node.estimated_seconds = int(
            (per_run * node.runs).to_integral_value(rounding=ROUND_CEILING)
        )
        if ctx.service_id is None:
            node.warnings.append(
                "No facility assigned; duration and material estimates use neutral facility bonuses."
            )
        if ctx.index is None:
            node.warnings.append(
                "System cost index is unavailable; installation cost cannot be estimated."
            )
        missing_prices = [t for t in recipe.materials if t not in prices or prices[t] is None]
        if missing_prices:
            node.warnings.append(
                "Adjusted material prices are missing; installation cost cannot be estimated."
            )
        if ctx.index is not None and not missing_prices:
            node.cost_details = installation_cost(recipe, node.batches, ctx, prices)
            node.estimated_job_cost = node.cost_details["total"]
    return Result(nodes=nodes, order=list(reversed(order)))
