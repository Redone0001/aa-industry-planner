from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .industry import BONUS_SCOPE_OFFSET, bonus_family_choices, family_activity

USER = settings.AUTH_USER_MODEL
TYPE = "eve_sde.ItemType"
ONE = Decimal("1")
MAX_BLUEPRINT_RUNS_PER_JOB = 2_147_483_647


class Activity(models.TextChoices):
    MANUFACTURING = "manufacturing", _("Manufacturing")
    REACTION = "reaction", _("Reactions")


# ESI reports reaction jobs as 9 or 11; both use the SDE's reaction recipes.
JOB_ACTIVITIES = {1: "manufacturing", 9: "reaction", 11: "reaction"}


def multiplier(default="1"):
    return models.DecimalField(
        max_digits=9,
        decimal_places=6,
        default=Decimal(default),
        validators=[MinValueValidator(Decimal("0.000001")), MaxValueValidator(ONE)],
    )


def rate(default="0"):
    return models.DecimalField(
        max_digits=9,
        decimal_places=6,
        default=Decimal(default),
        validators=[MinValueValidator(0), MaxValueValidator(ONE)],
    )


class Access(models.Model):
    class Meta:
        default_permissions = ()
        permissions = [
            ("access_planner", "Can access Industry Planner"),
            ("use_corporation_data", "Can connect own corporation assets and jobs"),
            ("manage_facilities", "Can monitor facilities and cost indices"),
        ]


class Facility(models.Model):
    name = models.CharField(max_length=200)
    structure_id = models.PositiveBigIntegerField(unique=True)
    solar_system = models.ForeignKey("eve_sde.SolarSystem", on_delete=models.PROTECT)
    structure_type = models.ForeignKey(
        TYPE,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Hull type. Selecting a hull enables automatic bonuses from the declared fit.",
    )
    supercapital_ready = models.BooleanField(
        default=False,
        help_text="Confirm the structure is in sovereign nullsec with the required supercapital infrastructure active.",
    )
    active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    allowed_groups = models.ManyToManyField(
        "auth.Group", blank=True, help_text="Empty permits all planner users."
    )

    class Meta:
        verbose_name_plural = "facilities"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def industry_fit(self, *, modules=None, rigs=None):
        from .industry import FitError, IndustryFit

        if not self.structure_type_id:
            raise FitError("Select the structure hull to use automatic industry bonuses.")
        return IndustryFit(
            self.structure_type_id,
            self.solar_system_id,
            self.solar_system.security_status,
            tuple(
                modules
                if modules is not None
                else ((m.item_type_id, m.online) for m in self.fitted_modules.all())
            ),
            tuple(rigs if rigs is not None else (r.item_type_id for r in self.fitted_rigs.all())),
            self.supercapital_ready,
        )

    def sync_services(self):
        """Keep stable assignment/tax records; fitted modules govern availability."""
        if not self.structure_type_id:
            return
        # A module save may arrive through a prefetched facility instance.
        fit = self.industry_fit(
            modules=list(
                FacilityModule.objects.filter(facility_id=self.pk).values_list(
                    "item_type_id", "online"
                )
            ),
            rigs=[],
        )
        activities, online = fit.activities(online_only=False), fit.activities()
        for activity in Activity.values:
            service = self.services.filter(activity=activity).first()
            if activity in activities:
                if service is None:
                    service = self.services.create(activity=activity)
                service.online = activity in online
                service.save(update_fields=["online"])
            elif service is not None:
                service.online = False
                service.save(update_fields=["online"])

    @classmethod
    def visible_to(cls, user):
        qs = cls.objects.filter(active=True)
        if user.is_superuser:
            return qs
        return qs.filter(
            models.Q(allowed_groups__isnull=True) | models.Q(allowed_groups__in=user.groups.all())
        ).distinct()


class FacilityService(models.Model):
    facility = models.ForeignKey(Facility, on_delete=models.CASCADE, related_name="services")
    activity = models.CharField(max_length=20, choices=Activity.choices)
    online = models.BooleanField(default=True)
    material_multiplier = multiplier()
    time_multiplier = multiplier()
    cost_multiplier = multiplier()
    facility_tax = rate("0.0025")
    scc_surcharge = rate("0.04")
    service_name = models.CharField(max_length=100, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["facility", "activity"], name="aip_unique_service")
        ]

    def __str__(self):
        return f"{self.facility} · {self.get_activity_display()}"


class FacilityRig(models.Model):
    service = models.ForeignKey(FacilityService, on_delete=models.CASCADE, related_name="rigs")
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT, help_text="Installed rig.")
    applies_to_group = models.ForeignKey(
        "eve_sde.ItemGroup",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        help_text="Empty applies to all products for this service.",
    )
    material_multiplier = multiplier()
    time_multiplier = multiplier()

    def __str__(self):
        return str(self.item_type)


class FacilityModule(models.Model):
    facility = models.ForeignKey(Facility, on_delete=models.CASCADE, related_name="fitted_modules")
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT, related_name="+")
    online = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["facility", "item_type"], name="aip_unique_fitted_module"
            )
        ]

    def __str__(self):
        return str(self.item_type)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.facility.sync_services()

    def delete(self, *args, **kwargs):
        facility = self.facility
        result = super().delete(*args, **kwargs)
        facility.sync_services()
        return result


class FacilityFittedRig(models.Model):
    facility = models.ForeignKey(Facility, on_delete=models.CASCADE, related_name="fitted_rigs")
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["facility", "item_type"], name="aip_unique_fitted_rig")
        ]

    def __str__(self):
        return str(self.item_type)


class FacilityAssignment(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="industry_assignments")
    activity = models.CharField(max_length=20, choices=Activity.choices)
    service = models.ForeignKey(FacilityService, on_delete=models.CASCADE)
    item_group = models.ForeignKey(
        "eve_sde.ItemGroup",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        help_text="Legacy exact SDE group override. New assignments use a bonus family.",
    )
    bonus_family = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        choices=bonus_family_choices,
        help_text="Optional industry bonus family; empty sets the catch-all location.",
    )
    # A non-null scope preserves uniqueness of the default on MariaDB as well as SQLite.
    scope_key = models.PositiveBigIntegerField(default=0, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "activity", "scope_key"], name="aip_unique_assignment"
            )
        ]

    def clean(self):
        self.scope_key = self.assignment_scope
        if self.bonus_family and self.item_group_id:
            raise ValidationError("Choose a bonus family or a legacy group, not both.")
        if self.bonus_family and family_activity(self.bonus_family) != self.activity:
            raise ValidationError(
                {"bonus_family": "This bonus family belongs to another activity."}
            )
        if self.service_id and self.service.activity != self.activity:
            raise ValidationError({"service": "The service must support the assigned activity."})

    def save(self, *args, **kwargs):
        self.scope_key = self.assignment_scope
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"scope_key"}
        super().save(*args, **kwargs)

    @property
    def assignment_scope(self):
        return (
            BONUS_SCOPE_OFFSET + self.bonus_family if self.bonus_family else self.item_group_id or 0
        )

    @property
    def scope_label(self):
        if self.bonus_family:
            return self.get_bonus_family_display()
        if self.item_group_id:
            return f"{self.item_group.name} (legacy group)"
        return "All other products"


class ActivityStorageLocation(models.Model):
    user = models.ForeignKey(
        USER, on_delete=models.CASCADE, related_name="industry_storage_locations"
    )
    activity = models.CharField(max_length=20, choices=Activity.choices)
    facility = models.ForeignKey(Facility, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "activity", "facility"], name="aip_unique_activity_storage"
            )
        ]

    def __str__(self):
        return f"{self.get_activity_display()} storage · {self.facility}"


class SavedStorageLocation(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE)
    location_id = models.PositiveBigIntegerField()
    name = models.CharField(max_length=200)
    manufacturing = models.BooleanField(default=False)
    reaction = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "location_id"], name="aip_unique_saved_storage")
        ]

    @classmethod
    def available_to(cls, user, visible_facilities=None):
        if visible_facilities is None:
            visible_facilities = Facility.visible_to(user)
        restricted = Facility.objects.exclude(pk__in=visible_facilities).values("structure_id")
        return cls.objects.filter(user=user).exclude(location_id__in=restricted)


class SystemCostIndex(models.Model):
    solar_system = models.ForeignKey("eve_sde.SolarSystem", on_delete=models.CASCADE)
    activity = models.CharField(max_length=40)
    cost_index = models.DecimalField(
        max_digits=24,
        decimal_places=20,
        default=Decimal("0"),
        validators=[MinValueValidator(0), MaxValueValidator(ONE)],
    )
    recorded_at = models.DateTimeField(default=timezone.now)
    retrieved_at = models.DateTimeField(null=True, blank=True)
    source_modified_at = models.DateTimeField(null=True, blank=True)
    cache_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-recorded_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["solar_system", "activity", "recorded_at"], name="aip_unique_index_sample"
            )
        ]
        indexes = [models.Index(fields=["solar_system", "activity", "-recorded_at"])]


class AdjustedPrice(models.Model):
    """Dynamic ESI prices; static type metadata remains exclusively in eve_sde."""

    type_id = models.PositiveBigIntegerField(primary_key=True)
    adjusted_price = models.DecimalField(max_digits=38, decimal_places=16, null=True)
    updated_at = models.DateTimeField(default=timezone.now)
    source_modified_at = models.DateTimeField(null=True, blank=True)
    cache_expires_at = models.DateTimeField(null=True, blank=True)


class UserPreferences(models.Model):
    class SidebarSlotBadge(models.TextChoices):
        BOTH = "both", "Manufacturing and reactions"
        MANUFACTURING = "manufacturing", "Manufacturing only"
        REACTION = "reaction", "Reactions only"
        OFF = "off", "Off"

    user = models.OneToOneField(USER, on_delete=models.CASCADE, related_name="industry_preferences")
    reaction_runs = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(100000)]
    )
    reaction_hours = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(720)],
        help_text="If set, use duration instead of run count for reaction batches.",
    )
    gas_decompression_yield = models.PositiveSmallIntegerField(
        default=90, validators=[MinValueValidator(90), MaxValueValidator(95)]
    )
    manufacturing_time_multiplier = multiplier()
    reaction_time_multiplier = multiplier()
    alpha_clone_tax = rate()
    manufacturing_slots = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(1000)]
    )
    reaction_slots = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(1000)]
    )
    sidebar_slot_badge = models.CharField(
        max_length=20, choices=SidebarSlotBadge.choices, default=SidebarSlotBadge.BOTH
    )
    manufacturing_min_active = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(1000)]
    )
    reaction_min_active = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(1000)]
    )
    manufacturing_max_idle = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(1000)]
    )
    reaction_max_idle = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(1000)]
    )
    sync_error_grace_minutes = models.PositiveIntegerField(
        default=30, validators=[MaxValueValidator(10080)]
    )


class ItemPolicy(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="industry_item_policies")
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT)
    buy = models.BooleanField(default=False)
    blueprint_type = models.ForeignKey(
        TYPE,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Optional explicit recipe choice.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "item_type"], name="aip_unique_policy")
        ]


class InventorySource(models.Model):
    class Kind(models.TextChoices):
        CHARACTER = "character", _("Character ESI")
        CORPORATION = "corporation", _("Corporation ESI")
        MANUAL = "manual", _("Declared inventory")

    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="industry_sources")
    kind = models.CharField(max_length=15, choices=Kind.choices)
    owner_id = models.PositiveBigIntegerField(default=0)
    name = models.CharField(max_length=200)
    token = models.ForeignKey("esi.Token", null=True, blank=True, on_delete=models.SET_NULL)
    enabled = models.BooleanField(default=True)
    include_in_planning = models.BooleanField(
        default=True, help_text="Disable for a manual source that duplicates imported assets."
    )
    last_assets_sync = models.DateTimeField(null=True, blank=True)
    assets_modified_at = models.DateTimeField(null=True, blank=True)
    last_jobs_sync = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=250, blank=True)
    sync_error_since = models.DateTimeField(null=True, blank=True)
    sync_failed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "kind", "owner_id"], name="aip_unique_source")
        ]

    def __str__(self):
        return self.name


class Asset(models.Model):
    source = models.ForeignKey(InventorySource, on_delete=models.CASCADE, related_name="assets")
    item_id = models.PositiveBigIntegerField()
    type_id = models.PositiveBigIntegerField(db_index=True)
    quantity = models.PositiveBigIntegerField()
    location_id = models.PositiveBigIntegerField()
    location_flag = models.CharField(max_length=100, blank=True)
    is_blueprint_copy = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "item_id"], name="aip_unique_asset")
        ]


class ManualStock(models.Model):
    source = models.ForeignKey(
        InventorySource, on_delete=models.CASCADE, related_name="manual_stock"
    )
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT)
    quantity = models.PositiveBigIntegerField(default=0)
    facility = models.ForeignKey(Facility, null=True, blank=True, on_delete=models.SET_NULL)
    location = models.CharField(max_length=200, blank=True)
    declared_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "item_type", "facility", "location"],
                name="aip_unique_manual_stock",
            )
        ]


class ProductionPlan(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="industry_plans")
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT)
    quantity = models.PositiveBigIntegerField(validators=[MinValueValidator(1)])
    name = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    archived = models.BooleanField(default=False)
    use_inventory = models.BooleanField(default=True)
    default_material_efficiency = models.PositiveSmallIntegerField(
        default=10, validators=[MaxValueValidator(10)]
    )
    default_time_efficiency = models.PositiveSmallIntegerField(
        default=20, validators=[MaxValueValidator(20)]
    )
    refreshed_at = models.DateTimeField(null=True, blank=True)
    snapshot = models.JSONField(default=dict)
    # Retain checkpoints written by v0.10.8 for existing installations.
    refresh_backup = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name or f"{self.item_type} × {self.quantity:,}"

    @property
    def calculated_at(self):
        return self.refreshed_at or self.created_at

    @property
    def targets(self):
        return [
            (self.item_type, self.quantity),
            *((target.item_type, target.quantity) for target in self.additional_targets.all()),
        ]


class ProfitabilityAudit(models.Model):
    """A point-in-time financial record that survives the source plan."""

    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="profitability_audits")
    plan = models.ForeignKey(
        ProductionPlan, on_delete=models.SET_NULL, null=True, related_name="profitability_audits"
    )
    previous_version = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="revisions"
    )
    name = models.CharField(max_length=120, blank=True)
    plan_name = models.CharField(max_length=250)
    created_at = models.DateTimeField(auto_now_add=True)
    snapshot = models.JSONField()

    class Meta:
        ordering = ["-created_at", "-pk"]


class PlanTarget(models.Model):
    """An additional output. ProductionPlan stores the first output of every plan."""

    plan = models.ForeignKey(
        ProductionPlan, on_delete=models.CASCADE, related_name="additional_targets"
    )
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT)
    quantity = models.PositiveBigIntegerField(validators=[MinValueValidator(1)])

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "item_type"], name="aip_unique_plan_target")
        ]


class PlanBlueprintOverride(models.Model):
    plan = models.ForeignKey(
        ProductionPlan, on_delete=models.CASCADE, related_name="blueprint_overrides"
    )
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT)
    material_efficiency = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(10)]
    )
    time_efficiency = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MaxValueValidator(20)]
    )
    max_runs_per_job = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_BLUEPRINT_RUNS_PER_JOB)],
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["plan", "item_type"], name="aip_unique_plan_blueprint")
        ]


class PlanStep(models.Model):
    plan = models.ForeignKey(ProductionPlan, on_delete=models.CASCADE, related_name="steps")
    position = models.PositiveIntegerField()
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT)
    blueprint_type_id = models.PositiveBigIntegerField()
    activity = models.CharField(max_length=20, choices=Activity.choices)
    runs = models.PositiveBigIntegerField()
    output_quantity = models.PositiveBigIntegerField()
    completed_quantity = models.PositiveBigIntegerField(default=0)
    ongoing_quantity = models.PositiveBigIntegerField(default=0)
    service = models.ForeignKey(FacilityService, null=True, on_delete=models.SET_NULL)
    details = models.JSONField(default=dict)
    historical = models.BooleanField(default=False)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "item_type"], name="aip_unique_step")
        ]

    @property
    def progress(self):
        return (
            min(100, int(100 * self.completed_quantity / self.output_quantity))
            if self.output_quantity
            else 100
        )

    @property
    def ongoing_progress(self):
        return (
            min(
                100,
                int(100 * (self.ongoing_quantity + self.completed_quantity) / self.output_quantity),
            )
            - self.progress
            if self.output_quantity
            else 0
        )


class PlanChecklistItem(models.Model):
    plan = models.ForeignKey(ProductionPlan, on_delete=models.CASCADE, related_name="checklist")
    item_type_id = models.PositiveBigIntegerField()
    checked = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "item_type_id"], name="aip_unique_checklist_item"
            )
        ]


class IndustryJob(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="industry_jobs")
    job_id = models.PositiveBigIntegerField()
    source = models.ForeignKey(InventorySource, on_delete=models.CASCADE, related_name="jobs")
    corporation_asset_source = models.ForeignKey(
        InventorySource, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    installer_id = models.PositiveBigIntegerField()
    activity_id = models.PositiveSmallIntegerField()
    blueprint_type_id = models.PositiveBigIntegerField()
    blueprint_item_id = models.PositiveBigIntegerField(null=True)
    product_type_id = models.PositiveBigIntegerField(null=True)
    facility_id = models.PositiveBigIntegerField()
    runs = models.PositiveIntegerField()
    successful_runs = models.PositiveIntegerField(null=True)
    status = models.CharField(max_length=30)
    auto_link_disabled = models.BooleanField(default=False)
    start_date = models.DateTimeField()
    end_date = models.DateTimeField()
    completed_date = models.DateTimeField(null=True, blank=True)
    status_reported_at = models.DateTimeField(null=True, blank=True)
    cost = models.DecimalField(max_digits=24, decimal_places=2, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["end_date"]
        constraints = [models.UniqueConstraint(fields=["user", "job_id"], name="aip_unique_job")]

    @property
    def finished(self):
        return self.status in {"ready", "delivered"}

    @property
    def activity_label(self):
        return {
            1: "Manufacturing",
            3: "TE research",
            4: "ME research",
            5: "Copying",
            8: "Invention",
            9: "Reactions",
            11: "Reactions",
        }.get(self.activity_id, f"Activity {self.activity_id}")


class JobAllocation(models.Model):
    job = models.OneToOneField(IndustryJob, on_delete=models.CASCADE, related_name="allocation")
    step = models.ForeignKey(PlanStep, on_delete=models.CASCADE, related_name="allocations")
    quantity = models.PositiveBigIntegerField()
    historical = models.BooleanField(default=False)


class InventoryWatch(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="industry_watches")
    item_type = models.ForeignKey(TYPE, on_delete=models.PROTECT)
    minimum = models.PositiveBigIntegerField(validators=[MinValueValidator(1)])
    enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "item_type"], name="aip_unique_watch")
        ]


class ReplenishmentTask(models.Model):
    watch = models.OneToOneField(InventoryWatch, on_delete=models.CASCADE, related_name="task")
    shortage = models.PositiveBigIntegerField(default=0)
    quantity = models.PositiveBigIntegerField(
        default=0, help_text="Additional units after linked or running jobs."
    )
    is_input = models.BooleanField(default=False)
    state = models.CharField(
        max_length=15,
        default="open",
        choices=[("open", "Open"), ("covered", "In production"), ("resolved", "Resolved")],
    )
    plan = models.ForeignKey(
        ProductionPlan,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="replenishment_tasks",
    )
    updated_at = models.DateTimeField(auto_now=True)


class NotificationPreferences(models.Model):
    user = models.OneToOneField(USER, on_delete=models.CASCADE)
    job_finished = models.BooleanField(default=True)
    inventory_low = models.BooleanField(default=True)
    sync_failed = models.BooleanField(default=True)
    capacity_low = models.BooleanField(default=True)
    discord_dm = models.BooleanField(default=False)


class SlotMonitorState(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE)
    activity = models.CharField(max_length=20, choices=Activity.choices)
    warning_active = models.BooleanField(default=False)
    episode = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "activity"], name="aip_unique_slot_monitor")
        ]


class Notification(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="industry_notifications")
    event_key = models.CharField(max_length=200)
    kind = models.CharField(max_length=30)
    title = models.CharField(max_length=200)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    discord_sent_at = models.DateTimeField(null=True, blank=True)
    discord_error = models.CharField(max_length=250, blank=True)
    discord_attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["user", "event_key"], name="aip_unique_notification")
        ]


class PlannerConfiguration(models.Model):
    discord_guild_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        help_text="Discord Multiverse managed guild used to resolve linked accounts.",
    )

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self):
        return "Industry Planner configuration"
