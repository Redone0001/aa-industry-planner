from types import SimpleNamespace

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from aa_industry_planner.models import Asset, InventorySource, ManualStock, UserPreferences
from aa_industry_planner.services.jobs import reconcile_jobs, update_progress
from aa_industry_planner.services.planning import create_plan, create_plan_for_targets, refresh_plan
from aa_industry_planner.services.readiness import JobInputs, annotate_steps, multibuy_text
from tests.conftest import add_recipe
from tests.test_services import make_job


def test_plan_shows_finish_estimate_before_step_counts_and_keeps_deliveries(user, source, types, client):
    add_recipe(types, 1, {2: 1, 3: 1}, seconds=500)
    add_recipe(types, 2, {5: 1}, seconds=75)
    add_recipe(types, 3, {5: 1}, seconds=20)
    UserPreferences.objects.create(user=user, manufacturing_slots=2)
    plan = create_plan(user, 1, 2, use_inventory=False, default_te=0)
    make_job(user, source, job_id=201, blueprint_type_id=102, product_type_id=2, status="ready")
    make_job(user, source, job_id=202, runs=1)
    client.force_login(user)
    page = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    assert page.context["progress"] == {"total": 3, "completed": 1, "in_jobs": 1, "waiting": 1}
    assert page.context["jobs_to_deliver"] == 1
    assert page.content.index(b"Estimated finish") < page.content.index(
        b"1 of 3 production steps complete"
    )
    assert b'aria-valuemax="3" aria-valuenow="1"' in page.content
    assert b'aria-valuetext="1 of 3 production steps complete, 1 in jobs, 1 waiting"' in page.content
    assert b"1 job to deliver" in page.content
    assert b"aip-note alert alert-info" not in page.content
    summaries = [
        block.split(b"</summary>", 1)[0]
        for block in page.content.split(b'<summary class="aip-step-summary">')[1:]
    ]
    assert any(b'data-copy-name-button aria-label="Copy Component A"' in row for row in summaries)
    assert b'data-copy-name-button aria-label="Copy Final product"' in summaries[-1]


def test_step_summary_groups_only_the_runs_still_to_start(user, source, types, client):
    add_recipe(types, 1, {5: 1}, quantity=200, activity="reaction")
    UserPreferences.objects.create(user=user, reaction_runs=50)
    plan = create_plan(user, 1, 184_800, use_inventory=False)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[plan.pk])

    # Installed job sizes can differ from the saved plan's 50-run batches.
    make_job(user, source, job_id=201, activity_id=11, runs=360, status="ready")
    make_job(user, source, job_id=202, activity_id=11, runs=50)
    page = client.get(url).content.decode()
    summary, details = page.split('<summary class="aip-step-summary">')[1].split("</summary>", 1)
    assert "To start · 10 × 50 runs, 1 × 14 runs" in strip_tags(summary)
    assert "19 planned jobs" in details and "11 unstarted jobs" in details
    assert "18 × 50 runs, 1 × 24 runs" in strip_tags(details)
    assert "50, 50, 50" not in details

    make_job(user, source, job_id=203, activity_id=11, runs=446, status="delivered")
    make_job(user, source, job_id=204, activity_id=11, runs=50)
    for view in ("plan", "plan_drilldown"):
        page = client.get(reverse(f"aa_industry_planner:{view}", args=[plan.pk])).content.decode()
        assert "To start · 1 × 18 runs" in strip_tags(page)
        assert "18 × 50 runs, 1 × 24 runs" in strip_tags(page)


def test_jobs_to_start_keep_stock_counted_after_a_downstream_job_started(
    user, source, types, client, assigned_facility
):
    add_recipe(types, 1, {2: 1})
    add_recipe(types, 2, {5: 1})
    make_job(user, source, runs=1)
    ManualStock.objects.create(
        source=InventorySource.objects.create(user=user, kind="manual", name="Stock"),
        item_type=types[2],
        facility=assigned_facility,
        quantity=1,
    )
    plan = create_plan(user, 1, 4, blueprint_overrides={2: (None, None, 2)})
    client.force_login(user)
    # Three final runs still need components. One component is already in stock.
    for view in ("plan", "plan_drilldown"):
        page = client.get(reverse(f"aa_industry_planner:{view}", args=[plan.pk])).content.decode()
        summary = page.split('<summary class="aip-step-summary">')[1].split("</summary>", 1)[0]
        assert "Component A" in summary
        assert "To start · 1 × 2 runs" in strip_tags(summary)
        assert "1 × 1 run" not in summary
    queue = client.get(reverse("aa_industry_planner:production_queue"))
    assert queue.context["multibuy"] == "Raw input 2"


def test_two_oversize_jobs_automatically_cover_98_units_without_completing_them(
    user, source, recipes, client
):
    production = create_plan(user, 1, 98, use_inventory=False)
    first = make_job(user, source, job_id=201, runs=50)
    second = make_job(user, source, job_id=202, runs=50)
    client.force_login(user)
    response = client.get(reverse("aa_industry_planner:plan", args=[production.pk]))
    step = production.steps.get(item_type_id=1)
    assert step.allocations.count() == 2
    assert sum(step.allocations.values_list("quantity", flat=True)) == 98
    assert step.ongoing_quantity == 98 and step.ongoing_progress == 100
    assert step.completed_quantity == 0 and step.progress == 0
    assert b"100% ongoing" in response.content
    assert b"50 output units" in response.content
    assert b"2 linked jobs" in response.content
    assert b"No jobs left to start" in response.content
    assert "To start ·" not in response.content.decode()
    graph = {n["id"]: n for n in response.context["dependency_graph"]["nodes"]}
    assert graph[1]["state"] == "active" and graph[1]["ongoing"] == 100
    assert set(graph) == {1} and graph[1]["output"] == 0
    assert response.context["dependency_graph"]["edges"] == []
    assert not response.context["tree"]["children"]
    second.status = "ready"
    second.save()
    update_progress(user)
    step.refresh_from_db()
    assert step.completed_quantity == 50 and step.ongoing_quantity == 48
    assert step.progress + step.ongoing_progress == 100
    first.status = "delivered"
    first.save()
    update_progress(user)
    step.refresh_from_db()
    assert step.progress == 100 and step.ongoing_progress == 0


def test_cancelled_or_unauthorized_jobs_do_not_count_as_ongoing(user, source, recipes):
    production = create_plan(user, 1, 98, use_inventory=False)
    job = make_job(user, source, runs=100)
    reconcile_jobs(user)
    step = production.steps.get(item_type_id=1)
    assert step.ongoing_progress == 100
    source.enabled = False
    source.save()
    update_progress(user)
    step.refresh_from_db()
    assert step.ongoing_quantity == step.completed_quantity == 0
    source.enabled = True
    source.save()
    job.status = "cancelled"
    job.save()
    reconcile_jobs(user)
    assert not step.allocations.exists()
    replacement = make_job(user, source, job_id=456, runs=100)
    reconcile_jobs(user)
    assert replacement.allocation.step_id == step.pk


def test_explicit_unlink_stays_unlinked_and_manual_relink_reenables_matching(
    user, source, recipes, client
):
    production = create_plan(user, 1, 2)
    job = make_job(user, source)
    reconcile_jobs(user)
    step = production.steps.get(item_type_id=1)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[production.pk])
    client.post(reverse("aa_industry_planner:unlink_job", args=[job.allocation.pk]))
    client.get(url)
    assert not step.allocations.exists()
    job.refresh_from_db()
    assert job.auto_link_disabled
    client.post(
        reverse("aa_industry_planner:link_job", args=[production.pk]),
        {"step": step.pk, "job": job.pk},
    )
    job.refresh_from_db()
    assert not job.auto_link_disabled and job.allocation.step_id == step.pk


def test_checklist_is_private_persistent_and_does_not_affect_production(
    user, other_user, recipes, client
):
    production = create_plan(user, 1, 10, use_inventory=False)
    client.force_login(user)
    url = reverse("aa_industry_planner:check_plan_item", args=[production.pk, 1])
    before = [(s.item_type_id, s.runs, s.output_quantity) for s in production.steps.all()]
    assert client.get(url).status_code == 405
    assert client.post(url, {"checked": "on"}, HTTP_ACCEPT="application/json").json()["checked"]
    refresh_plan(user, production.pk)
    assert production.checklist.get(item_type_id=1).checked
    assert before == [(s.item_type_id, s.runs, s.output_quantity) for s in production.steps.all()]
    page = client.get(reverse("aa_industry_planner:plan", args=[production.pk]))
    assert all(s.completed_quantity == 0 for s in page.context["steps"])
    assert next(n for n in page.context["dependency_graph"]["nodes"] if n["id"] == 1)["checked"]
    assert (
        client.post(
            reverse("aa_industry_planner:check_plan_item", args=[production.pk, 999]),
            {"checked": "on"},
        ).status_code
        == 404
    )
    client.force_login(other_user)
    assert client.post(url, {"checked": "on"}).status_code == 404
    client.force_login(user)
    assert not client.post(url, {}, HTTP_ACCEPT="application/json").json()["checked"]
    production.archived = True
    production.save()
    assert client.post(url, {"checked": "on"}).status_code == 404


def step(item, materials, *, locations=(10,), destination=10, completed=0, ongoing=0):
    return SimpleNamespace(
        item_type_id=item,
        details={
            "materials": materials,
            "context": {"stock_location_ids": locations, "structure_id": destination},
        },
        progress=completed,
        ongoing_quantity=ongoing,
    )


def test_readiness_requires_all_inputs_and_reserves_shared_stock_once():
    first, second, blocked = step(1, {"5": 8}), step(2, {"5": 8}), step(3, {"5": 1, "6": 1})
    annotate_steps([blocked, first, second], {5: {10: 8, 99: 100}}, checked={1})
    assert blocked.state == "blocked"
    assert first.state == "ready" and first.checked
    assert second.state == "blocked"
    assert not first.needs_haul


def test_ready_storage_is_marked_for_hauling_and_running_output_is_not_stock():
    active = step(1, {"5": 8}, ongoing=8)
    consumer = step(2, {"1": 8})
    storage = step(3, {"5": 8}, locations=(10, 20))
    annotate_steps([active, consumer, storage], {5: {20: 8}})
    assert active.state == "active" and consumer.state == "blocked"
    assert storage.state == "ready" and storage.needs_haul
    active.progress, active.ongoing_quantity = 100, 0
    annotate_steps([active, consumer], {})
    assert active.state == "complete" and consumer.state == "blocked"


def test_finished_output_is_reserved_once_at_eligible_locations():
    wrong_location = step(1, {"5": 8})
    missing_input = step(2, {"5": 1, "6": 1}, locations=(10, 20))
    first = step(3, {"5": 8}, locations=(10, 20))
    second = step(4, {"5": 8}, locations=(10, 20))
    annotate_steps(
        [wrong_location, missing_input, first, second],
        {},
        job_inputs=JobInputs(awaiting_delivery={5: {20: 8}}),
    )
    assert wrong_location.state == missing_input.state == second.state == "blocked"
    assert first.state == "ready" and first.needs_haul
    assert first.state_label == "Ready to craft · deliver inputs"


def test_running_output_is_shared_after_steps_that_can_start():
    wrong_location = step(1, {"5": 8})
    other_shortage = step(2, {"5": 8, "7": 1}, locations=(10, 20))
    competing = step(3, {"5": 8, "6": 1}, locations=(10, 20))
    first = step(4, {"5": 8}, locations=(10, 20))
    second = step(7, {"5": 8}, locations=(10, 20))
    ready = step(8, {"6": 1})
    annotate_steps(
        [wrong_location, other_shortage, competing, first, second, ready],
        {6: {10: 1}},
        job_inputs=JobInputs(running={5: {20: 8}}),
    )
    assert ready.state == "ready"
    assert (first.state, first.state_label) == ("waiting", "Waiting for jobs")
    assert all(row.state == "blocked" for row in (wrong_location, other_shortage, competing, second))


def test_running_output_reserved_for_a_separate_target_is_not_available_to_its_parent(
    user, source, types, assigned_facility, client
):
    add_recipe(types, 1, {2: 2})
    add_recipe(types, 2, {5: 1})
    production = create_plan_for_targets(user, {1: 1, 2: 2}, use_inventory=False, default_me=0)
    job = make_job(user, source, blueprint_type_id=102, product_type_id=2, runs=2)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[production.pk])
    assert client.get(url).context["tree"]["item"]["state_label"] == "Missing inputs"
    job.runs = 4
    job.save(update_fields=["runs"])
    assert client.get(url).context["tree"]["item"]["state_label"] == "Waiting for jobs"


@pytest.mark.parametrize("corporation_job", [False, True])
def test_downstream_readiness_uses_finished_output_and_inventory(
    user, source, types, assigned_facility, client, corporation_job
):
    add_recipe(types, 1, {2: 3, 5: 2})
    add_recipe(types, 2, {4: 1})
    production = create_plan(user, 1, 1, use_inventory=False, default_me=0)
    job = make_job(user, source, blueprint_type_id=102, product_type_id=2, runs=1)
    manual = InventorySource.objects.create(user=user, kind="manual", name="Stock")
    ManualStock.objects.create(
        source=manual, item_type=types[2], facility=assigned_facility, quantity=1
    )
    client.force_login(user)
    plan_url = reverse("aa_industry_planner:plan", args=[production.pk])
    queue_url = reverse("aa_industry_planner:production_queue")

    raw_input = ManualStock.objects.create(
        source=manual, item_type=types[5], facility=assigned_facility, quantity=2
    )
    assert client.get(plan_url).context["tree"]["item"]["state_label"] == "Missing inputs"
    job.runs = 2
    job.save(update_fields=["runs"])
    waiting = client.get(plan_url)
    assert waiting.context["tree"]["item"]["state_label"] == "Waiting for jobs"
    graph = {node["id"]: node for node in waiting.context["dependency_graph"]["nodes"]}
    assert graph[1]["state"] == "waiting" and graph[2]["state"] == "active"
    assert b'data-state="waiting">Waiting for jobs</span>' in waiting.content
    assert not client.get(queue_url).context["ready"]

    raw_input.quantity = 1
    raw_input.save(update_fields=["quantity"])
    assert client.get(plan_url).context["tree"]["item"]["state_label"] == "Missing inputs"
    raw_input.quantity = 2
    raw_input.save(update_fields=["quantity"])

    job.status = "ready"
    job.save(update_fields=["status"])
    ready = client.get(plan_url)
    assert ready.context["tree"]["item"]["state_label"] == "Ready to craft · deliver inputs"
    root = next(step for step in ready.context["steps"] if step.item_type_id == 1)
    component = next(row for row in root.input_inventory if row["type_id"] == 2)
    assert (component["in_stock"], component["job_output"], component["missing"]) == (1, 2, 0)
    graph = {node["id"]: node for node in ready.context["dependency_graph"]["nodes"]}
    assert graph[1]["state"] == "ready"
    queue = client.get(queue_url)
    (batch,) = queue.context["ready"]
    assert batch["step"].item_type_id == 1 and batch["needs_delivery"]
    assert queue.context["delivery"][0]["jobs"] == [job]

    raw_input.quantity = 1
    raw_input.save(update_fields=["quantity"])
    assert client.get(plan_url).context["tree"]["item"]["state"] == "blocked"
    assert not client.get(queue_url).context["ready"]

    delivered_at = timezone.now()
    asset_source = source
    if corporation_job:
        user.user_permissions.add(Permission.objects.get(codename="use_corporation_data"))
        asset_source = InventorySource.objects.create(
            user=user, kind="corporation", name="Corp", owner_id=98000001, token=source.token
        )
        source.assets_modified_at = delivered_at
        source.save(update_fields=["assets_modified_at"])
        job.corporation_asset_source = asset_source
    asset_source.assets_modified_at = delivered_at - timezone.timedelta(minutes=10)
    # A fresh worker run can still read an older cached asset snapshot.
    asset_source.last_assets_sync = delivered_at + timezone.timedelta(minutes=1)
    asset_source.save(update_fields=["assets_modified_at", "last_assets_sync"])
    job.status = "delivered"
    job.completed_date = delivered_at
    job.save(update_fields=["status", "completed_date", "corporation_asset_source"])
    assert client.get(plan_url).context["tree"]["item"]["state"] == "blocked"
    assert not client.get(queue_url).context["ready"]

    raw_input.quantity = 2
    raw_input.save(update_fields=["quantity"])
    assert client.get(plan_url).context["tree"]["item"]["state_label"] == "Ready to craft"
    queue = client.get(queue_url)
    (batch,) = queue.context["ready"]
    assert not batch["needs_delivery"] and not queue.context["delivery"]

    asset_source.assets_modified_at = delivered_at + timezone.timedelta(minutes=1)
    asset_source.save(update_fields=["assets_modified_at"])
    assert client.get(plan_url).context["tree"]["item"]["state"] == "blocked"
    assert not client.get(queue_url).context["ready"]
    Asset.objects.create(
        source=asset_source,
        item_id=42,
        type_id=2,
        location_id=assigned_facility.structure_id,
        quantity=2,
    )
    assert client.get(plan_url).context["tree"]["item"]["state_label"] == "Ready to craft"
    (batch,) = client.get(queue_url).context["ready"]
    assert not batch["needs_delivery"]


def test_readiness_updates_from_latest_stock_without_recalculating_plan(
    user, recipes, assigned_facility, client
):
    production = create_plan(user, 1, 10, use_inventory=False)
    source = InventorySource.objects.create(user=user, kind="manual", name="Stock")
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[production.pk])
    assert all(s.state == "blocked" for s in client.get(url).context["steps"])
    # Both manufacturing components need type 4. Supply the first one only.
    first = production.steps.filter(activity="manufacturing").exclude(item_type_id=1).first()
    stock = ManualStock.objects.create(
        source=source,
        item_type=recipes[4],
        quantity=first.details["materials"]["4"],
        facility=assigned_facility,
    )
    steps = client.get(url).context["steps"]
    states = {s.item_type_id: s.state for s in steps}
    assert states[first.item_type_id] == "ready"
    assert sorted(states.values()) == ["blocked", "blocked", "blocked", "ready"]
    shared_inputs = {
        s.item_type_id: row
        for s in steps
        for row in s.input_inventory
        if row["type_id"] == 4
    }
    ready = shared_inputs.pop(first.item_type_id)
    assert ready["at_production"] == ready["required"] == stock.quantity
    assert ready["missing"] == 0 and not ready["stock_elsewhere"]
    (blocked,) = shared_inputs.values()
    assert blocked["in_stock"] == stock.quantity and blocked["missing"] == blocked["required"]
    source.include_in_planning = False
    source.save()
    assert all(s.state == "blocked" for s in client.get(url).context["steps"])
    assert stock.quantity > 0


def test_multibuy_uses_net_shortages_and_plain_integer_quantities(user, recipes, client):
    production = create_plan(user, 1, 1000, use_inventory=False)
    client.force_login(user)
    response = client.get(reverse("aa_industry_planner:plan", args=[production.pk]))
    inputs = response.context["inputs"]
    assert response.context["multibuy"] == f"Raw input {inputs[0]['missing']}"
    assert b"Copy buy all" in response.content and b"Copy unchecked" in response.content
    assert (
        multibuy_text(
            [
                {"name": "Zydrine", "missing": 1250000},
                {"name": "Isogen", "missing": 10},
                {"name": "Nocxium", "missing": 0},
            ]
        )
        == "Isogen 10\nZydrine 1250000"
    )


def test_buy_list_can_show_stocked_inputs_without_copying_them(user, types, client, assigned_facility):
    add_recipe(types, 1, {2: 1, 3: 4, 5: 6})
    add_recipe(types, 2, {5: 1})
    stock = InventorySource.objects.create(user=user, kind="manual", name="Stock")
    ManualStock.objects.create(
        source=stock, item_type=types[3], quantity=4, facility=assigned_facility
    )
    plan = create_plan(user, 1, 1, default_me=0)
    client.force_login(user)
    response = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    assert [(row["type_id"], row["required"], row["missing"]) for row in response.context["buy_inputs"]] == [
        (3, 4, 0),
        (5, 7, 7),
    ]
    assert b'data-buy-filter="missing" aria-pressed="true"' in response.content
    assert b'data-buy-row data-review-item="3" hidden' in response.content
    assert b'data-buy-row data-review-item="5" data-buy-line="Raw input 7"' in response.content
    assert response.context["multibuy"] == "Raw input 7"


def test_plan_only_counts_inputs_for_unstarted_batches(
    user, source, types, client, assigned_facility
):
    add_recipe(types, 1, {2: 2, 3: 1})
    add_recipe(types, 2, {4: 3, 5: 2})
    add_recipe(types, 3, {5: 3})
    stock = ManualStock.objects.create(
        source=InventorySource.objects.create(user=user, kind="manual", name="Stock"),
        item_type=types[5],
        quantity=2,
        facility=assigned_facility,
    )
    plan = create_plan(user, 1, 1, default_me=0)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[plan.pk])

    assert client.get(url).context["multibuy"] == "Raw input 5\nShared material 6"

    job = make_job(user, source, blueprint_type_id=102, product_type_id=2, runs=1)
    page = client.get(url)
    assert {(row["type_id"], row["required"], row["missing"]) for row in page.context["buy_inputs"]} == {
        (4, 3, 3),
        (5, 5, 5),
    }
    assert page.context["multibuy"] == "Raw input 5\nShared material 3"
    branches = {branch["item"]["id"]: branch for branch in page.context["tree"]["children"]}
    assert branches[2]["item"]["state"] == "active"
    assert branches[2]["item"]["output"] == 1
    assert {child["item"]["id"]: child["edge_quantity"] for child in branches[2]["children"]} == {
        4: 3,
        5: 2,
    }
    steps = {step.item_type_id: step for step in page.context["steps"]}
    assert steps[2].remaining_materials == {"4": 3, "5": 2}
    assert {row["name"]: row["required"] for row in steps[2].input_inventory} == {
        "Raw input": 2,
        "Shared material": 3,
    }

    stock.quantity = 3
    stock.save(update_fields=["quantity"])
    refresh_plan(user, plan.pk)
    page = client.get(url)
    assert page.context["multibuy"] == "Raw input 2\nShared material 3"
    graph = {node["id"]: node for node in page.context["dependency_graph"]["nodes"]}
    assert graph[5]["required"] == 5 and graph[5]["stock"] == 3
    assert sum(pile["quantity"] for pile in graph[5]["stock_locations"]) == 3

    make_job(user, source, job_id=124, blueprint_type_id=102, product_type_id=2, runs=1)
    page = client.get(url)
    branches = {branch["item"]["id"]: branch for branch in page.context["tree"]["children"]}
    assert branches[2]["item"]["ongoing"] == 100 and branches[2]["item"]["output"] == 0
    assert not branches[2]["children"]
    assert [(child["item"]["id"], child["edge_quantity"]) for child in branches[3]["children"]] == [
        (5, 3),
    ]
    assert {(edge["source"], edge["target"]) for edge in page.context["dependency_graph"]["edges"]} == {
        (1, 2), (1, 3), (3, 5),
    }
    step = next(step for step in page.context["steps"] if step.item_type_id == 2)
    step_html = page.content.split(f'id="step-{step.position}"'.encode(), 1)[1]
    assert b"No materials still required for this step." in step_html.split(b"</details>", 1)[0]
    assert page.context["multibuy"] == "Raw input 2"
    assert [row["type_id"] for row in page.context["buy_inputs"]] == [5]
    assert b'data-buy-line="Raw input 2"' in page.content

    job.status = "ready"
    job.save(update_fields=["status"])
    assert client.get(url).context["multibuy"] == "Raw input 2"

    make_job(user, source, job_id=456, runs=1, status="delivered")
    page = client.get(url)
    assert not page.context["buy_inputs"]
    assert page.context["multibuy"] == ""
    assert b"All input materials are covered." in page.content
    plan.refresh_from_db()
    assert plan.snapshot["nodes"]["5"]["required"] == 7


def test_buy_list_rechecks_assets_without_deducting_installed_inputs_twice(
    user, source, types, client, assigned_facility
):
    add_recipe(types, 1, {5: 10})
    plan = create_plan(user, 1, 2, default_me=0)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan", args=[plan.pk])
    assert client.get(url).context["multibuy"] == "Raw input 20"

    asset = Asset.objects.create(
        source=source, item_id=42, type_id=5, location_id=assigned_facility.structure_id, quantity=16
    )
    source.assets_modified_at = timezone.now()
    source.save(update_fields=["assets_modified_at"])
    job = make_job(user, source, runs=1)
    # The latest imported pile still includes the ten units installed in this job.
    before = client.get(url)
    assert before.context["multibuy"] == "Raw input 4"
    assert b'data-buy-line="Raw input 4"' in before.content

    job.status = "paused"
    job.save(update_fields=["status"])
    asset.quantity = 6
    asset.save(update_fields=["quantity"])
    source.assets_modified_at = job.start_date + timezone.timedelta(seconds=1)
    source.save(update_fields=["assets_modified_at"])
    assert client.get(url).context["multibuy"] == "Raw input 4"

    asset.quantity = 10
    asset.save(update_fields=["quantity"])
    assert client.get(url).context["multibuy"] == ""
    plan.refresh_from_db()
    assert plan.refreshed_at is None and plan.snapshot["nodes"]["5"]["from_stock"] == 0


def test_live_buy_list_reads_synced_jobs_and_stock_without_refreshing_the_plan(
    user, other_user, source, types, client, assigned_facility
):
    add_recipe(types, 1, {5: 10})
    plan = create_plan(user, 1, 2, default_me=0)
    url = reverse("aa_industry_planner:plan_buy_list", args=[plan.pk])
    client.force_login(other_user)
    assert client.get(url).status_code == 404
    client.force_login(user)
    assert client.post(url).status_code == 405
    detail = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    assert f'data-buy-list-url="{url}"'.encode() in detail.content

    initial = client.get(url)
    assert initial.json()["multibuy"] == "Raw input 20"
    assert 'data-buy-line="Raw input 20"' in initial.json()["html"]
    assert "no-store" in initial["Cache-Control"]
    assert client.get(url, HTTP_IF_NONE_MATCH=initial["ETag"]).status_code == 304

    job = make_job(user, source, runs=1)
    reconcile_jobs(user)
    source.assets_modified_at = job.start_date + timezone.timedelta(seconds=1)
    source.save(update_fields=["assets_modified_at"])
    asset = Asset.objects.create(
        source=source, item_id=42, type_id=5, location_id=assigned_facility.structure_id, quantity=6
    )
    updated = client.get(url, HTTP_IF_NONE_MATCH=initial["ETag"])
    assert updated.status_code == 200 and updated["ETag"] != initial["ETag"]
    assert updated.json()["multibuy"] == "Raw input 4"
    assert 'data-buy-line="Raw input 4"' in updated.json()["html"]

    asset.quantity = 10
    asset.save(update_fields=["quantity"])
    covered = client.get(url, HTTP_IF_NONE_MATCH=updated["ETag"])
    assert covered.json()["multibuy"] == ""
    assert "All input materials are covered" in covered.json()["html"]
    assert client.get(url, HTTP_IF_NONE_MATCH=covered["ETag"]).status_code == 304
    plan.refresh_from_db()
    assert plan.refreshed_at is None and plan.snapshot["nodes"]["5"]["from_stock"] == 0


def test_declaring_stock_after_installation_covers_the_remaining_batch(
    user, source, types, client, assigned_facility
):
    add_recipe(types, 1, {5: 10})
    plan = create_plan(user, 1, 2, default_me=0)
    client.force_login(user)
    inventory = reverse("aa_industry_planner:inventory")
    url = reverse("aa_industry_planner:plan", args=[plan.pk])
    declaration = dict(item_type="5 · Raw input", facility=assigned_facility.pk, quantity=10)
    assert client.post(inventory, declaration).status_code == 302
    make_job(user, source, runs=1)
    assert client.get(url).context["multibuy"] == "Raw input 10"
    # The user confirms another ten units are now on hand after starting the first job.
    assert client.post(inventory, declaration).status_code == 302
    assert client.get(url).context["multibuy"] == ""


def test_skipping_an_unstarted_branch_does_not_discard_its_shared_input_jobs(user, source, types, client):
    add_recipe(types, 1, {2: 1})
    add_recipe(types, 2, {4: 2})
    add_recipe(types, 3, {4: 1})
    add_recipe(types, 4, {5: 10})
    plan = create_plan_for_targets(user, {1: 1, 3: 1}, use_inventory=False, default_me=0)
    make_job(user, source, runs=1)
    make_job(user, source, job_id=124, blueprint_type_id=104, product_type_id=4, runs=1, status="delivered")
    client.force_login(user)
    page = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    # The first target is already in a job. Its skipped component production never used
    # the shared output, which is available to the second target.
    assert page.context["multibuy"] == ""


def test_undelivered_intermediate_job_can_cover_inputs_for_the_unstarted_batch(
    user, source, types, client
):
    add_recipe(types, 1, {2: 1})
    add_recipe(types, 2, {5: 10})
    plan = create_plan(user, 1, 2, use_inventory=False, default_me=0)
    make_job(user, source, runs=1)
    make_job(user, source, job_id=124, blueprint_type_id=102, product_type_id=2, runs=1, status="ready")
    client.force_login(user)
    assert client.get(reverse("aa_industry_planner:plan", args=[plan.pk])).context["multibuy"] == ""


def test_partly_finished_step_needs_only_materials_for_remaining_runs(
    user, recipes, assigned_facility
):
    production = create_plan(user, 1, 98, use_inventory=False)
    step = production.steps.get(item_type_id=1)
    step.completed_quantity = 50
    annotate_steps(
        [step], {2: {assigned_facility.structure_id: 87}, 3: {assigned_facility.structure_id: 130}}
    )
    assert step.state == "ready"
    annotate_steps(
        [step], {2: {assigned_facility.structure_id: 86}, 3: {assigned_facility.structure_id: 130}}
    )
    assert step.state == "blocked"
    annotate_steps(
        [step],
        {2: {assigned_facility.structure_id: 1000}, 3: {assigned_facility.structure_id: 1000}},
        available_services=set(),
    )
    assert step.state == "blocked"


@pytest.mark.parametrize("status", ["active", "ready", "delivered"])
def test_deterministic_job_output_uses_runs_even_when_successful_runs_is_zero(
    user, source, recipes, status
):
    production = create_plan(user, 1, 98, use_inventory=False)
    make_job(user, source, runs=100, successful_runs=0, status=status)
    reconcile_jobs(user)
    step = production.steps.get(item_type_id=1)
    assert step.allocations.count() == 1
    assert (step.ongoing_quantity, step.completed_quantity) == (
        (98, 0) if status == "active" else (0, 98)
    )
