"""Cost the full production chain using one frozen set of prices and charges."""

from collections import Counter
from decimal import Context, Decimal, localcontext
from fractions import Fraction

from .costs import saved_market_prices
from .drilldown import full_production

PRICE_LABELS = {
    "buy": "Jita buy",
    "sell": "Jita sell",
    "split": "Jita split",
    "manual": "Manual",
}


def audit_basis(user, production):
    chain, legacy = full_production(user, production)
    snapshot = production.snapshot
    targets = snapshot.get("targets")
    if targets is None:
        targets = [{"type_id": item.pk, "quantity": amount} for item, amount in production.targets]
    return {
        "plan_name": production.name or production.item_type.name,
        "calculated_at": production.calculated_at.isoformat(),
        "legacy_estimate": legacy,
        "chain": {
            "order": chain["order"],
            "nodes": {
                tid: {
                    key: node[key]
                    for key in (
                        "name",
                        "missing",
                        "runs",
                        "output",
                        "materials",
                        "estimated_job_cost",
                    )
                    if key in node
                }
                for tid, node in chain["nodes"].items()
            },
        },
        "quotes": snapshot.get("market_prices", {}),
        "targets": {str(row["type_id"]): row["quantity"] for row in targets},
    }


def consumption(nodes):
    quantities = Counter()
    for node in nodes.values():
        if node["runs"]:
            quantities.update(node["materials"])
    return quantities


def complete_sum(values):
    values = list(values)
    return None if None in values else sum(values, Fraction(0))


def extended_price(unit, quantity):
    return unit * quantity if unit is not None else None


def earnings(cost, revenue):
    profit = revenue - cost if cost is not None and revenue is not None else None
    return {
        "cost": cost,
        "revenue": revenue,
        "profit": profit,
        "margin": profit / revenue if profit is not None and revenue else None,
    }


def price_for(choice, quotes):
    mode, amount = choice
    return Fraction(amount) if mode == "manual" else quotes[mode]


def _decimal_results(value):
    if isinstance(value, Fraction):
        return Decimal(value.numerator) / Decimal(value.denominator)
    if isinstance(value, dict):
        return {key: _decimal_results(entry) for key, entry in value.items()}
    if isinstance(value, list):
        return [_decimal_results(entry) for entry in value]
    return value


def audit_production_fees(result):
    """Allocate the installation fees in a calculated or saved report."""
    items = {row["id"]: row for row in result["items"]}
    remaining = {tid: row["quantity"] for tid, row in items.items()}
    unit_fees = {}
    for tid, row in items.items():
        installation = row["installation"]
        known = Fraction(installation or 0)
        missing = row["made"] and installation is None
        for line in row["inputs"]:
            child, quantity = line["id"], line["quantity"]
            remaining[child] -= quantity
            # A selected price replaces the input's rolled-up production cost.
            if not items[child]["price_mode"]:
                unit_fee, incomplete = unit_fees[child]
                known += unit_fee * quantity
                missing |= incomplete
        unit_fees[tid] = (known / row["quantity"], missing)

    def fees_for(tid, quantity):
        unit_fee, missing = unit_fees[tid]
        return unit_fee * quantity, missing

    def display(amount, missing):
        return {"value": None if missing and not amount else amount, "missing": missing}

    # Unconsumed units cover the final outputs and any extra intermediate stock.
    plan_fees = [fees_for(tid, quantity) for tid, quantity in remaining.items() if quantity]
    with localcontext(Context(prec=64)):
        return {
            "plan": _decimal_results(
                display(
                    sum(amount for amount, _ in plan_fees), any(missing for _, missing in plan_fees)
                )
            ),
            "outputs": [
                (row, _decimal_results(display(*fees_for(row["id"], row["quantity"]))))
                for row in result["outputs"]
            ],
        }


def calculate_audit(basis, adjustments):
    chain = basis["chain"]
    nodes = chain["nodes"]
    targets = basis["targets"]
    consumed = consumption(nodes)
    markets = saved_market_prices(basis["quotes"])
    charges = Counter()
    for fee in adjustments["charges"]:
        charges[fee["item"]] += Fraction(fee["amount"])

    rows = {}
    for tid in map(str, chain["order"]):
        node = nodes[tid]
        quantity = node["missing"]
        if not quantity:
            continue
        made = bool(node["runs"])
        extra = Fraction(charges[tid])
        quotes = {
            side: Fraction(prices[tid]) if tid in prices else None
            for side, prices in markets.items()
        }
        spread = complete_sum(quotes.values())
        quotes["split"] = spread / 2 if spread is not None else None
        price_choice = adjustments["prices"].get(tid)
        input_price = None
        if not made or price_choice:
            input_price = price_for(price_choice or ("sell", None), quotes)
        inputs = (
            [
                {
                    "id": child,
                    "name": rows[child]["name"],
                    "quantity": amount,
                    "unit": rows[child]["input_unit"],
                    "total": extended_price(rows[child]["input_unit"], amount),
                }
                for child, amount in node.get("materials", {}).items()
            ]
            if made
            else []
        )
        installation = node.get("estimated_job_cost")
        installation = Fraction(installation) if installation is not None else None
        if made:
            inputs_cost = complete_sum(line["total"] for line in inputs)
            cost = complete_sum([inputs_cost, installation, extra])
        else:
            inputs_cost = extended_price(input_price, quantity)
            cost = complete_sum([inputs_cost, extra])
        unit_cost = cost / quantity if cost is not None else None
        input_unit = (
            complete_sum([input_price, extra / quantity]) if made and price_choice else unit_cost
        )
        rows[tid] = {
            "id": tid,
            "name": node["name"],
            "made": made,
            "quantity": quantity,
            "output": node["output"] if made else quantity,
            "inputs": inputs,
            "inputs_cost": inputs_cost,
            "installation": installation,
            "extra": extra,
            "input_value_has_extra": bool(extra) and (not made or bool(price_choice)),
            "cost": cost,
            "unit_cost": unit_cost,
            "input_unit": input_unit,
            "input_priced": not made or bool(consumed[tid]),
            "price_mode": price_choice[0] if price_choice else "",
            "manual_price": price_choice[1] if price_choice else "",
            "price_label": PRICE_LABELS[price_choice[0]]
            if price_choice
            else ("Build cost" if made else "Jita sell"),
            "quotes": quotes,
        }

    outputs = []
    for tid, quantity in targets.items():
        row = rows[tid]
        mode, amount = adjustments["sales"].get(tid, ("", None))
        sale_unit = price_for((mode or "buy", amount), row["quotes"])
        cost = extended_price(row["unit_cost"], quantity)
        outputs.append(
            {
                "id": tid,
                "name": row["name"],
                "quantity": quantity,
                "unit_cost": row["unit_cost"],
                "sale_unit": sale_unit,
                "price_mode": mode,
                "manual_price": amount,
                "price_label": PRICE_LABELS[mode or "buy"],
                "quotes": row["quotes"],
                **earnings(cost, extended_price(sale_unit, quantity)),
            }
        )

    # An intermediate minimum can create extra stock beyond target and consumer demand.
    retained = [
        extended_price(row["unit_cost"], row["quantity"] - consumed[tid] - targets.get(tid, 0))
        for tid, row in rows.items()
        if row["quantity"] > consumed[tid] + targets.get(tid, 0)
    ]
    retained_cost = complete_sum(retained)
    plan_extra = Fraction(charges[""])
    plan_cost = complete_sum([*(row["cost"] for row in outputs), retained_cost, plan_extra])
    revenue = complete_sum(row["revenue"] for row in outputs)
    result = {
        "totals": earnings(plan_cost, revenue),
        "retained_cost": retained_cost,
        "has_retained": bool(retained),
        "plan_extra": plan_extra,
        "outputs": outputs,
        "items": list(rows.values()),
        "charges": [
            dict(fee, item_name=nodes[fee["item"]]["name"] if fee["item"] else "Whole plan")
            for fee in adjustments["charges"]
        ],
    }
    # Keep shared allocations exact through the roll-up, then format the record in decimal ISK.
    with localcontext(Context(prec=64)):
        return _decimal_results(result)
