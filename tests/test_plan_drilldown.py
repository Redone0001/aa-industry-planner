from decimal import Decimal
from unittest.mock import patch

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
    assert drilldown["build_cost"]["buy"]["total"] == Estimate(368, 1)
    assert b">368</span>" in response.content and b"Earlier calculation" in response.content

    # Estimates stay on the saved calculation until refresh. Paid fees are read from jobs.
    index.cost_index = Decimal(".2")
    index.save(update_fields=["cost_index"])
    updated = client.get(url).context["drilldown"]
    assert updated["estimated_fee"] == Estimate(368) and updated["recorded_fee"] == Estimate(25)
    plan.refresh_from_db()
    assert plan.snapshot == refreshed.snapshot and plan.refreshed_at == refreshed.refreshed_at

    ManualStock.objects.filter(source=stock).delete()
    parent_job = make_job(user, source, job_id=456, runs=1, cost=90)
    allocate_job(user, parent_job.pk, plan.steps.get(item_type_id=1).pk)
    refresh_plan(user, plan.pk)
    started = client.get(url).context["drilldown"]
    assert started["estimated_fee"] == Estimate(598)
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
    plan.refresh_from_db()
    plan.snapshot["market_prices"] = {"prices": {"2": "7.25"}}
    plan.save(update_fields=["snapshot"])
    drilldown = client.get(reverse("aa_industry_planner:plan_drilldown", args=[plan.pk])).context[
        "drilldown"
    ]
    (step,) = drilldown["steps"]
    assert step["id"] == 1
    (material,) = step["inputs"]
    assert material["name"] == "Component A" and material["quantity"] == 2
    assert material["step"] is None
    assert material["markets"] == {
        "buy": {"unit": None, "total": None},
        "sell": {"unit": Decimal("7.25"), "total": Decimal("14.50")},
    }
    assert drilldown["estimated_fee"] == Estimate(None, 1)
    assert drilldown["recorded_fee"] == Estimate(0)
    assert drilldown["build_cost"]["buy"]["total"] == Estimate(None, 2)
    assert drilldown["build_cost"]["sell"]["total"] == Estimate(Decimal("14.50"), 1)


def test_drilldown_build_cost_counts_shared_production_once(
    user, client, types, facility, assigned_facility
):
    add_recipe(types, 1, {2: 1, 3: 1})
    add_recipe(types, 2, {4: 2})
    add_recipe(types, 3, {4: 1})
    add_recipe(types, 4, {5: 4}, quantity=2)
    facility.facility_tax = Decimal(".02")
    facility.save(update_fields=["facility_tax"])
    SystemCostIndex.objects.create(
        solar_system=assigned_facility.solar_system,
        activity="manufacturing",
        cost_index=Decimal(".1"),
    )
    for tid, amount in {2: 200, 3: 300, 4: 100, 5: 50}.items():
        AdjustedPrice.objects.create(type_id=tid, adjusted_price=amount)
    plan = create_plan(user, 1, 1, default_me=0)
    plan.snapshot["market_prices"] = {
        "buy_prices": {"2": "1000", "4": "900", "5": "60"},
        "sell_prices": {"2": "2000", "4": "950", "5": "85"},
    }
    plan.save(update_fields=["snapshot"])
    client.force_login(user)
    url = reverse("aa_industry_planner:plan_drilldown", args=[plan.pk])
    response = client.get(url)
    drilldown = response.context["drilldown"]
    shared = next(row for row in drilldown["steps"] if row["id"] == 4)
    assert shared["output"] == 4 and shared["estimated_fee"] == 64
    assert drilldown["estimated_fee"] == Estimate(192)
    assert drilldown["build_cost"] == {
        "buy": dict(materials=Estimate(480), total=Estimate(672)),
        "sell": dict(materials=Estimate(680), total=Estimate(872)),
    }
    summary = response.content.split(b"Full production estimate", 1)[1].split(b"</section>", 1)[0]
    assert b"Total build cost" in summary
    assert b">672</span>" in summary and b">872</span>" in summary
    assert b"Known subtotal" not in summary

    purchase = reverse("aa_industry_planner:set_plan_purchase", args=[plan.pk, 2])
    assert client.post(purchase, {"action": "buy"}).status_code == 302
    bought = client.get(url).context["drilldown"]
    assert bought["estimated_fee"] == Estimate(128)
    assert bought["build_cost"] == {
        "buy": dict(materials=Estimate(1240), total=Estimate(1368)),
        "sell": dict(materials=Estimate(2340), total=Estimate(2468)),
    }


def test_refresh_prices_materials_on_stock_covered_branches(
    user, client, types, assigned_facility, settings, django_capture_on_commit_callbacks
):
    settings.JANICE_API_KEY = "test-janice-key"
    add_recipe(types, 1, {2: 1})
    add_recipe(types, 2, {4: 1, 5: 3})
    stock = InventorySource.objects.create(user=user, kind="manual", name="Components on hand")
    ManualStock.objects.create(
        source=stock, item_type=types[2], facility=assigned_facility, quantity=1
    )
    plan = create_plan(user, 1, 1, default_me=0)
    assert plan.snapshot["nodes"]["2"]["runs"] == plan.snapshot["nodes"]["5"]["required"] == 0
    client.force_login(user)
    drilldown = reverse("aa_industry_planner:plan_drilldown", args=[plan.pk])
    refresh = reverse("aa_industry_planner:refresh_plan", args=[plan.pk])
    with patch("aa_industry_planner.services.costs.requests.post") as post:
        assert b"Some material prices are unavailable" in client.get(drilldown).content
        post.assert_not_called()
        post.return_value.status_code = 200
        post.return_value.json.return_value = [
            {"itemType": {"eid": 2}, "immediatePrices": {"buyPrice": 30, "sellPrice": 44}},
            {"itemType": {"eid": 4}, "immediatePrices": {"buyPrice": 4}},
            {"itemType": {"eid": 5}, "immediatePrices": {"buyPrice": "12.5", "sellPrice": "20.5"}},
        ]
        with django_capture_on_commit_callbacks(execute=True):
            assert client.post(refresh).status_code == 302
        assert post.call_args.kwargs["data"] == b"1\n2\n4\n5"
        response = client.get(drilldown)
        post.assert_called_once()

    rows = {row["id"]: row for row in response.context["drilldown"]["steps"]}
    covered = rows[2]
    assert covered["state_label"] == "Covered"
    materials = {row["id"]: row for row in covered["inputs"]}
    assert materials["5"]["markets"] == {
        "buy": {"unit": Decimal("12.5"), "total": Decimal("37.5")},
        "sell": {"unit": Decimal("20.5"), "total": Decimal("61.5")},
    }
    assert covered["input_totals"] == {
        "buy": Estimate(Decimal("41.5")),
        "sell": Estimate(Decimal("61.5"), 1),
    }
    assert b"Jita buy (ISK)" in response.content and b"Jita sell (ISK)" in response.content
    assert b"Step material value" in response.content and b"Known subtotal" in response.content
    assert b">12.5</td>" in response.content and b">37.5</td>" in response.content
