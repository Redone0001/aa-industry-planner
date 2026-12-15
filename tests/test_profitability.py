import json
from decimal import Decimal

from django.urls import reverse

from aa_industry_planner.models import ProfitabilityAudit
from aa_industry_planner.services.planning import create_plan_for_targets, refresh_plan
from aa_industry_planner.services.profitability import audit_production_fees, calculate_audit

from .conftest import add_recipe


def build_node(name, quantity, runs=0, output=0, materials=None, fee=None):
    return {
        "name": name,
        "missing": quantity,
        "runs": runs,
        "output": output,
        "materials": materials or {},
        "estimated_job_cost": fee,
    }


def test_shared_batches_and_mixed_prices_are_allocated_to_each_output():
    basis = {
        "targets": {"1": 10, "2": 200},
        "chain": {
            "order": [5, 4, 2, 1],
            "nodes": {
                "1": build_node("A", 10, 10, 10, {"4": 20}, "10"),
                "2": build_node("B", 200, 200, 200, {"4": 200}, "20"),
                "4": build_node("Shared component", 220, 7, 224, {"5": 28}, "48"),
                "5": build_node("Raw material", 28),
            },
        },
        "quotes": {
            "buy_prices": {"1": "100", "2": "5", "5": "10"},
            "sell_prices": {"5": "14"},
        },
    }
    audit = calculate_audit(basis, {"prices": {}, "sales": {}, "charges": []})
    a, b = audit["outputs"]
    _, component, *_ = audit["items"]
    assert component["quantity"] == 220 and component["output"] == 224
    assert component["cost"] == 440 and component["unit_cost"] == 2
    assert a["cost"] == 50 and b["cost"] == 420
    assert audit["totals"]["cost"] == 470
    assert audit["totals"]["profit"] == 1530
    fees = audit_production_fees(audit)
    assert fees["plan"] == {"value": Decimal(78), "missing": False}
    assert [estimate["value"].quantize(Decimal("0.01")) for _, estimate in fees["outputs"]] == [
        Decimal("14.36"),
        Decimal("63.64"),
    ]

    adjusted = calculate_audit(
        basis,
        {
            "prices": {"5": ("split", None), "4": ("manual", "3")},
            "sales": {"2": ("manual", "8")},
            "charges": [
                {"item": "4", "description": "Component transport", "amount": "220"},
                {"item": "", "description": "Whole plan transport", "amount": "100"},
            ],
        },
    )
    _, component, *_ = adjusted["items"]
    assert component["cost"] == 604
    assert component["input_unit"] == 4
    assert [row["cost"] for row in adjusted["outputs"]] == [90, 820]
    assert adjusted["totals"]["revenue"] == 2600
    assert adjusted["totals"]["cost"] == 1010
    assert adjusted["totals"]["profit"] == 1590
    fees = audit_production_fees(adjusted)
    assert fees["plan"] == {"value": Decimal(30), "missing": False}
    assert [estimate["value"] for _, estimate in fees["outputs"]] == [10, 20]

    basis["chain"]["nodes"]["4"]["estimated_job_cost"] = None
    partial = calculate_audit(basis, {"prices": {}, "sales": {}, "charges": []})
    fees = audit_production_fees(partial)
    assert fees["plan"] == {"value": Decimal(30), "missing": True}
    assert [estimate for _, estimate in fees["outputs"]] == [
        {"value": Decimal(10), "missing": True},
        {"value": Decimal(20), "missing": True},
    ]


def test_target_is_also_consumed_and_extra_stock_has_cost_without_revenue():
    basis = {
        "targets": {"1": 2, "2": 6},
        "chain": {
            "order": [5, 4, 2, 1],
            "nodes": {
                "1": build_node("A", 2, 2, 2, {"2": 2, "4": 1}, "11"),
                "2": build_node("B", 8, 2, 10, {"4": 7}, "6"),
                "4": build_node("Component", 12, 3, 12, {"5": 3}, "9"),
                "5": build_node("Raw material", 3),
            },
        },
        "quotes": {"buy_prices": {"1": "30", "2": "7"}, "sell_prices": {"5": "9"}},
    }
    audit = calculate_audit(basis, {"prices": {}, "sales": {}, "charges": []})
    a, b = audit["outputs"]
    assert a["cost"] == Decimal("20.75")
    assert b["cost"] == Decimal("20.25")
    assert audit["retained_cost"] == 12
    assert audit["totals"]["cost"] == 53
    assert audit["totals"]["revenue"] == 102
    assert audit_production_fees(audit)["plan"]["value"] == 26

    basis["quotes"]["sell_prices"] = {}
    audit = calculate_audit(basis, {"prices": {}, "sales": {}, "charges": []})
    assert audit["totals"]["cost"] is None
    assert audit["totals"]["profit"] is None
    recovered = calculate_audit(
        basis,
        {
            "prices": {"5": ("manual", "0")},
            "sales": {},
            "charges": [],
        },
    )
    assert recovered["totals"]["cost"] == 26


def test_preview_save_and_reopen_audit_after_plan_changes_and_deletion(
    user, other_user, client, types
):
    add_recipe(types, 1, {5: 2})
    plan = create_plan_for_targets(user, {1: 10, 2: 200}, "December build", False, default_me=0)
    plan.snapshot["full_production"]["nodes"]["1"]["estimated_job_cost"] = "10"
    plan.snapshot["market_prices"] = {
        "buy_prices": {"1": "100", "2": "15", "5": "2"},
        "sell_prices": {"2": "8", "5": "4"},
        "fetched_at": "2026-12-15T08:00:00+00:00",
    }
    plan.save(update_fields=["snapshot"])
    url = reverse("aa_industry_planner:plan_profitability", args=[plan.pk])
    drilldown = reverse("aa_industry_planner:plan_drilldown", args=[plan.pk])
    history = reverse("aa_industry_planner:plan_profitability_audits", args=[plan.pk])
    all_audits = reverse("aa_industry_planner:profitability_audits")
    client.force_login(user)
    assert url.encode() in client.get(drilldown).content
    initial = client.get(url)
    assert initial.context["result"]["totals"]["cost"] == 1690
    selling_prices = initial.content.split(b'id="profitability-selling-prices"', 1)[1].split(
        b"</section>", 1
    )[0]
    assert (
        b'id="audit-sale-price-1"' in selling_prices
        and b'id="audit-sale-price-2"' in selling_prices
    )
    assert b'title="100 ISK"' in selling_prices
    assert b'data-price-mode="split"' in selling_prices and b"data-isk-preview" in selling_prices
    data = {
        "name": "Hauling estimate",
        "revision": initial.context["revision"],
        "adjustments": json.dumps(
            {
                "prices": {"5": ["split", None], "2": ["manual", "6.5"]},
                "sales": {"2": ["buy", None]},
                "charges": [
                    {"item": "1", "description": "Local delivery", "amount": "50"},
                    {"item": "", "description": "Hauling", "amount": "200"},
                ],
            }
        ),
    }
    preview = client.post(url, dict(data, action="preview"))
    assert preview.context["result"]["totals"]["cost"] == 1620
    assert not ProfitabilityAudit.objects.exists()
    assert b"Local delivery" in preview.content
    assert b'value="6.5"' in preview.content

    response = client.post(url, dict(data, action="save"))
    audit = ProfitabilityAudit.objects.get()
    saved_url = reverse("aa_industry_planner:profitability_audit", args=[audit.pk])
    assert response.status_code == 302 and response.url == saved_url
    assert saved_url.encode() in client.get(history).content
    saved = client.get(saved_url)
    assert Decimal(saved.context["result"]["totals"]["profit"]) == 2380
    assert saved.context["production_fees"]["plan"]["value"] == 10
    assert b"Estimated production fees included in cost" in saved.content
    assert b"Direct production fees" in saved.content
    assert b"data-manual-price" not in saved.content

    plan.snapshot["market_prices"]["sell_prices"]["5"] = "12"
    plan.save(update_fields=["snapshot"])
    newer = client.post(url, dict(data, action="save"))
    assert newer.context["basis_changed"]
    assert newer.context["result"]["totals"]["cost"] == 1700
    assert ProfitabilityAudit.objects.count() == 1
    assert client.get(saved_url).context["result"] == saved.context["result"]

    client.force_login(other_user)
    for private_url in (url, history, saved_url):
        assert client.get(private_url).status_code == 404
    assert b"Hauling estimate" not in client.get(all_audits).content

    client.force_login(user)
    plan.delete()
    assert saved_url.encode() in client.get(all_audits).content
    reopened = client.get(saved_url)
    assert reopened.context["result"] == saved.context["result"]
    assert reopened.context["production_fees"]["plan"]["value"] == 10


def test_legacy_plan_can_save_and_invalid_amounts_keep_a_draft(user, client, types):
    add_recipe(types, 1, {5: 1})
    plan = create_plan_for_targets(user, {1: 1}, "", False)
    plan.snapshot.pop("full_production")
    plan.save(update_fields=["snapshot"])
    url = reverse("aa_industry_planner:plan_profitability", args=[plan.pk])
    client.force_login(user)
    initial = client.get(url)
    assert initial.context["basis"]["legacy_estimate"]
    revision = initial.context["revision"]
    invalid = json.dumps({"prices": {"5": ["manual", "-12.50"]}})
    response = client.post(url, {"revision": revision, "action": "save", "adjustments": invalid})
    assert response.context["form"].has_error("adjustments")
    assert json.loads(response.context["adjustment_draft"]) == json.loads(invalid)
    assert not ProfitabilityAudit.objects.exists()
    response = client.post(url, {"revision": revision, "action": "save"})
    assert response.status_code == 302
    assert ProfitabilityAudit.objects.get().snapshot["result"]["totals"]["profit"] is None
    assert client.get(response.url).context["production_fees"]["plan"] == {
        "value": None,
        "missing": True,
    }


def test_revise_saved_audit_with_original_quantities_and_quotes(user, other_user, client, types):
    add_recipe(types, 1, {5: 2})
    plan = create_plan_for_targets(user, {1: 10}, "December build", False, default_me=0)
    plan.snapshot["full_production"]["nodes"]["1"]["estimated_job_cost"] = "10"
    plan.snapshot["market_prices"] = {
        "buy_prices": {"1": "100", "5": "2"},
        "sell_prices": {"5": "4"},
    }
    plan.save(update_fields=["snapshot"])
    client.force_login(user)
    plan_url = reverse("aa_industry_planner:plan_profitability", args=[plan.pk])
    initial = client.get(plan_url)
    response = client.post(
        plan_url,
        {
            "action": "save",
            "name": "Original forecast",
            "revision": initial.context["revision"],
            "adjustments": json.dumps(
                {
                    "prices": {"5": ["split", None]},
                    "sales": {"1": ["manual", "120"]},
                    "charges": [{"item": "", "description": "Hauling", "amount": "200"}],
                }
            ),
        },
    )
    original = ProfitabilityAudit.objects.get()
    original_snapshot = original.snapshot
    original_url = response.url
    revise_url = reverse("aa_industry_planner:revise_profitability_audit", args=[original.pk])
    assert revise_url.encode() in client.get(original_url).content

    refreshed, _ = refresh_plan(user, plan.pk, target_quantities={1: 50})
    refreshed.snapshot["market_prices"]["sell_prices"]["5"] = "200"
    refreshed.save(update_fields=["snapshot"])

    edit = client.get(revise_url)
    assert edit.context["result"] == original_snapshot["result"]
    assert edit.context["form"]["name"].value() == "Original forecast"
    assert b'data-mode="split"' in edit.content
    assert b'value="120"' in edit.content
    assert b'value="Hauling"' in edit.content
    data = {
        "name": "Updated forecast",
        "revision": edit.context["revision"],
        "adjustments": json.dumps(
            {
                "prices": {"5": ["sell", None]},
                "charges": [{"item": "", "description": "Hauling", "amount": "100"}],
            }
        ),
    }
    preview = client.post(revise_url, dict(data, action="preview"))
    assert preview.context["result"]["outputs"][0]["quantity"] == 10
    assert preview.context["result"]["totals"]["cost"] == 190
    assert preview.context["result"]["totals"]["profit"] == 810
    assert ProfitabilityAudit.objects.count() == 1

    response = client.post(revise_url, dict(data, action="save"))
    revision = original.revisions.get()
    assert revision.plan_id == plan.pk
    assert revision.snapshot["basis"] == original_snapshot["basis"]
    assert original_snapshot["result"]["totals"]["profit"] == "930"
    original.refresh_from_db()
    assert original.snapshot == original_snapshot
    assert response.status_code == 302
    saved_url = reverse("aa_industry_planner:profitability_audit", args=[revision.pk])
    assert response.url == saved_url
    assert original_url.encode() in client.get(saved_url).content
    assert saved_url.encode() in client.get(original_url).content
    history = reverse("aa_industry_planner:plan_profitability_audits", args=[plan.pk])
    assert saved_url.encode() in client.get(history).content

    client.force_login(other_user)
    assert client.get(revise_url).status_code == 404
    assert client.post(revise_url, dict(data, action="save")).status_code == 404

    client.force_login(user)
    plan.delete()
    revise_revision = reverse("aa_industry_planner:revise_profitability_audit", args=[revision.pk])
    assert client.get(revise_revision).status_code == 200
    response = client.post(revise_revision, dict(data, action="save"))
    assert response.status_code == 302
    assert revision.revisions.get().plan_id is None
