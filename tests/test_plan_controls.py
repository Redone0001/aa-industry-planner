from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client
from django.urls import reverse
from eve_sde.models import ItemCategory, ItemGroup, ItemType

from aa_industry_planner.engine import PlanningError
from aa_industry_planner.forms import AssignmentForm, PolicyForm, PreferencesForm, blueprint_rows
from aa_industry_planner.industry import BONUS_SCOPE_OFFSET
from aa_industry_planner.models import (
    Facility,
    FacilityAssignment,
    FacilityService,
    IndustryJob,
    InventorySource,
    ItemPolicy,
    ManualStock,
    PlanBlueprintOverride,
    ProductionPlan,
    UserPreferences,
)
from aa_industry_planner.services.blueprints import skill_copy_lists
from aa_industry_planner.services.jobs import allocate_job
from aa_industry_planner.services.planning import calculate, create_plan, refresh_plan

from .conftest import add_recipe
from .test_services import make_job

pytestmark = pytest.mark.django_db


def blueprint_payload(production, *, me=10, te=20, overrides=None, inventory=False):
    rows = blueprint_rows(production)
    data = {
        "form": "blueprints",
        "settings-default_material_efficiency": me,
        "settings-default_time_efficiency": te,
        "blueprints-TOTAL_FORMS": len(rows),
        "blueprints-INITIAL_FORMS": len(rows),
        "blueprints-MIN_NUM_FORMS": 0,
        "blueprints-MAX_NUM_FORMS": 1501,
    }
    if inventory:
        data["settings-use_inventory"] = "on"
    for index, row in enumerate(rows):
        values = (overrides or {}).get(row["item_type_id"], (None, None))
        data[f"blueprints-{index}-item_type_id"] = row["item_type_id"]
        data[f"blueprints-{index}-material_efficiency"] = "" if values[0] is None else values[0]
        data[f"blueprints-{index}-time_efficiency"] = "" if values[1] is None else values[1]
        if len(values) == 3:
            data[f"blueprints-{index}-max_runs_per_job"] = "" if values[2] is None else values[2]
    return data


def another_service(service, number=2, activity="manufacturing"):
    facility = Facility.objects.create(
        name=f"Campus {number}",
        structure_id=1000000000000 + number,
        solar_system=service.facility.solar_system,
    )
    return FacilityService.objects.create(facility=facility, activity=activity)


def test_planned_purchase_removes_only_its_share_of_shared_production(user, client, recipes):
    production = create_plan(user, 1, 10, use_inventory=False)
    client.force_login(user)
    purchase_url = reverse("aa_industry_planner:set_plan_purchase", args=[production.pk, 2])
    plan_url = reverse("aa_industry_planner:plan", args=[production.pk])
    original = production.snapshot["nodes"]
    assert client.post(purchase_url, {"action": "buy"}).url == plan_url + "#buy-list"
    page = client.get(plan_url)
    inputs = {row["type_id"]: row for row in page.context["inputs"]}
    steps = {step.item_type_id: step for step in page.context["steps"]}
    edges = {(e["source"], e["target"]): e for e in page.context["dependency_graph"]["edges"]}

    assert inputs[2]["missing"] == original["2"]["missing"] and inputs[2]["planned_purchase"]
    assert inputs[5]["missing"] < original["5"]["missing"]
    assert set(steps) == {1, 3, 4}
    assert steps[4].details["required"] == original["3"]["materials"]["4"]
    assert 0 < steps[4].removed_runs < original["4"]["runs"]
    assert edges[2, 4]["covered_quantity"] == original["2"]["materials"]["4"]
    assert edges[2, 4]["quantity"] == 0
    assert edges[3, 4]["quantity"] == original["3"]["materials"]["4"]
    assert "covered_quantity" not in edges[3, 4]
    assert b"Make instead" in page.content

    refreshed, _ = refresh_plan(user, production.pk)
    assert refreshed.snapshot["purchase_choices"] == {"2": "Component A"}
    assert client.post(purchase_url, {"action": "make"}).status_code == 302
    production.refresh_from_db()
    for tid, row in production.snapshot["nodes"].items():
        for field in ("required", "missing", "runs", "output", "materials"):
            assert row[field] == original[tid][field]
    assert "purchase_choices" not in production.snapshot


def test_root_purchase_keeps_only_final_output_on_the_buy_list_and_can_be_undone(
    user, client, recipes
):
    production = create_plan(user, 1, 10, use_inventory=False)
    client.force_login(user)
    root_url = reverse("aa_industry_planner:set_plan_purchase", args=[production.pk, 1])
    client.post(root_url, {"action": "buy"})
    response = client.get(reverse("aa_industry_planner:plan", args=[production.pk]))
    assert response.context["multibuy"] == "Final product 10"
    assert not response.context["steps"]
    assert b"No production jobs planned." in response.content
    assert b'aria-label="Production steps"' not in response.content
    retained = {step.item_type_id: step.state_label for step in response.context["sequence_steps"]}
    assert retained == {
        1: "Planned purchase",
        2: "Covered by purchase",
        3: "Covered by purchase",
        4: "Covered by purchase",
    }
    assert not response.context["covered_steps"]
    review_url = reverse("aa_industry_planner:check_plan_item", args=[production.pk, 2])
    assert client.post(review_url, {"checked": "on"}).url.endswith("#retained-step-2")
    assert client.post(root_url, {"action": "make"}).status_code == 302
    assert production.steps.count() == 4


def test_purchase_choices_require_an_active_owned_plan_and_production_step(
    user, other_user, client, recipes
):
    plan = create_plan(user, 1, 1)
    client.force_login(other_user)
    url = reverse("aa_industry_planner:set_plan_purchase", args=[plan.pk, 2])
    assert client.post(url, {"action": "buy"}).status_code == 404
    client.force_login(user)
    assert client.get(url).status_code == 405
    assert client.post(url, {"action": "invalid"}).status_code == 400
    raw_url = reverse("aa_industry_planner:set_plan_purchase", args=[plan.pk, 5])
    assert client.post(raw_url, {"action": "buy"}).status_code == 404
    plan.archived = True
    plan.save(update_fields=["archived"])
    assert client.post(url, {"action": "buy"}).status_code == 404


def test_buy_list_classifies_inputs_using_sde_groups(user, client, types):
    material = ItemCategory.objects.create(id=4, name="Material")
    planetary = ItemCategory.objects.create(id=43, name="Planetary commodities")
    for tid, group_id, name, category in [
        (34, 18, "Tritanium", material),
        (16634, 427, "Cadmium", material),
        (9846, 1040, "Robotics", planetary),
    ]:
        group = ItemGroup.objects.create(id=group_id, name=str(group_id), category=category)
        types[tid] = ItemType.objects.create(id=tid, name=name, group=group, published=True)
    add_recipe(types, 1, {34: 10, 16634: 5, 9846: 1, 5: 2})
    production = create_plan(user, 1, 1, use_inventory=False)
    client.force_login(user)
    response = client.get(reverse("aa_industry_planner:plan", args=[production.pk]))
    assert {row["name"]: row["category"] for row in response.context["inputs"]} == {
        "Tritanium": "minerals",
        "Cadmium": "moon-goo",
        "Robotics": "pi",
        "Raw input": "",
    }
    assert all(available for _, _, available in response.context["copy_categories"])
    assert b'data-buy-line="Cadmium 5"' in response.content


def test_gas_copies_use_net_shortages_and_the_users_saved_yield(
    user, client, types, assigned_facility
):
    material = ItemCategory.objects.create(id=4, name="Material")
    raw = ItemGroup.objects.create(id=711, name="Harvestable Cloud", category=material)
    compressed = ItemGroup.objects.create(id=4168, name="Compressed Gas", category=material)
    for tid, name, group in [
        (30370, "Fullerite-C50", raw),
        (62399, "Compressed Fullerite-C50", compressed),
        (28694, "Amber Mykoserocin", raw),
        (62377, "Compressed Amber Mykoserocin", compressed),
        (49787, "Hiemal Tricarboxyl Vapor", raw),
    ]:
        types[tid] = ItemType.objects.create(id=tid, name=name, group=group, published=True)
    add_recipe(types, 1, {30370: 120, 62399: 7, 28694: 50, 49787: 3, 5: 2})
    source = InventorySource.objects.create(user=user, kind="manual", name="Local stock")
    ManualStock.objects.create(
        source=source, item_type=types[30370], facility=assigned_facility, quantity=20
    )
    production = create_plan(user, 1, 1, default_me=0)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[production.pk])
    response = client.get(url)
    gas = response.context["gas_multibuy"]
    assert gas["raw"] == "Amber Mykoserocin 50\nFullerite-C50 100\nHiemal Tricarboxyl Vapor 3"
    assert gas["compressed"] == "Compressed Amber Mykoserocin 56\nCompressed Fullerite-C50 119"
    assert gas["unavailable"] == ["Hiemal Tricarboxyl Vapor"]
    assert b"Copy Gas" in response.content and b"Copy Compressed Gas" in response.content
    assert b"Buy Hiemal Tricarboxyl Vapor as raw gas" in response.content

    preferences = UserPreferences.objects.get(user=user)
    payload = {
        "form": "preferences",
        "reaction_runs": 1,
        "manufacturing_time_multiplier": "1",
        "reaction_time_multiplier": "1",
        "alpha_clone_tax": "0",
    }
    for value in [89, 96]:
        form = PreferencesForm(dict(payload, gas_decompression_yield=value), instance=preferences)
        assert not form.is_valid()
        assert "gas_decompression_yield" in form.errors
    assert (
        client.post(
            reverse("aa_industry_planner:configuration"), dict(payload, gas_decompression_yield=95)
        ).status_code
        == 302
    )
    updated = client.get(url)
    assert b"95% decompression yield" in updated.content
    assert updated.context["gas_multibuy"]["compressed"] == (
        "Compressed Amber Mykoserocin 53\nCompressed Fullerite-C50 113"
    )
    assert updated.context["multibuy"] == response.context["multibuy"]

    create_plan(user, 1, 1, default_me=0)
    queue = client.get(reverse("aa_industry_planner:production_queue"))
    assert queue.context["gas_multibuy"]["compressed"] == (
        "Compressed Amber Mykoserocin 106\nCompressed Fullerite-C50 246"
    )
    assert b"Copy Compressed Gas" in queue.content


def test_blueprints_default_to_me10_te20_without_affecting_reactions(user, recipes):
    result, _ = calculate(user, 1, 100, use_inventory=False)
    assert result.nodes[1].materials == {2: 180, 3: 270}
    assert result.nodes[1].estimated_seconds == 4800
    for tid in [1, 2, 3]:
        assert (result.nodes[tid].context.me, result.nodes[tid].context.te) == (10, 20)
    assert (result.nodes[4].context.me, result.nodes[4].context.te) == (0, 0)


def test_plan_renders_individual_and_combined_skill_lists_for_both_activities(user, client, types):
    recipes = types.copy()
    for product_id, blueprint_id, name in [
        (1, 950, "Merlin Blueprint"),
        (2, 2949, "Shadow Blueprint"),
        (3, 46179, "Silicon Diborite Reaction Formula"),
        (4, 46201, "Unrefined Fluxed Condensates Reaction Formula"),
    ]:
        recipes[product_id + 100] = ItemType.objects.create(
            pk=blueprint_id, name=name, group=types[1].group
        )
    add_recipe(recipes, 1, {2: 1, 3: 1, 4: 1})
    add_recipe(recipes, 2, {5: 1})
    add_recipe(recipes, 3, {5: 1}, activity="reaction")
    add_recipe(recipes, 4, {5: 1}, activity="reaction")
    plan = create_plan(user, 1, 1, use_inventory=False)
    client.force_login(user)

    page = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    assert page.status_code == 200
    assert {
        row.blueprint_type_id: row.required_skills for row in page.context["blueprints_formset"]
    } == {950: "Industry 1", 2949: "Capital Ship Construction 3\nIndustry 3"}
    assert {row["required_skills"] for row in page.context["reaction_rows"]} == {
        "Reactions 2",
        "Reactions 4",
    }
    assert page.context["all_blueprint_skills"] == "Capital Ship Construction 3\nIndustry 3"
    assert page.context["all_formula_skills"] == "Reactions 4"
    content = page.content
    assert content.index(b'aria-label="Copy all required manufacturing skills"') < content.index(
        b'name="settings-default_material_efficiency"'
    )
    assert b'aria-label="Copy all required reaction skills"' in content
    assert b'aria-label="Copy required skills for Merlin Blueprint"' in content
    assert b'aria-label="Copy required skills for Silicon Diborite Reaction Formula"' in content
    assert b"Reactions 2</textarea>" in content


def test_skill_lists_distinguish_empty_requirements_from_missing_activity_data():
    lists, combined = skill_copy_lists("manufacturing", {681, 950, 46179})
    assert lists == {681: "", 950: "Industry 1"}
    assert combined == "Industry 1"


def test_plan_overrides_are_independent_of_other_plans_and_item_policies(user, recipes):
    first = create_plan(user, 1, 100, use_inventory=False, blueprint_overrides={2: (0, 0)})
    second = create_plan(user, 1, 100, use_inventory=False)
    assert first.snapshot["nodes"]["2"]["materials"] == {"4": 360}
    assert second.snapshot["nodes"]["2"]["materials"] == {"4": 324}
    assert not ItemPolicy.objects.exists()
    assert "material_efficiency" not in PolicyForm().fields
    assert "time_efficiency" not in PolicyForm().fields


def test_defaults_can_be_overridden_in_the_new_production_form(user, client, recipes):
    client.force_login(user)
    response = client.post(
        reverse("aa_industry_planner:plans"),
        {
            "item_type": "1 · Final product",
            "quantity": 100,
            "default_material_efficiency": 0,
            "default_time_efficiency": 0,
        },
    )
    assert response.status_code == 302
    production = ProductionPlan.objects.get()
    assert not production.use_inventory
    assert production.snapshot["nodes"]["1"]["materials"] == {"2": 200, "3": 300}
    assert production.snapshot["nodes"]["1"]["estimated_seconds"] == 6000


def test_refresh_applies_new_facility_in_place_and_keeps_blueprint_overrides(
    user, recipes, facility
):
    assignment = FacilityAssignment.objects.create(
        user=user, activity="manufacturing", service=facility
    )
    production = create_plan(user, 1, 100, use_inventory=False, blueprint_overrides={2: (2, 4)})
    before_time = production.created_at
    step = production.steps.get(item_type_id=1)
    new_service = another_service(facility)
    assignment.service = new_service
    assignment.save()
    refreshed, detached = refresh_plan(user, production.pk)
    assert refreshed.pk == production.pk
    assert refreshed.created_at == before_time
    assert refreshed.refreshed_at is not None
    assert detached == 0
    assert refreshed.steps.get(item_type_id=1).pk == step.pk
    assert (
        refreshed.snapshot["nodes"]["1"]["context"]["structure_id"]
        == new_service.facility.structure_id
    )
    assert refreshed.snapshot["nodes"]["2"]["context"]["me"] == 2
    assert refreshed.snapshot["nodes"]["2"]["context"]["te"] == 4
    assert not refreshed.snapshot["inventory_used"]


def test_refresh_keeps_compatible_job_links_and_progress(user, source, recipes, facility):
    FacilityAssignment.objects.create(user=user, activity="manufacturing", service=facility)
    production = create_plan(user, 1, 2, use_inventory=False)
    step = production.steps.get(item_type_id=1)
    job = make_job(user, source, status="ready")
    allocate_job(user, job.pk, step.pk)
    refresh_plan(user, production.pk, default_me=0, default_te=0)
    step.refresh_from_db()
    assert step.completed_quantity == 2
    assert step.progress == 100
    assert job.allocation.step_id == step.pk


def test_refresh_keeps_stock_covered_steps_without_jobs_in_the_sequence(
    user, types, assigned_facility, client
):
    add_recipe(types, 1, {2: 2})
    add_recipe(types, 2, {5: 3})
    plan = create_plan(user, 1, 1, default_me=0)
    component = plan.steps.get(item_type_id=2)
    stock = ManualStock.objects.create(
        source=InventorySource.objects.create(user=user, kind="manual", name="Stock"),
        item_type=types[2],
        facility=assigned_facility,
        quantity=2,
    )
    client.force_login(user)
    refresh_url = reverse("aa_industry_planner:refresh_plan", args=[plan.pk])
    url = reverse("aa_industry_planner:plan", args=[plan.pk])
    for _ in range(2):
        assert client.post(refresh_url).status_code == 302
        page = client.get(url)
        assert [step.item_type_id for step in page.context["steps"]] == [1]
        retained, parent = page.context["sequence_steps"]
        assert (retained.pk, retained.historical, retained.state_label) == (
            component.pk,
            True,
            "In stock",
        )
        assert parent.item_type_id == 1
        assert b'id="retained-step-2"' in page.content
        assert not page.context["multibuy"]

    stock.delete()
    assert client.post(refresh_url).status_code == 302
    page = client.get(url)
    component, parent = page.context["sequence_steps"]
    assert [step.item_type_id for step in page.context["steps"]] == [2, 1]
    assert component.pk == retained.pk and not component.historical
    assert b'id="retained-step-2"' not in page.content
    assert page.context["multibuy"] == "Raw input 6"


def test_refresh_preserves_completed_subjobs_when_stock_covers_the_step_and_is_used_later(
    user, source, types, assigned_facility, client
):
    add_recipe(types, 1, {2: 2})
    add_recipe(types, 2, {5: 3})
    plan = create_plan(user, 1, 1, default_me=0)
    component = plan.steps.get(item_type_id=2)
    job = make_job(user, source, blueprint_type_id=102, product_type_id=2, status="delivered")
    allocate_job(user, job.pk, component.pk)
    stock = ManualStock.objects.create(
        source=InventorySource.objects.create(user=user, kind="manual", name="Stock"),
        item_type=types[2], facility=assigned_facility, quantity=2,
    )
    client.force_login(user)
    refresh_url = reverse("aa_industry_planner:refresh_plan", args=[plan.pk])
    url = reverse("aa_industry_planner:plan", args=[plan.pk])
    assert client.post(refresh_url).status_code == 302
    page = client.get(url)
    assert [step.item_type_id for step in page.context["steps"]] == [1]
    (entry,) = page.context["job_history"]
    assert entry.historical and entry.job_id == job.pk and entry.step_id == component.pk
    assert b"Completed job history" in page.content and b"Earlier calculation" in page.content
    assert page.context["multibuy"] == ""

    # The delivered output is consumed by a new parent job before the next refresh.
    stock.delete()
    parent_job = make_job(user, source, job_id=456, runs=1, status="delivered")
    allocate_job(user, parent_job.pk, plan.steps.get(item_type_id=1).pk)
    assert client.post(refresh_url).status_code == 302
    page = client.get(url)
    assert {entry.job_id for entry in page.context["job_history"]} == {job.pk, parent_job.pk}
    assert page.context["multibuy"] == ""
    revived = next(step for step in page.context["steps"] if step.item_type_id == 2)
    assert revived.pk == component.pk and not revived.completed_quantity
    assert not revived.allocations.all()
    assert b"#job-history" in client.get(reverse("aa_industry_planner:jobs")).content


def test_refresh_releases_incompatible_links_but_never_deletes_jobs(
    user, source, recipes, facility
):
    assignment = FacilityAssignment.objects.create(
        user=user, activity="manufacturing", service=facility
    )
    production = create_plan(user, 1, 2, use_inventory=False)
    job = make_job(user, source)
    allocate_job(user, job.pk, production.steps.get(item_type_id=1).pk)
    assignment.service = another_service(facility)
    assignment.save()
    _, detached = refresh_plan(user, production.pk)
    assert detached == 1
    assert IndustryJob.objects.filter(pk=job.pk, status="active").exists()
    job.refresh_from_db()
    assert not hasattr(job, "allocation")


def test_failed_refresh_preserves_the_previous_snapshot_and_settings(user, recipes, facility):
    FacilityAssignment.objects.create(user=user, activity="manufacturing", service=facility)
    production = create_plan(user, 1, 10, use_inventory=False, blueprint_overrides={2: (2, 4)})
    old_snapshot = production.snapshot
    structure = facility.facility
    structure.structure_type = recipes[1]  # An invalid hull in current configuration.
    structure.save()
    with pytest.raises(PlanningError):
        refresh_plan(user, production.pk, default_me=0, blueprint_overrides={2: (0, 0)})
    production.refresh_from_db()
    assert production.snapshot == old_snapshot
    assert production.default_material_efficiency == 10
    assert production.refreshed_at is None
    assert production.blueprint_overrides.get().material_efficiency == 2


def test_apply_blueprint_settings_accepts_zero_and_blank_inheritance(user, client, recipes):
    production = create_plan(user, 1, 100, use_inventory=False)
    client.force_login(user)
    response = client.post(
        reverse("aa_industry_planner:refresh_plan", args=[production.pk]),
        blueprint_payload(production, me=8, te=16, overrides={2: (0, 0), 3: (None, 4)}),
    )
    assert response.status_code == 302
    production.refresh_from_db()
    root = production.snapshot["nodes"]["1"]["context"]
    assert (root["me"], root["te"]) == (8, 16)
    assert production.snapshot["nodes"]["2"]["context"]["me"] == 0
    assert production.snapshot["nodes"]["3"]["context"]["me"] == 8
    assert production.snapshot["nodes"]["3"]["context"]["te"] == 4
    assert set(production.blueprint_overrides.values_list("item_type_id", flat=True)) == {2, 3}
    response = client.post(
        reverse("aa_industry_planner:refresh_plan", args=[production.pk]),
        blueprint_payload(production, me=6, te=12),
    )
    assert response.status_code == 302
    production.refresh_from_db()
    assert not production.blueprint_overrides.exists()
    assert production.snapshot["nodes"]["2"]["context"]["me"] == 6


def test_blueprint_run_cap_is_saved_used_in_drilldown_and_clearable(user, client, types):
    add_recipe(types, 1, {2: 3})
    add_recipe(types, 2, {3: 1})
    production = create_plan(user, 1, 5, use_inventory=False)
    client.force_login(user)
    url = reverse("aa_industry_planner:refresh_plan", args=[production.pk])

    response = client.post(url, blueprint_payload(production, overrides={1: (None, 0, 3)}))
    assert response.status_code == 302
    production.refresh_from_db()
    assert production.blueprint_overrides.get(item_type_id=1).max_runs_per_job == 3
    assert production.steps.get(item_type_id=1).details["batches"] == [3, 2]
    assert production.steps.get(item_type_id=2).details["batches"] == [15]

    response = client.get(reverse("aa_industry_planner:plan_drilldown", args=[production.pk]))
    rows = {row["id"]: row for row in response.context["drilldown"]["steps"]}
    assert dict(rows[1]["batch_counts"]) == {3: 1, 2: 1}
    assert dict(rows[2]["batch_counts"]) == {15: 1}

    assert client.post(url).status_code == 302
    # An older ME/TE-only submission leaves the separate cap in place.
    response = client.post(url, blueprint_payload(production, overrides={1: (None, 0)}))
    assert response.status_code == 302
    production.refresh_from_db()
    assert production.steps.get(item_type_id=1).details["batches"] == [3, 2]

    response = client.post(url, blueprint_payload(production, overrides={1: (None, 0, None)}))
    assert response.status_code == 302
    override = production.blueprint_overrides.get(item_type_id=1)
    assert override.max_runs_per_job is None and override.time_efficiency == 0
    assert production.steps.get(item_type_id=1).details["batches"] == [5]
    assert production.steps.get(item_type_id=2).details["batches"] == [14]


@pytest.mark.parametrize(
    "problem",
    [
        "out_of_range",
        "zero_run_cap",
        "fractional_run_cap",
        "foreign_item",
        "missing_row",
        "duplicate_row",
    ],
)
def test_invalid_blueprint_edits_cannot_change_a_plan(user, client, recipes, problem):
    production = create_plan(user, 1, 10, use_inventory=False)
    snapshot = production.snapshot
    data = blueprint_payload(production)
    if problem == "out_of_range":
        data["blueprints-0-material_efficiency"] = 11
    elif problem == "zero_run_cap":
        data["blueprints-0-max_runs_per_job"] = 0
    elif problem == "fractional_run_cap":
        data["blueprints-0-max_runs_per_job"] = 2.5
    elif problem == "foreign_item":
        data["blueprints-0-item_type_id"] = 5
    elif problem == "missing_row":
        data["blueprints-TOTAL_FORMS"] = 0
    else:
        data["blueprints-0-item_type_id"] = data["blueprints-1-item_type_id"]
    client.force_login(user)
    response = client.post(reverse("aa_industry_planner:refresh_plan", args=[production.pk]), data)
    assert response.status_code == 200
    assert b' data-panel-cookie="aip_blueprints" open>' in response.content
    production.refresh_from_db()
    assert production.snapshot == snapshot
    assert production.refreshed_at is None


def test_refresh_is_post_only_owner_scoped_and_unavailable_for_archived_plans(
    user, other_user, client, recipes
):
    own = create_plan(user, 1, 1)
    other = create_plan(other_user, 1, 1)
    client.force_login(user)
    own_url = reverse("aa_industry_planner:refresh_plan", args=[own.pk])
    assert client.get(own_url).status_code == 405
    assert (
        client.post(reverse("aa_industry_planner:refresh_plan", args=[other.pk])).status_code == 404
    )
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(user)
    assert strict.post(own_url).status_code == 403
    own.archived = True
    own.save()
    assert client.post(own_url).status_code == 404


def test_remove_one_archived_plan_preserves_jobs_and_other_plans(user, source, client, recipes):
    active = create_plan(user, 1, 1)
    archived = create_plan(user, 1, 2)
    job = make_job(user, source)
    allocate_job(user, job.pk, archived.steps.get(item_type_id=1).pk)
    archived.archived = True
    archived.save()
    client.force_login(user)
    url = reverse("aa_industry_planner:delete_archived_plan", args=[archived.pk])
    assert client.get(url).status_code == 200
    assert ProductionPlan.objects.filter(pk=archived.pk).exists()
    assert client.post(url).status_code == 302
    assert not ProductionPlan.objects.filter(pk=archived.pk).exists()
    assert ProductionPlan.objects.filter(pk=active.pk).exists()
    assert IndustryJob.objects.filter(pk=job.pk).exists()
    assert not PlanBlueprintOverride.objects.filter(plan_id=archived.pk).exists()


def test_remove_all_archived_plans_is_owner_scoped_and_keeps_active_plans(
    user, other_user, client, recipes
):
    active = create_plan(user, 1, 1)
    for owner in [user, user, other_user]:
        p = create_plan(owner, 1, 1)
        p.archived = True
        p.save()
    client.force_login(user)
    assert client.post(reverse("aa_industry_planner:delete_archived_plans")).status_code == 302
    assert list(ProductionPlan.objects.filter(user=user).values_list("pk", flat=True)) == [
        active.pk
    ]
    assert ProductionPlan.objects.filter(user=other_user, archived=True).count() == 1
    assert (
        client.post(
            reverse("aa_industry_planner:delete_archived_plan", args=[active.pk])
        ).status_code
        == 404
    )
    other = ProductionPlan.objects.get(user=other_user)
    assert (
        client.post(
            reverse("aa_industry_planner:delete_archived_plan", args=[other.pk])
        ).status_code
        == 404
    )
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(user)
    assert strict.post(reverse("aa_industry_planner:delete_archived_plans")).status_code == 403


def test_family_assignments_override_broad_ships_then_catch_all(user, recipes, facility):
    ships = another_service(facility, 2)
    small = another_service(facility, 3)
    components = another_service(facility, 4)
    category, _ = ItemCategory.objects.get_or_create(id=17, defaults={"name": "Material"})
    group, _ = ItemGroup.objects.get_or_create(
        id=873, defaults={"name": "Capital Components", "category": category}
    )
    recipes[3].group = group
    recipes[3].save()
    FacilityAssignment.objects.create(user=user, activity="manufacturing", service=facility)
    broad = FacilityAssignment.objects.create(
        user=user, activity="manufacturing", bonus_family=3, service=ships
    )
    specific = FacilityAssignment.objects.create(
        user=user, activity="manufacturing", bonus_family=5, service=small
    )
    FacilityAssignment.objects.create(
        user=user, activity="manufacturing", bonus_family=13, service=components
    )
    assert specific.scope_key == BONUS_SCOPE_OFFSET + 5
    result, _ = calculate(user, 1, 10)
    assert result.nodes[1].context.service_id == small.pk
    assert result.nodes[3].context.service_id == components.pk
    specific.delete()
    result, _ = calculate(user, 1, 10)
    assert result.nodes[1].context.service_id == ships.pk
    broad.delete()
    result, _ = calculate(user, 1, 10)
    assert result.nodes[1].context.service_id == facility.pk


def test_assignment_form_uses_bonus_families_and_preserves_an_empty_catch_all(
    user, client, facility
):
    client.force_login(user)
    form = AssignmentForm(user=user)
    assert "item_group" not in form.fields
    assert "bonus_family" in form.fields
    for family in [5, ""]:
        response = client.post(
            reverse("aa_industry_planner:configuration"),
            {
                "form": "assignment",
                "activity": "manufacturing",
                "bonus_family": family,
                "service": facility.pk,
            },
        )
        assert response.status_code == 302
    assert FacilityAssignment.objects.filter(user=user, scope_key=0).exists()
    assert FacilityAssignment.objects.filter(user=user, bonus_family=5).exists()
    invalid = FacilityAssignment(
        user=user, activity="manufacturing", bonus_family=18, service=facility
    )
    with pytest.raises(ValidationError):
        invalid.full_clean()


def test_reaction_family_selects_the_matching_reactor_location(user, recipes, facility):
    category, _ = ItemCategory.objects.get_or_create(id=4, defaults={"name": "Material"})
    group, _ = ItemGroup.objects.get_or_create(
        id=428, defaults={"name": "Intermediate Materials", "category": category}
    )
    recipes[4].group = group
    recipes[4].save()
    service = another_service(facility, activity="reaction")
    FacilityAssignment.objects.create(
        user=user, activity="reaction", bonus_family=18, service=service
    )
    result, _ = calculate(user, 1, 10)
    assert result.nodes[4].context.service_id == service.pk
    assert (result.nodes[4].context.me, result.nodes[4].context.te) == (0, 0)


def test_migration_preserves_saved_plan_efficiencies_without_changing_snapshots(user, recipes):
    snapshot = {
        "inventory_used": False,
        "nodes": {
            "1": {"recipe": {"activity": "manufacturing"}, "context": {"me": 2, "te": 4}},
            "4": {"recipe": {"activity": "reaction"}, "context": {"me": 0, "te": 0}},
        },
    }
    production = ProductionPlan.objects.create(
        user=user, item_type=recipes[1], quantity=1, snapshot=snapshot
    )
    migration = import_module(
        "aa_industry_planner.migrations.0005_remove_itempolicy_material_efficiency_and_more"
    )
    migration.preserve_saved_blueprints(apps, SimpleNamespace(connection=connection))
    production.refresh_from_db()
    assert production.snapshot == snapshot
    assert not production.use_inventory
    row = production.blueprint_overrides.get()
    assert (row.item_type_id, row.material_efficiency, row.time_efficiency) == (1, 2, 4)
