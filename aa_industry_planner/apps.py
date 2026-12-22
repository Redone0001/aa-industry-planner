from importlib.metadata import version

from django import VERSION as DJANGO_VERSION
from django.apps import AppConfig
from django.core import checks
from django.utils.translation import gettext_lazy as _


class IndustryPlannerConfig(AppConfig):
    name = "aa_industry_planner"
    default_auto_field = "django.db.models.BigAutoField"
    verbose_name = _("Industry Planner")

    def ready(self):
        checks.register(check_sde_compatibility, checks.Tags.compatibility)


def check_sde_compatibility(app_configs, **kwargs):
    # Django 6 passes returning_fields to QuerySet._update() on existing rows.
    if DJANGO_VERSION >= (6, 0) and version("django-modeltranslation") == "0.19.17":
        return [
            checks.Error(
                "django-modeltranslation 0.19.17 cannot update translated SDE records on Django 6.",
                hint=(
                    "SDE 0.2.0 and 1.0.0 pin this version. Use django-eveonline-sde 2.x "
                    "with django-modeltranslation 0.20.6 or later for Alliance Auth 6."
                ),
                id="aa_industry_planner.E001",
            )
        ]
    return []
