import pytest
from django.urls import reverse

from aa_industry_planner.models import InventorySource, ManualStock
from aa_industry_planner.services.jobs import allocate_job
from aa_industry_planner.services.planning import create_plan, create_plan_for_targets, refresh_plan

from .test_services import make_job

pytestmark = pytest.mark.django_db


def test_edit_final_and_shared_intermediate_quantities(user, client, recipes, source):
    plan = create_plan_for_targets(
        user, {1: 1, 2: 2}, use_inventory=False, default_me=0, blueprint_overrides={2: (0, 8)}
    )
    plan_url = reverse("aa_industry_planner:plan", args=[plan.pk])
    edit_url = reverse("aa_industry_planner:edit_plan_quantities", args=[plan.pk])
    client.force_login(user)
    assert edit_url.encode() in client.get(plan_url).content
    client.post(
        reverse("aa_industry_planner:set_plan_purchase", args=[plan.pk, 3]), {"action": "buy"}
    )
    client.post(
        reverse("aa_industry_planner:check_plan_item", args=[plan.pk, 4]), {"checked": "on"}
    )
    job = make_job(user, source, runs=1)
    final_step = plan.steps.get(item_type_id=1)
    allocate_job(user, job.pk, final_step.pk)
    plan.refresh_from_db()

    edit = client.get(edit_url)
    form = edit.context["form"]
    assert set(form.target_fields) == {1, 2}
    assert set(form.intermediate_fields) == {3, 4}
    assert b'for="id_intermediate_4">Shared material' in edit.content
    response = client.post(
        edit_url,
        {
            "revision": plan.calculated_at.isoformat(),
            "target_1": 3,
            "target_2": 3,
            "intermediate_4": 51,
        },
    )
    assert response.status_code == 302 and response.url == plan_url
    plan.refresh_from_db()
    assert plan.quantity == 3
    assert plan.additional_targets.get().quantity == 3
    assert plan.snapshot["intermediate_quantities"] == {"4": 51}
    assert plan.snapshot["intermediate_targets"] == [{"type_id": 4, "quantity": 33}]
    assert plan.snapshot["purchase_choices"] == {"3": "Component B"}
    assert plan.blueprint_overrides.get(item_type_id=2).time_efficiency == 8
    assert plan.checklist.get(item_type_id=4).checked
    assert job.allocation.step_id == final_step.pk
    assert plan.steps.get(item_type_id=4).output_quantity == 55
    assert plan.snapshot["full_production"]["nodes"]["4"]["runs"] == 11

    detail = client.get(plan_url)
    assert detail.context["dependency_graph"]["roots"] == [1, 2]
    assert {row["type_id"]: row["missing"] for row in detail.context["inputs"]}[5] == 100

    plan, _ = refresh_plan(user, plan.pk, intermediate_quantities={4: 7})
    assert plan.snapshot["intermediate_quantities"] == {"4": 7}
    assert plan.snapshot["nodes"]["4"]["required"] == 18
    assert plan.steps.get(item_type_id=4).output_quantity == 20
    response = client.post(
        edit_url,
        {
            "revision": plan.calculated_at.isoformat(),
            "target_1": 3,
            "target_2": 3,
            "intermediate_4": "",
        },
    )
    assert response.status_code == 302
    plan, _ = refresh_plan(user, plan.pk)
    assert "intermediate_quantities" not in plan.snapshot
    assert plan.steps.get(item_type_id=4).output_quantity == 20


def test_intermediate_quantity_persists_when_final_output_is_in_stock(
    user, client, recipes, assigned_facility
):
    plan = create_plan(user, 1, 1)
    stock = InventorySource.objects.create(user=user, kind="manual", name="Storage")
    for tid, amount in [(1, 1), (2, 4)]:
        ManualStock.objects.create(
            source=stock, item_type=recipes[tid], facility=assigned_facility, quantity=amount
        )
    plan, _ = refresh_plan(user, plan.pk, intermediate_quantities={2: 6})
    plan, _ = refresh_plan(user, plan.pk)
    assert plan.snapshot["nodes"]["1"]["runs"] == 0
    assert plan.snapshot["nodes"]["2"]["from_stock"] == 4
    assert plan.steps.get(item_type_id=2).output_quantity == 2
    assert plan.snapshot["full_production"]["nodes"]["2"]["output"] == 6

    client.force_login(user)
    detail = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    assert detail.context["dependency_graph"]["roots"] == [1, 2]
    assert detail.context["tree"]["additional_targets"][0]["item"]["id"] == 2
    queue = client.get(reverse("aa_industry_planner:production_queue"))
    assert queue.context["multibuy"] == "Raw input 10"


def test_purchasing_final_output_keeps_requested_intermediate_in_the_tree(user, client, recipes):
    plan = create_plan(user, 1, 1, use_inventory=False)
    plan, _ = refresh_plan(user, plan.pk, intermediate_quantities={4: 11})
    plan, _ = refresh_plan(user, plan.pk, purchase_change=(1, True))
    assert plan.snapshot["nodes"]["4"]["required"] == 11
    assert plan.steps.get(item_type_id=4).output_quantity == 15

    client.force_login(user)
    detail = client.get(reverse("aa_industry_planner:plan", args=[plan.pk]))
    assert detail.context["dependency_graph"]["roots"] == [1, 4]
    (branch,) = detail.context["tree"]["additional_targets"]
    assert branch["item"]["id"] == 4 and not branch["reference"]
    assert [row["item"]["id"] for row in branch["children"]] == [5]
    assert {row["type_id"]: row["missing"] for row in detail.context["inputs"]} == {1: 1, 5: 30}


def test_invalid_or_stale_edits_leave_quantities_unchanged(user, other_user, client, recipes):
    plan = create_plan(user, 1, 1)
    edit_url = reverse("aa_industry_planner:edit_plan_quantities", args=[plan.pk])
    values = {"revision": plan.calculated_at.isoformat(), "target_1": 2, "intermediate_4": 0}

    client.force_login(other_user)
    assert client.get(edit_url).status_code == 404
    assert client.post(edit_url, values).status_code == 404
    client.force_login(user)
    response = client.post(edit_url, values)
    assert response.context["form"]["intermediate_4"].errors
    response = client.post(edit_url, values | {"intermediate_4": 10**12})
    assert b"too many jobs" in response.content
    plan.refresh_from_db()
    assert plan.quantity == 1 and "intermediate_quantities" not in plan.snapshot

    refresh_plan(user, plan.pk)
    response = client.post(edit_url, values | {"intermediate_4": 20})
    assert b"This plan changed while you were editing" in response.content
    plan.refresh_from_db()
    assert plan.quantity == 1 and "intermediate_quantities" not in plan.snapshot
    plan.archived = True
    plan.save(update_fields=["archived"])
    assert client.get(edit_url).status_code == 404
    assert client.post(edit_url, values).status_code == 404
