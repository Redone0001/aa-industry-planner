from unittest.mock import Mock, patch

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from aa_industry_planner.models import (
    ActivityStorageLocation,
    Asset,
    Facility,
    FacilityAssignment,
    FacilityService,
    IndustryJob,
    InventorySource,
    InventoryWatch,
    ItemPolicy,
    ManualStock,
)
from aa_industry_planner.services.jobs import reconcile_jobs
from aa_industry_planner.services.planning import create_plan, create_plan_for_targets, refresh_plan
from aa_industry_planner.services.sync import sync_source
from aa_industry_planner.services.watches import evaluate_watches, plan_replenishment

from .conftest import add_recipe
from .test_services import make_job

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "stock, synced, credited, remaining", [(4, True, 0, 6), (2, True, 2, 6), (4, False, 4, 2)]
)
def test_refresh_credits_delivered_output_once(
    user, client, source, types, assigned_facility, stock, synced, credited, remaining
):
    add_recipe(types, 1, {5: 1})
    plan = create_plan(user, 1, 10)
    completed = timezone.now()
    make_job(user, source, runs=4, status="delivered", completed_date=completed)
    Asset.objects.create(
        source=source,
        item_id=42,
        type_id=1,
        quantity=stock,
        location_id=assigned_facility.structure_id,
    )
    source.assets_modified_at = completed if synced else completed - timezone.timedelta(minutes=5)
    source.save(update_fields=["assets_modified_at"])
    reconcile_jobs(user)
    refresh_plan(user, plan.pk)
    plan.refresh_from_db()
    assert plan.snapshot["nodes"]["1"]["from_stock"] == stock
    assert plan.steps.get().completed_quantity == credited
    assert plan.steps.get().allocations.count() == 1
    client.force_login(user)
    page = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    assert page.context["multibuy"] == f"Raw input {remaining}"
    assert page.context["job_history"][0].actual_output == 4


@pytest.mark.parametrize("separate_plans", [False, True])
def test_plan_and_queue_agree_when_an_install_consumes_stale_stock(
    user, client, source, types, assigned_facility, separate_plans
):
    add_recipe(types, 1, {5: 1})
    add_recipe(types, 2, {5: 1})
    now = timezone.now()
    InventorySource.objects.filter(pk=source.pk).update(assets_modified_at=now)
    Asset.objects.create(
        source=source, item_id=42, type_id=5, quantity=1, location_id=assigned_facility.structure_id
    )
    if separate_plans:
        create_plan(user, 1, 1)
        plan = create_plan(user, 2, 1)
    else:
        plan = create_plan_for_targets(user, {1: 1, 2: 1})
    make_job(user, source, runs=1)
    client.force_login(user)
    detail = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    queue = client.get(reverse("aa_industry_planner:production_queue"))
    assert detail.context["multibuy"] == "Raw input 1"
    assert [(s.item_type_id, s.state) for s in detail.context["steps"] if s.item_type_id == 2] == [
        (2, "blocked")
    ]
    assert queue.context["multibuy"] == "Raw input 1"
    assert not queue.context["ready"]
    buy_list = client.get(reverse("aa_industry_planner:plan_buy_list", args=[plan.pk]))
    assert buy_list.json()["multibuy"] == "Raw input 1"


def overlapping_esi_job(user, source, types, assigned_facility):
    user.user_permissions.add(Permission.objects.get(codename="use_corporation_data"))
    corporation = InventorySource.objects.create(
        user=user, kind="corporation", owner_id=98000001, name="Corp", token=source.token
    )
    add_recipe(types, 1, {5: 1})
    plan = create_plan(user, 1, 1)
    start = timezone.now()
    row = dict(
        job_id=42,
        installer_id=source.owner_id,
        activity_id=1,
        blueprint_type_id=101,
        product_type_id=1,
        facility_id=assigned_facility.structure_id,
        runs=1,
        status="ready",
        start_date=start.isoformat(),
        end_date=start.isoformat(),
    )
    return corporation, plan, row


def test_disconnecting_character_preserves_shared_corporate_job_and_link(
    user, source, client, types, assigned_facility
):
    corporation, plan, row = overlapping_esi_job(user, source, types, assigned_facility)
    api = Mock(assets=Mock(return_value=[]), jobs=Mock(return_value=[row]))
    with patch("aa_industry_planner.services.sync.validate_source"):
        sync_source(corporation, api)
        sync_source(source, api)
    job = IndustryJob.objects.get()
    assert job.corporation_asset_source == corporation
    assert plan.steps.get().allocations.count() == 1
    private_job = make_job(user, source)
    client.force_login(user)
    response = client.post(
        reverse("aa_industry_planner:source_action", args=[source.pk]), {"action": "disconnect"}
    )
    assert response.status_code == 302
    job.refresh_from_db()
    assert job.source == corporation
    assert job.allocation.step_id == plan.steps.get().pk
    assert plan.steps.get().progress == 100
    assert not IndustryJob.objects.filter(pk=private_job.pk).exists()


@pytest.mark.parametrize("has_last_modified", [True, False])
def test_a_cached_overlapping_report_cannot_roll_back_work(
    user, source, types, assigned_facility, has_last_modified
):
    corporation, plan, row = overlapping_esi_job(user, source, types, assigned_facility)
    reported_at = timezone.now()
    api = Mock(assets=Mock(return_value=[]))
    api.jobs.return_value = [row]
    api.jobs_metadata = {"source_modified_at": reported_at if has_last_modified else None}
    with patch("aa_industry_planner.services.sync.validate_source"):
        sync_source(source, api)
        assert plan.steps.get().progress == 100

        api.jobs.return_value = [dict(row, status="active")]
        api.jobs_metadata = {
            "source_modified_at": reported_at - timezone.timedelta(minutes=5)
            if has_last_modified
            else None
        }
        sync_source(corporation, api)
        job = IndustryJob.objects.get()
        assert job.status == "ready"
        assert job.corporation_asset_source == corporation
        assert plan.steps.get().progress == 100

        api.jobs.return_value = [
            dict(row, status="delivered", completed_date=reported_at.isoformat())
        ]
        api.jobs_metadata = {"source_modified_at": reported_at + timezone.timedelta(minutes=5)}
        sync_source(corporation, api)
        job.refresh_from_db()
        assert job.status == "delivered"
        assert job.status_reported_at == api.jobs_metadata["source_modified_at"]


def test_nonterminal_reports_use_esi_chronology(user, source, types, assigned_facility):
    corporation, _, row = overlapping_esi_job(user, source, types, assigned_facility)
    older = timezone.now()
    newer = older + timezone.timedelta(minutes=5)
    api = Mock(assets=Mock(return_value=[]))
    with patch("aa_industry_planner.services.sync.validate_source"):
        api.jobs.return_value = [dict(row, status="active")]
        api.jobs_metadata = {"source_modified_at": newer}
        sync_source(source, api)

        api.jobs.return_value = [dict(row, status="paused")]
        api.jobs_metadata = {"source_modified_at": older}
        sync_source(corporation, api)
        assert IndustryJob.objects.get().status == "active"

        api.jobs_metadata = {"source_modified_at": newer + timezone.timedelta(minutes=5)}
        sync_source(corporation, api)
        assert IndustryJob.objects.get().status == "paused"


def test_queue_reroutes_flexible_stock_to_avoid_unnecessary_hauling(
    user, client, types, assigned_facility
):
    add_recipe(types, 1, {5: 1})
    add_recipe(types, 2, {5: 1}, activity="reaction")
    FacilityAssignment.objects.create(
        user=user,
        activity="reaction",
        service=FacilityService.objects.create(facility=assigned_facility, activity="reaction"),
    )
    warehouse = Facility.objects.create(
        name="Warehouse", structure_id=1000000000002, solar_system=assigned_facility.solar_system
    )
    ActivityStorageLocation.objects.create(user=user, facility=warehouse, activity="manufacturing")
    stock = InventorySource.objects.create(user=user, kind="manual", name="Manual")
    for place in [assigned_facility, warehouse]:
        ManualStock.objects.create(source=stock, facility=place, item_type=types[5], quantity=1)
    plan = create_plan_for_targets(user, {2: 1, 1: 1})
    assert plan.snapshot["nodes"]["5"]["from_stock"] == 2

    client.force_login(user)
    queue = client.get(reverse("aa_industry_planner:production_queue"))
    assert [(row["step"].item_type_id, row["transfers"]) for row in queue.context["ready"]] == [
        (1, True),
        (2, False),
    ]
    assert not queue.context["waiting"]
    assert not queue.context["shortages"]


def test_watch_stays_open_until_its_replenishment_inputs_are_available(
    user, types, assigned_facility
):
    add_recipe(types, 1, {2: 1})
    add_recipe(types, 2, {5: 1})
    watch = InventoryWatch.objects.create(user=user, item_type=types[1], minimum=10)
    evaluate_watches(user)
    plan = plan_replenishment(user, watch.task.pk)
    watch.task.refresh_from_db()
    assert watch.task.plan == plan
    assert (watch.task.state, watch.task.quantity) == ("open", 10)

    stock = InventorySource.objects.create(user=user, kind="manual", name="Raw materials")
    ManualStock.objects.create(
        source=stock, facility=assigned_facility, item_type=types[5], quantity=10
    )
    evaluate_watches(user)
    watch.task.refresh_from_db()
    assert (watch.task.state, watch.task.quantity) == ("covered", 0)


def test_drilldown_keeps_the_saved_chain_until_refresh(user, client, types, assigned_facility):
    add_recipe(types, 1, {2: 1})
    add_recipe(types, 2, {5: 1})
    plan = create_plan(user, 1, 1)
    client.force_login(user)
    url = reverse("aa_industry_planner:plan_drilldown", args=[plan.pk])
    assert client.get(url).context["drilldown"]["planned_jobs"] == 2

    ItemPolicy.objects.create(user=user, item_type=types[2], buy=True)
    assert client.get(url).context["drilldown"]["planned_jobs"] == 2

    del plan.snapshot["full_production"]
    plan.save(update_fields=["snapshot"])
    response = client.get(url)
    assert response.context["drilldown"]["legacy_estimate"]
    assert b"This older plan uses current recipes" in response.content
    refresh_plan(user, plan.pk)
    refreshed = client.get(url).context["drilldown"]
    assert refreshed["planned_jobs"] == 1
    assert not refreshed["legacy_estimate"]
