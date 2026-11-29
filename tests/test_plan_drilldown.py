from decimal import Decimal

from django.urls import reverse

from aa_industry_planner.models import AdjustedPrice, InventorySource, ManualStock, SystemCostIndex
from aa_industry_planner.services.costs import Estimate
from aa_industry_planner.services.jobs import allocate_job
from aa_industry_planner.services.planning import create_plan, refresh_plan

from .conftest import add_recipe
from .test_services import make_job


def test_full_drilldown_recalculates_stock_covered_and_finished_steps_with_fees(
    user, other_user, client, source, types, facility, assigned_facility
):
    add_recipe(types, 1, {2: 1, 3: 1})
    add_recipe(types, 2, {4: 2})
    add_recipe(types, 3, {5: 8})
    add_recipe(types, 4, {5: 4})
    facility.facility_tax = Decimal(".02")
    facility.save(update_fields=["facility_tax"])
    index = SystemCostIndex.objects.create(
        solar_system=assigned_facility.solar_system,
        activity="manufacturing",
        cost_index=Decimal(".1"),
    )
    for tid, amount in {2: 200, 3: 300, 4: 100, 5: 100}.items():
        AdjustedPrice.objects.create(type_id=tid, adjusted_price=amount)
    plan = create_plan(user, 1, 1, default_me=0)
    job = make_job(
        user, source, blueprint_type_id=102, product_type_id=2, runs=1, status="delivered", cost=25
    )
    allocate_job(user, job.pk, plan.steps.get(item_type_id=2).pk)
    stock = InventorySource.objects.create(user=user, kind="manual", name="Components on hand")
    for tid in (2, 3):
        ManualStock.objects.create(
            source=stock, item_type=types[tid], facility=assigned_facility, quantity=1
        )
    refreshed, _ = refresh_plan(user, plan.pk)

    plan_url = reverse("aa_industry_planner:plan", args=[plan.pk])
    url = reverse("aa_industry_planner:plan_drilldown", args=[plan.pk])
    client.force_login(other_user)
    assert client.get(url).status_code == 404
    client.force_login(user)
    plan_page = client.get(plan_url)
    assert url.encode() in plan_page.content and b"Undo last refresh" not in plan_page.content
    assert [row.item_type_id for row in plan_page.context["steps"]] == [1]

    response = client.get(url)
    assert response.status_code == 200
    drilldown = response.context["drilldown"]
    rows = {row["id"]: row for row in drilldown["steps"]}
    assert {tid: row["state_label"] for tid, row in rows.items()} == {
        4: "Covered",
        2: "Completed",
        3: "Covered",
        1: "To produce",
    }
    assert rows[2]["completed"] == 1 and rows[2]["pending"] == 0
    assert rows[2]["estimated_fee"] == 32 and rows[2]["recorded_fee"] == Estimate(25)
    assert rows[2]["inputs"][0]["step"] == rows[4]["position"]
    assert rows[4]["runs"] == 2 and rows[4]["estimated_fee"] == 128
    assert drilldown["completed"] == drilldown["outstanding"] == 1 and drilldown["covered"] == 2
    assert drilldown["planned_jobs"] == 4 and drilldown["planned_runs"] == 5
    assert drilldown["estimated_fee"] == Estimate(368)
    assert drilldown["ccp_fee"] == Estimate(322)
    assert drilldown["owner_fee"] == Estimate(46)
    assert drilldown["recorded_fee"] == Estimate(25)
    assert b"368 ISK" in response.content and b"Earlier calculation" in response.content

    # Estimates recalculate when opened, while paid fees and the saved plan stay separate.
    index.cost_index = Decimal(".2")
    index.save(update_fields=["cost_index"])
    updated = client.get(url).context["drilldown"]
    assert updated["estimated_fee"] == Estimate(598) and updated["recorded_fee"] == Estimate(25)
    plan.refresh_from_db()
    assert plan.snapshot == refreshed.snapshot and plan.refreshed_at == refreshed.refreshed_at

    ManualStock.objects.filter(source=stock).delete()
    parent_job = make_job(user, source, job_id=456, runs=1, cost=90)
    allocate_job(user, parent_job.pk, plan.steps.get(item_type_id=1).pk)
    refresh_plan(user, plan.pk)
    started = client.get(url).context["drilldown"]
    assert started["completed"] == 1 and started["covered"] == 2
    assert started["steps"][-1]["state_label"] == "In jobs"
    assert started["steps"][-1]["pending"] == 0
    assert started["recorded_fee"] == Estimate(115)


def test_drilldown_respects_purchase_choices_and_represents_unavailable_fees(user, client, types):
    add_recipe(types, 1, {2: 2})
    add_recipe(types, 2, {5: 3})
    plan = create_plan(user, 1, 1, use_inventory=False)
    client.force_login(user)
    purchase = reverse("aa_industry_planner:set_plan_purchase", args=[plan.pk, 2])
    assert client.post(purchase, {"action": "buy"}).status_code == 302
    drilldown = client.get(reverse("aa_industry_planner:plan_drilldown", args=[plan.pk])).context[
        "drilldown"
    ]
    (step,) = drilldown["steps"]
    assert step["id"] == 1
    assert step["inputs"] == [dict(id="2", name="Component A", quantity=2, step=None)]
    assert drilldown["estimated_fee"] == Estimate(None, 1)
    assert drilldown["recorded_fee"] == Estimate(0)
