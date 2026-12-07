from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from kombu.exceptions import OperationalError
from requests import Timeout

from aa_industry_planner.models import (
    AdjustedPrice,
    Facility,
    FacilityAssignment,
    FacilityService,
    InventorySource,
    ItemPolicy,
    ManualStock,
    SystemCostIndex,
    UserPreferences,
)
from aa_industry_planner.services.costs import Estimate, plan_cost, refresh_market_prices
from aa_industry_planner.services.planning import (
    calculate_targets,
    create_plan,
    create_plan_for_targets,
    refresh_plan,
)

from .conftest import add_recipe


@pytest.mark.django_db(transaction=True)
def test_refresh_survives_an_unavailable_sync_queue(user, source, client, types, settings, caplog):
    settings.JANICE_API_KEY = "test-janice-key"
    add_recipe(types, 1, {5: 1})
    plan = create_plan(user, 1, 1)
    client.force_login(user)
    client.raise_request_exception = False
    refresh_url = reverse("aa_industry_planner:refresh_plan", args=[plan.pk])

    with (
        patch(
            "aa_industry_planner.tasks.refresh_source.delay",
            side_effect=OperationalError("test broker unavailable"),
        ) as queue,
        patch(
            "aa_industry_planner.services.costs._janice_prices",
            return_value={"buy": {"5": "100"}, "sell": {"5": "120"}},
        ) as prices,
    ):
        response = client.post(refresh_url)

    queue.assert_called_once_with(source.pk)
    plan.refresh_from_db()
    assert plan.refreshed_at is not None
    assert response.status_code == 302
    assert response.url == reverse("aa_industry_planner:plan", args=[plan.pk])
    prices.assert_called_once()
    assert plan.snapshot["market_prices"]["buy_prices"] == {"5": "100"}
    assert "test broker unavailable" in caplog.text


def test_pending_quotes_cannot_replace_a_newer_snapshot(user, types, settings):
    settings.JANICE_API_KEY = "test-janice-key"
    add_recipe(types, 1, {5: 1})
    plan = create_plan(user, 1, 1, use_inventory=False)
    first, _ = refresh_plan(user, plan.pk)
    second, _ = refresh_plan(user, plan.pk, default_me=0)
    with patch("aa_industry_planner.services.costs._janice_prices", return_value={
        "buy": {"5": "100"}, "sell": {"5": "120"},
    }) as fetch:
        refresh_market_prices(first)
        fetch.assert_called_once()
    plan.refresh_from_db()
    assert plan.refreshed_at == second.refreshed_at and plan.snapshot == second.snapshot


def test_production_fees_show_ccp_and_player_owner_shares(user, client, types, assigned_facility):
    assigned_facility.structure_id = 60_003_760
    assigned_facility.save(update_fields=["structure_id"])
    player_structure = Facility.objects.create(
        name="Reaction facility",
        structure_id=1_000_000_000_002,
        solar_system=assigned_facility.solar_system,
    )
    reaction_service = FacilityService.objects.create(
        facility=player_structure, activity="reaction", facility_tax=Decimal(".0275")
    )
    FacilityAssignment.objects.create(user=user, activity="reaction", service=reaction_service)
    UserPreferences.objects.create(user=user, alpha_clone_tax=Decimal(".0025"))
    add_recipe(types, 1, {2: 1, 5: 1})
    add_recipe(types, 2, {5: 1}, activity="reaction")
    for activity in ("manufacturing", "reaction"):
        SystemCostIndex.objects.create(
            solar_system=assigned_facility.solar_system,
            activity=activity,
            cost_index=Decimal(".1"),
        )
    AdjustedPrice.objects.create(type_id=2, adjusted_price=300)
    AdjustedPrice.objects.create(type_id=5, adjusted_price=95)
    plan = create_plan(user, 1, 2, use_inventory=False, default_me=0)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[plan.pk])
    page = client.get(url)
    cost = page.context["cost"]
    assert cost["fees"] == Estimate(144)
    assert cost["fee_recipients"] == {
        "CCP / NPC fees": Estimate(140),
        "Facility owner tax": Estimate(4),
    }
    cost_panel = page.content.split(b'id="production-cost"', 1)[1].split(b"</section>", 1)[0]
    assert cost_panel.count(b"CCP / NPC fees") == cost_panel.count(b"Facility owner tax") == 3
    assert cost_panel.count(b">140</span>") == cost_panel.count(b">4</span>") == 4
    assert b"Facility owner tax</span><strong>4 ISK" in page.content
    assert b"Facility owner tax</span><strong>0 ISK" in page.content
    assert b"CCP / NPC fees</span><strong>26 ISK" in page.content
    assert b"CCP / NPC fees</span><strong>114 ISK" in page.content

    plan.snapshot["nodes"]["2"].pop("cost_details")
    plan.save(update_fields=["snapshot"])
    old_page = client.get(url)
    assert old_page.context["cost"]["fees"] == Estimate(144)
    assert old_page.context["cost"]["fee_recipients"] == {
        "CCP / NPC fees": Estimate(114, 1),
        "Facility owner tax": Estimate(0, 1),
    }
    assert b"1 saved fee without a recipient breakdown" in old_page.content


def test_explicit_refresh_prices_inputs_and_outputs_and_preserves_quotes_on_failure(
    user, client, types, assigned_facility, settings, django_capture_on_commit_callbacks
):
    settings.JANICE_API_KEY = "test-janice-key"
    add_recipe(types, 1, {2: 1, 5: 2})
    add_recipe(types, 2, {5: 3, 3: 1})
    source = InventorySource.objects.create(user=user, kind="manual", name="On hand")
    ManualStock.objects.create(
        source=source, item_type=types[5], facility=assigned_facility, quantity=1
    )
    SystemCostIndex.objects.create(
        solar_system=assigned_facility.solar_system,
        activity="manufacturing",
        cost_index=Decimal(".1"),
    )
    for tid, price in {2: 45, 3: 30, 5: 100}.items():
        AdjustedPrice.objects.create(type_id=tid, adjusted_price=price)
    client.force_login(user)
    with patch("aa_industry_planner.services.costs.requests.post") as post:
        plan = create_plan(user, 1, 1, default_me=0)
        detail_url = reverse("aa_industry_planner:plan", args=[plan.pk])
        refresh_url = reverse("aa_industry_planner:refresh_plan", args=[plan.pk])
        initial = client.get(detail_url)
        assert b"Refresh this plan to fetch prices" in initial.content
        assert initial.context["cost"]["fees"] == Estimate(81)
        post.assert_not_called()

        post.return_value.status_code = 200
        post.return_value.json.return_value = [
            {
                "itemType": {"eid": tid},
                "immediatePrices": {"buyPrice": buy, "sellPrice": sell},
            }
            for tid, buy, sell in [
                (1, 414, 727),
                (2, 500, 700),
                (3, 120, 180),
                (5, 15, Decimal("20.5")),
            ]
        ]
        with django_capture_on_commit_callbacks(execute=True):
            assert client.post(refresh_url).status_code == 302
        assert post.call_args.kwargs["data"] == b"1\n2\n3\n5"
        assert post.call_args.kwargs["params"] == {"market": 2}
        assert post.call_args.kwargs["headers"]["X-ApiKey"] == "test-janice-key"
        detail = client.get(detail_url)
        assert detail.content.index(b'id="production-timing"') < detail.content.index(
            b'id="production-cost"'
        )
        assert b"test-janice-key" not in detail.content
        costs = detail.context["cost"]
        assert costs["markets"] == {
            "buy": dict(inputs=Estimate(195), purchases=Estimate(180), total=Estimate(276)),
            "sell": dict(
                inputs=Estimate(Decimal("282.5")),
                purchases=Estimate(262),
                total=Estimate(Decimal("363.5")),
            ),
        }
        cost_panel = detail.content.split(b'id="production-cost"', 1)[1].split(b"</section>", 1)[0]
        calculation, purchase_estimate = cost_panel.split(b"</table>", 1)
        assert (
            calculation.index(b"All inputs")
            < calculation.index(b"Production fees")
            < calculation.index(b"CCP / NPC fees")
            < calculation.index(b"Facility owner tax")
            < calculation.index(b"Total production cost")
        )
        assert b"Inputs still to buy" not in calculation
        fee_row = calculation.split(b"Production fees", 1)[1].split(b"</tr>", 1)[0]
        assert fee_row.count(b">81</span>") == 2
        assert b">282.5</span>" in calculation and b">363.5</span>" in calculation
        assert (
            b"Inputs still to buy" in purchase_estimate and b">262 ISK</span>" in purchase_estimate
        )
        assert b"Included in all inputs above" in purchase_estimate
        assert b"Planned surplus" not in cost_panel
        assert costs["steps"]["buy"]["1"] == {"output": 414, "cost": 276, "ratio": Decimal("1.5")}
        assert costs["steps"]["sell"]["1"]["ratio"] == 2
        assert b"Jita buy 150.00%" in detail.content
        assert b"Jita sell 200.00%" in detail.content
        post.assert_called_once()

        purchase_url = reverse("aa_industry_planner:set_plan_purchase", args=[plan.pk, 2])
        with django_capture_on_commit_callbacks(execute=True):
            assert client.post(purchase_url, {"action": "buy"}).status_code == 302
        bought = client.get(detail_url).context["cost"]
        assert bought["markets"] == {
            "buy": dict(inputs=Estimate(530), purchases=Estimate(515), total=Estimate(564)),
            "sell": dict(
                inputs=Estimate(741), purchases=Estimate(Decimal("720.5")), total=Estimate(775)
            ),
        }
        assert bought["fees"] == Estimate(34)
        assert bought["steps"]["buy"]["1"]["cost"] == 564
        assert bought["steps"]["sell"]["1"]["cost"] == 775
        assert "2" not in bought["steps"]["sell"]
        post.assert_called_once()

        post.side_effect = Timeout()
        with django_capture_on_commit_callbacks(execute=True):
            assert client.post(refresh_url).status_code == 302
        failed = client.get(detail_url)
        assert failed.context["cost"]["markets"] == bought["markets"]
        assert failed.context["cost"]["fetched_at"] == costs["fetched_at"]
        assert b"Showing the last saved quotes" in failed.content
        assert post.call_count == 2


def test_shared_intermediate_cost_rolls_up_by_units_consumed_through_multiple_tiers(
    user, types, assigned_facility, client
):
    add_recipe(types, 1, {2: 1, 3: 1})
    add_recipe(types, 2, {4: 3})
    add_recipe(types, 3, {4: 4})
    add_recipe(types, 4, {5: 10}, quantity=4)
    source = InventorySource.objects.create(user=user, kind="manual", name="On hand")
    ManualStock.objects.create(
        source=source, item_type=types[4], facility=assigned_facility, quantity=2
    )
    SystemCostIndex.objects.create(
        solar_system=assigned_facility.solar_system,
        activity="manufacturing",
        cost_index=Decimal(".1"),
    )
    for tid in (2, 3, 4, 5):
        AdjustedPrice.objects.create(type_id=tid, adjusted_price=100)
    quotes = {
        "buy_prices": {"1": "900", "2": "250", "3": "250", "4": "300", "5": "10"},
        "sell_prices": {"1": "1200", "2": "400", "3": "450", "4": "400", "5": "20"},
    }
    plan = create_plan_for_targets(user, {1: 1, 4: 1}, default_me=0)
    plan.snapshot["market_prices"] = quotes
    plan.save(update_fields=["snapshot"])
    client.force_login(user)
    page = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    costs = page.context["cost"]
    assert costs["markets"] == {
        "buy": dict(inputs=Estimate(500), purchases=Estimate(200), total=Estimate(912)),
        "sell": dict(inputs=Estimate(800), purchases=Estimate(400), total=Estimate(1212)),
    }
    buy = costs["steps"]["buy"]
    assert buy["4"]["cost"] == 485
    assert buy["2"]["cost"] == Decimal("463.25")
    assert buy["3"]["cost"] == Decimal("299.50")
    assert buy["1"]["cost"] == Decimal("790.75")
    assert costs["steps"]["sell"]["1"]["cost"] == Decimal("1040.75")
    assert costs["surplus"] == {
        "rows": [dict(name="Shared material", quantity=2, markets={"buy": 600, "sell": 800})],
        "markets": {"buy": Estimate(600), "sell": Estimate(800)},
    }
    surplus_panel = page.content.split(b"Planned surplus", 1)[1].split(b"</details>", 1)[0]
    assert b"600 ISK" in surplus_panel and b"800 ISK" in surplus_panel
    assert b'Shared material</th><td class="number">2</td>' in surplus_panel

    ItemPolicy.objects.create(user=user, item_type=types[4], buy=True)
    _, snapshot = calculate_targets(user, {1: 1, 4: 1}, default_me=0)
    costs = plan_cost(dict(snapshot, market_prices=quotes))
    assert costs["markets"]["buy"]["inputs"] == Estimate(2100)
    assert costs["markets"]["sell"]["inputs"] == Estimate(2800)
    assert costs["markets"]["buy"]["purchases"] == Estimate(1800)
    assert costs["markets"]["sell"]["purchases"] == Estimate(2400)
    assert costs["steps"]["buy"]["1"]["cost"] == 2227
    assert "4" not in costs["steps"]["buy"]
    assert costs["surplus"]["rows"] == []


def test_saved_sell_only_quotes_and_unknown_fees_keep_incomplete_profitability_unavailable(
    user, types, assigned_facility, client
):
    add_recipe(types, 1, {2: 1, 5: 4}, quantity=2)
    add_recipe(types, 2, {3: 1}, quantity=3)
    plan = create_plan(user, 1, 1, use_inventory=False)
    plan.snapshot["market_prices"] = {"prices": {"1": "900", "5": "10"}}
    plan.save(update_fields=["snapshot"])
    client.force_login(user)
    page = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    costs = page.context["cost"]
    assert costs["markets"]["buy"]["inputs"] == Estimate(None, 2)
    assert costs["fee_recipients"] == {
        "CCP / NPC fees": Estimate(None, 2),
        "Facility owner tax": Estimate(None, 2),
    }
    assert costs["markets"]["sell"]["inputs"] == Estimate(40, 1)
    assert costs["markets"]["buy"]["total"] == Estimate(None, 4)
    assert costs["markets"]["sell"]["total"] == Estimate(40, 3)
    assert costs["steps"]["sell"]["1"] == {"output": 1800, "cost": None, "ratio": None}
    assert costs["surplus"] == {
        "rows": [
            dict(name="Component A", quantity=2, markets={"buy": None, "sell": None}),
            dict(name="Final product", quantity=1, markets={"buy": None, "sell": 900}),
        ],
        "markets": {"buy": Estimate(None, 2), "sell": Estimate(900, 1)},
    }
    surplus_panel = page.content.split(b"Planned surplus", 1)[1].split(b"</details>", 1)[0]
    assert b"900 ISK" in surplus_panel and b"Known subtotal" in surplus_panel
    assert b"Known subtotal" in page.content
    assert b"Jita sell Unavailable" not in page.content
