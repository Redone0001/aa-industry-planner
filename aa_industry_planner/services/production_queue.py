"""Next batches and material shortages across a user's saved production plans."""

from collections import Counter, defaultdict
from operator import itemgetter

from eve_sde.models import ItemType

from aa_industry_planner.engine import (
    StockScope,
    allocate_location_stock,
    locate_stock_elsewhere,
    stock_requirement,
)
from aa_industry_planner.models import Facility, FacilityService

from .inventory import planning_stock
from .locations import InventoryLocations
from .readiness import job_inputs_for_plan, multibuy_line
from .scheduling import (
    remaining_work,
    saved_targets,
    stock_consumption_since,
    target_inventory,
    target_production,
)

STOCK, DELIVERED, AWAITING_DELIVERY = range(3)


class BatchReservations:
    """Reserve whole batches, with the option to reroute their shared stock."""

    def __init__(self, stock):
        self.piles = defaultdict(Counter)
        self.remaining = defaultdict(Counter)
        self.requests = defaultdict(list)
        self.add_supply(stock, STOCK)

    def add_supply(self, supply, kind, plan_id=None):
        for tid, locations in supply.items():
            for location, amount in locations.items():
                if amount:
                    key = (location, kind, plan_id)
                    self.piles[tid][key] += amount
                    self.remaining[tid][key] += amount

    def reserve(self, inputs, scope, plan_id):
        batch = {}
        updates = {}
        for tid, amount in inputs.items():
            locations = sorted(
                (
                    key
                    for key in self.piles[tid]
                    if key[0] in scope.location_ids and key[2] in (None, plan_id)
                ),
                key=lambda key: (key[0] != scope.destination_id, key),
            )
            row = batch[tid] = dict(stock_requirement(amount, scope), location_ids=locations)
            outstanding, allocated = amount, {}
            for key in locations:
                used = min(outstanding, self.remaining[tid][key])
                if used:
                    allocated[key] = used
                    outstanding -= used
                if not outstanding:
                    break
            if not outstanding:
                updates[tid] = [(row, allocated)]
                continue

            # Reassign stock already reserved by flexible batches when a new batch
            # can only draw from one of those piles.
            requests = [*self.requests[tid], row]
            required = sum(request["quantity"] for request in requests)
            if required > sum(self.piles[tid].values()):
                return None
            trial = [dict(request, allocations={}, from_stock=0) for request in requests]
            covered = allocate_location_stock(trial, self.piles[tid], physical_location=itemgetter(0))
            if covered != required:
                return None
            updates[tid] = [
                (request, match["allocations"]) for request, match in zip(requests, trial, strict=True)
            ]

        # Only commit the changes once every material for the batch is covered.
        for tid, changes in updates.items():
            for request, allocated in changes:
                self.remaining[tid].update(request["allocations"])
                self.remaining[tid].subtract(allocated)
                request["allocations"] = allocated
            self.requests[tid].append(batch[tid])
        return batch

    def next_batch(self, work, scope, plan_id):
        for runs in work.batches:
            inputs = work.inputs_for_batch(runs)
            if (match := self.reserve(inputs, scope, plan_id)) is not None:
                return runs, inputs, match
        return None

    def remaining_stock(self):
        return {
            tid: {loc: amount for (loc, kind, _), amount in piles.items() if kind == STOCK}
            for tid, piles in self.remaining.items()
        }


def production_queue(user, plans):
    locations = InventoryLocations(user)
    location_ids = set(locations.all_ids)
    inventory = planning_stock(user, locations.transfer_names)
    stock = inventory.by_location
    asset_dates = inventory.asset_dates
    services = set(
        FacilityService.objects.filter(
            online=True,
            facility__in=Facility.visible_to(user),
        ).values_list("pk", flat=True)
    )
    names, requirements = {}, defaultdict(list)
    ready, waiting, running, delivery = [], [], [], []

    def require(tid, amount, scope, production):
        if amount > 0:
            requirements[tid].append(dict(stock_requirement(amount, scope), plan=production))

    for production in plans:
        snapshot = production.snapshot
        nodes = snapshot.get("nodes", {})
        names.update({int(tid): node["name"] for tid, node in nodes.items() if node.get("name")})
        for target in saved_targets(snapshot):
            tid = target["type_id"]
            node = nodes.get(str(tid), {})
            direct = target_inventory(node)
            scope = (
                StockScope(
                    tuple(location_ids.intersection(direct["location_ids"])),
                    direct["destination_id"],
                )
                if direct
                else locations.item_scope(tid)
            )
            amount = direct["from_stock"] if direct else node.get("from_stock", 0)
            require(tid, amount if node.get("runs") else target["quantity"], scope, production)

    # A batch cannot start with units that already fulfil another requested output.
    for tid, rows in requirements.items():
        piles = stock.get(tid, {})
        allocate_location_stock(rows, piles)
        pending = []
        for row in rows:
            for loc, amount in row["allocations"].items():
                piles[loc] -= amount
            outstanding = row["quantity"] - row["from_stock"]
            if outstanding:
                pending.append(dict(row, quantity=outstanding, from_stock=0, allocations={}))
        requirements[tid] = pending

    reservations = BatchReservations(stock)
    pending_steps = []
    for production in plans:
        steps = [step for step in production.steps.all() if not step.historical]
        target_demand = target_production(production.snapshot)
        job_inputs = job_inputs_for_plan(steps, asset_dates, location_ids, target_demand)
        reservations.add_supply(job_inputs.delivered, DELIVERED, production.pk)
        reservations.add_supply(job_inputs.awaiting_delivery, AWAITING_DELIVERY, production.pk)
        work, _ = remaining_work(
            steps,
            target_demand=target_demand,
            include_external=True,
            stock_consumption=stock_consumption_since(steps, production.calculated_at),
        )
        for step_work in sorted(work.values(), key=lambda row: row.step.position):
            step = step_work.step
            context = step.details.get("context") or {}
            scope = StockScope(
                tuple(location_ids.intersection(context.get("stock_location_ids", ()))),
                context.get("structure_id"),
                step.activity,
            )
            label = dict(plan=production, step=step, facility=context.get("facility"))
            jobs = [allocation.job for allocation in step.allocations.all() if allocation.quantity]
            if delivery_jobs := [job for job in jobs if job.status == "ready"]:
                delivery.append(dict(label, jobs=delivery_jobs))
            if running_jobs := [job for job in jobs if job.status in {"active", "paused"}]:
                running.append(dict(label, jobs=running_jobs))
            if not step_work.batches:
                continue

            batch = None
            if not scope.destination_id or step.service_id not in services:
                waiting.append(
                    dict(
                        label,
                        reason="Assign an available production facility and refresh the plan.",
                    )
                )
            elif (batch := reservations.next_batch(step_work, scope, production.pk)) is None:
                waiting.append(
                    dict(label, reason="Waiting for inputs at production or storage locations.")
                )
            pending_steps.append((label, step_work, scope, batch, work.keys()))

    for label, step_work, scope, batch, produced in pending_steps:
        batch_inputs, batch_stock = {}, Counter()
        if batch is not None:
            runs, batch_inputs, match = batch
            transfers = needs_delivery = False
            for tid, row in match.items():
                for (location, kind, _), amount in row["allocations"].items():
                    transfers |= location != scope.destination_id
                    needs_delivery |= kind == AWAITING_DELIVERY
                    if kind == STOCK:
                        batch_stock[tid] += amount
            ready.append(dict(label, runs=runs, transfers=transfers, needs_delivery=needs_delivery))
        for tid, amount in step_work.remaining_inputs().items():
            amount -= batch_inputs.get(tid, 0)
            # Intermediate output that this plan will make does not need purchasing.
            if tid in produced:
                amount = min(amount, step_work.stock[tid] - batch_stock[tid])
            require(tid, amount, scope, label["plan"])

    shortages = []
    stock = reservations.remaining_stock()
    for tid, rows in requirements.items():
        piles = stock.get(tid, {})
        allocate_location_stock(rows, piles)
        # Consume eligible stock across all rows before proposing any transfers.
        movable = [row for row in rows if row["location_ids"]]
        if piles and any(row["quantity"] > row["from_stock"] for row in movable):
            locate_stock_elsewhere(movable, piles)
        by_plan = {}
        transfers = Counter()
        for row in rows:
            uncovered = row["quantity"] - row["from_stock"]
            if not uncovered:
                continue
            elsewhere = row.get("elsewhere", {})
            move = sum(elsewhere.values())
            plan = row["plan"]
            allocation = by_plan.setdefault(plan.pk, dict(plan=plan, buy=0, move=0))
            allocation["buy"] += uncovered - move
            allocation["move"] += move
            transfers.update(elsewhere)
        if by_plan:
            shortages.append(
                dict(
                    type_id=tid,
                    missing=sum(row["buy"] for row in by_plan.values()),
                    move=sum(transfers.values()),
                    transfers=transfers,
                    plans=list(by_plan.values()),
                )
            )

    names.update(
        ItemType.objects.filter(
            pk__in={row["type_id"] for row in shortages} - names.keys()
        ).values_list("pk", "name")
    )
    for row in shortages:
        row["name"] = names.get(row["type_id"], str(row["type_id"]))
        row["multibuy_line"] = multibuy_line(row)
        row["transfers"] = [
            (locations.transfer_names[loc], amount) for loc, amount in row["transfers"].items()
        ]
    shortages.sort(key=lambda row: row["name"].casefold())
    return dict(
        ready=ready, waiting=waiting, running=running, delivery=delivery, shortages=shortages
    )
