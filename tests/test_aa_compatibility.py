import pytest
from django.contrib.auth.models import Permission
from django.core import checks

from aa_industry_planner import apps
from aa_industry_planner.models import JobAllocation
from aa_industry_planner.services.capacity import capacity_status
from aa_industry_planner.services.inventory import authorized_sources
from aa_industry_planner.services.jobs import installer_names, reconcile_jobs
from aa_industry_planner.services.planning import create_plan

from .conftest import attach_character
from .test_services import make_job


@pytest.mark.parametrize(
    "django_version,translation_version,incompatible",
    [((5, 2), "0.19.17", False), ((6, 1), "0.19.17", True), ((6, 1), "0.20.6", False)],
)
def test_sde_compatibility_check(monkeypatch, django_version, translation_version, incompatible):
    monkeypatch.setattr(apps, "DJANGO_VERSION", django_version)
    monkeypatch.setattr(apps, "version", lambda package: translation_version)
    issues = checks.run_checks(tags=[checks.Tags.compatibility])
    assert any(issue.id == "aa_industry_planner.E001" for issue in issues) is incompatible


def test_corporation_jobs_use_eve_ids_for_owned_alts(user, other_user, source, recipes):
    # AA 5 uses a separate database key for the ownership FK. AA 6 uses the EVE ID.
    # The ESI token belongs to one pilot, but a second owned pilot installed the job.
    alt = attach_character(user, 90000003, "owner-hash-3")
    user.user_permissions.add(Permission.objects.get(codename="use_corporation_data"))
    source.kind = "corporation"
    source.owner_id = 98000001
    source.save()
    plan = create_plan(user, 1, 2)
    make_job(user, source, job_id=1, installer_id=90000002)
    own = make_job(user, source, job_id=2, installer_id=90000003)

    assert installer_names([90000002, 90000003]) == {90000002: "other", 90000003: "builder"}
    assert capacity_status(user)["jobs"] == [own]
    reconcile_jobs(user)
    assert JobAllocation.objects.get(step__plan=plan).job == own

    user.character_ownerships.filter(character=alt).delete()
    assert authorized_sources(user).get() == source
    assert capacity_status(user)["jobs"] == []
