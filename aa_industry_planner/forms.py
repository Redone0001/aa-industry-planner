from django import forms
from django.core.exceptions import ValidationError
from eve_sde.models import ItemType

from .engine import MAX_PLAN_QUANTITY
from .industry import bonus_family_choices, family_activity
from .models import (
    MAX_BLUEPRINT_RUNS_PER_JOB,
    ActivityStorageLocation,
    Facility,
    FacilityAssignment,
    FacilityService,
    InventoryWatch,
    ItemPolicy,
    ManualStock,
    NotificationPreferences,
    ProductionPlan,
    UserPreferences,
)


class TypeWidget(forms.TextInput):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.attrs.update(
            {
                "data-type-search": "true",
                "autocomplete": "off",
                "placeholder": "Search an EVE item…",
            }
        )

    def format_value(self, value):
        if value and str(value).isdigit():
            item = ItemType.objects.filter(pk=value).first()
            if item:
                return f"{item.pk} · {item.name}"
        return super().format_value(value)


class TypeField(forms.CharField):
    widget = TypeWidget

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return None
        try:
            return ItemType.objects.get(pk=int(value.split(" · ")[0]))
        except (ValueError, TypeError, ItemType.DoesNotExist) as exc:
            raise ValidationError("Choose a valid item from the search results.") from exc


class StyledFormMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                widget_class = "form-check-input"
            elif isinstance(field.widget, forms.Select):
                widget_class = "form-select"
            else:
                widget_class = "form-control"
            field.widget.attrs["class"] = widget_class


class PlanTargetForm(StyledFormMixin, forms.Form):
    item_type = TypeField(label="Item to produce")
    quantity = forms.IntegerField(min_value=1, max_value=MAX_PLAN_QUANTITY, initial=1)


PlanTargetFormSet = forms.formset_factory(
    PlanTargetForm,
    extra=0,
    can_delete=True,
    min_num=1,
    max_num=50,
    validate_min=True,
    validate_max=True,
    absolute_max=50,
)


class PlanForm(StyledFormMixin, forms.Form):
    name = forms.CharField(label="Plan name (optional)", max_length=200, required=False)
    default_material_efficiency = forms.IntegerField(
        label="Default blueprint ME (%)",
        min_value=0,
        max_value=10,
        initial=10,
        help_text="Manufacturing blueprints default to ME 10. Individual blueprints can be changed in the plan.",
    )
    default_time_efficiency = forms.IntegerField(
        label="Default blueprint TE (%)",
        min_value=0,
        max_value=20,
        initial=20,
        help_text="Manufacturing blueprints default to TE 20. Reactions do not use ME or TE.",
    )
    use_inventory = forms.BooleanField(
        required=False,
        initial=True,
        help_text="Use included stock at each job’s assigned structure and activity storage. Other locations are excluded; stock is not reserved across separate plans.",
    )


class PlanSettingsForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = ProductionPlan
        fields = ["default_material_efficiency", "default_time_efficiency", "use_inventory"]
        labels = {
            "default_material_efficiency": "Default blueprint ME (%)",
            "default_time_efficiency": "Default blueprint TE (%)",
        }


class PlanQuantitiesForm(forms.Form):
    revision = forms.CharField(widget=forms.HiddenInput, max_length=40)

    def __init__(self, *args, production, intermediates, **kwargs):
        super().__init__(*args, **kwargs)
        saved = production.snapshot.get("intermediate_quantities", {})
        nodes = production.snapshot.get("nodes", {})
        self.initial["revision"] = production.calculated_at.isoformat()
        self.target_fields = {}
        self.intermediate_fields = {}
        for item, amount in production.targets:
            self.target_fields[item.pk] = self._add_quantity(
                f"target_{item.pk}", item.name, amount, required=True
            )
        for tid, name in sorted(intermediates.items(), key=lambda row: row[1].casefold()):
            required = nodes.get(str(tid), {}).get("required", 0)
            self.intermediate_fields[tid] = self._add_quantity(
                f"intermediate_{tid}",
                name,
                saved.get(str(tid)),
                required=False,
                help_text=f"{required:,} units in the current calculation." if required else "",
            )

    def _add_quantity(self, key, label, amount, *, required, help_text=""):
        attrs = {"class": "form-control"}
        if not required:
            attrs["placeholder"] = "Automatic"
        self.fields[key] = forms.IntegerField(
            label=label,
            initial=amount,
            min_value=1,
            max_value=MAX_PLAN_QUANTITY,
            required=required,
            help_text=help_text,
            widget=forms.NumberInput(attrs=attrs),
        )
        return self[key]

    def changes(self):
        changed = set(self.changed_data)
        return {
            "target_quantities": {
                tid: self.cleaned_data[field.name]
                for tid, field in self.target_fields.items()
                if field.name in changed
            },
            "intermediate_quantities": {
                tid: self.cleaned_data[field.name]
                for tid, field in self.intermediate_fields.items()
                if field.name in changed
            },
            "quantity_revision": self.cleaned_data["revision"],
        }


class BlueprintRowForm(StyledFormMixin, forms.Form):
    item_type_id = forms.IntegerField(widget=forms.HiddenInput, min_value=1)
    material_efficiency = forms.IntegerField(
        label="ME override (%)", min_value=0, max_value=10, required=False
    )
    time_efficiency = forms.IntegerField(
        label="TE override (%)", min_value=0, max_value=20, required=False
    )
    max_runs_per_job = forms.IntegerField(
        label="Max runs per job", min_value=1, max_value=MAX_BLUEPRINT_RUNS_PER_JOB, required=False
    )


class BaseBlueprintFormSet(forms.BaseFormSet):
    def __init__(self, *args, **kwargs):
        self.expected_ids = {row["item_type_id"] for row in kwargs.get("initial", [])}
        super().__init__(*args, **kwargs)

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        ids = [f.cleaned_data.get("item_type_id") for f in self.forms]
        if len(ids) != len(set(ids)) or set(ids) != self.expected_ids:
            raise ValidationError("Submit each manufacturing blueprint in this plan exactly once.")


BlueprintFormSet = forms.formset_factory(
    BlueprintRowForm, formset=BaseBlueprintFormSet, extra=0, max_num=1501, validate_max=True
)


def blueprint_rows(production):
    overrides = {o.item_type_id: o for o in production.blueprint_overrides.all()}
    rows = []
    for tid in production.snapshot.get("order", []):
        node = production.snapshot.get("nodes", {}).get(str(tid), {})
        recipe = node.get("recipe") or {}
        if recipe.get("activity") != "manufacturing" or not node.get("required"):
            continue
        override = overrides.get(int(tid))
        context = node.get("context") or {}
        rows.append(
            {
                "item_type_id": int(tid),
                "blueprint_type_id": recipe.get("blueprint_id"),
                "name": node.get("name", str(tid)),
                "material_efficiency": override.material_efficiency if override else None,
                "time_efficiency": override.time_efficiency if override else None,
                "max_runs_per_job": override.max_runs_per_job if override else None,
                "effective_me": context.get("me", production.default_material_efficiency),
                "effective_te": context.get("te", production.default_time_efficiency),
            }
        )
    return rows


class ManualStockForm(StyledFormMixin, forms.ModelForm):
    item_type = TypeField()

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["facility"].queryset = Facility.visible_to(user)
        self.fields["facility"].required = True
        self.fields[
            "facility"
        ].help_text = "Physical stock location. Production uses it only when assigned for industry or storage."

    class Meta:
        model = ManualStock
        fields = ["item_type", "quantity", "facility", "location"]
        labels = {"facility": "Structure", "location": "Hangar / label (optional)"}


class PolicyForm(StyledFormMixin, forms.ModelForm):
    item_type = TypeField()
    blueprint_type = TypeField(required=False, label="Blueprint (optional)")

    class Meta:
        model = ItemPolicy
        fields = ["item_type", "buy", "blueprint_type"]
        labels = {"buy": "Buy or import this item"}


class WatchForm(StyledFormMixin, forms.ModelForm):
    item_type = TypeField()

    class Meta:
        model = InventoryWatch
        fields = ["item_type", "minimum", "enabled"]


class AssignmentScopeSelect(forms.Select):
    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if value:
            instance = getattr(value, "instance", None)
            option["attrs"]["data-activity"] = (
                instance.activity if instance else family_activity(value)
            )
        return option


class AssignmentForm(StyledFormMixin, forms.ModelForm):
    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["service"].queryset = FacilityService.objects.filter(
            online=True, facility__in=Facility.visible_to(user)
        ).select_related("facility")
        choices = bonus_family_choices()
        self.fields["bonus_family"].choices = [
            ("", "All other products (catch-all)"),
            (
                "Manufacturing",
                [
                    (value, label)
                    for value, label in choices
                    if family_activity(value) == "manufacturing"
                ],
            ),
            (
                "Reactions",
                [
                    (value, label)
                    for value, label in choices
                    if family_activity(value) == "reaction"
                ],
            ),
        ]

    class Meta:
        model = FacilityAssignment
        fields = ["activity", "bonus_family", "service"]
        labels = {"bonus_family": "Industry bonus family", "service": "Facility service"}
        widgets = {
            "activity": forms.Select(attrs={"data-assignment-activity": "true"}),
            "bonus_family": AssignmentScopeSelect(attrs={"data-assignment-family": "true"}),
            "service": AssignmentScopeSelect(attrs={"data-assignment-service": "true"}),
        }


class StorageLocationForm(StyledFormMixin, forms.ModelForm):
    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["facility"].queryset = Facility.visible_to(user)
        self.fields[
            "facility"
        ].help_text = "Allows stock here to supply this activity. An industry service is not required at a storage structure."

    class Meta:
        model = ActivityStorageLocation
        fields = ["activity", "facility"]
        labels = {"facility": "Storage structure"}


class SavedStorageLocationForm(StyledFormMixin, forms.Form):
    location_id = forms.IntegerField(
        label="Location ID",
        min_value=1,
        max_value=2**63 - 1,
        help_text="Enter the EVE station or structure ID.",
    )
    name = forms.CharField(
        max_length=200, required=False, help_text="Leave blank to look up the name."
    )


class PreferencesForm(StyledFormMixin, forms.ModelForm):
    gas_decompression_yield = forms.IntegerField(
        label="Gas decompression yield (%)",
        min_value=90,
        max_value=95,
        required=False,
        help_text="Enter a whole percentage from 90 to 95 for compressed gas purchases.",
    )

    class Meta:
        model = UserPreferences
        labels = {
            "manufacturing_time_multiplier": "Job time multiplier",
            "reaction_time_multiplier": "Job time multiplier",
            "reaction_runs": "Max runs per job",
            "reaction_hours": "Max job duration (hours)",
            "alpha_clone_tax": "Alpha clone tax rate",
        }
        help_texts = {
            "reaction_runs": "The final job uses only the remaining runs.",
            "reaction_hours": "Optional. Overrides the run limit and rounds down to whole runs.",
            "alpha_clone_tax": "Enter a fraction. For example, 0.0025 means 0.25%.",
        }
        fields = [
            "reaction_runs",
            "reaction_hours",
            "gas_decompression_yield",
            "manufacturing_time_multiplier",
            "reaction_time_multiplier",
            "alpha_clone_tax",
        ]

    def clean_gas_decompression_yield(self):
        return self.cleaned_data["gas_decompression_yield"] or self.instance.gas_decompression_yield


class OperationsForm(StyledFormMixin, forms.ModelForm):
    sidebar_slot_badge = forms.ChoiceField(
        label="Sidebar badge",
        choices=UserPreferences.SidebarSlotBadge.choices,
        required=False,
        help_text="Choose which activities to count for empty slots and jobs to deliver in the sidebar.",
    )

    class Meta:
        model = UserPreferences
        fields = [
            "manufacturing_slots",
            "reaction_slots",
            "sidebar_slot_badge",
            "manufacturing_min_active",
            "reaction_min_active",
            "manufacturing_max_idle",
            "reaction_max_idle",
            "sync_error_grace_minutes",
        ]
        labels = {
            "manufacturing_slots": "Total slots",
            "reaction_slots": "Total slots",
            "manufacturing_min_active": "Warn below (active jobs)",
            "reaction_min_active": "Warn below (active jobs)",
            "manufacturing_max_idle": "Warn above (idle slots)",
            "reaction_max_idle": "Warn above (idle slots)",
            "sync_error_grace_minutes": "ESI error grace period (minutes)",
        }
        help_texts = {
            "manufacturing_slots": "Set to 0 to leave new manufacturing jobs unscheduled.",
            "reaction_slots": "Set to 0 to leave new reaction jobs unscheduled.",
            "sync_error_grace_minutes": "Retry temporary import errors for this long before marking the source failed and notifying you. 0 reports immediately. Revoked access still requires immediate reconnection.",
        }

    def clean_sidebar_slot_badge(self):
        return self.cleaned_data["sidebar_slot_badge"] or self.instance.sidebar_slot_badge

    def clean(self):
        data = super().clean()
        for activity in ["manufacturing", "reaction"]:
            slots = data.get(f"{activity}_slots", 0)
            for threshold in ["min_active", "max_idle"]:
                field = f"{activity}_{threshold}"
                value = data.get(field)
                if value is not None and (not slots or value > slots):
                    self.add_error(
                        field, "Set a slot total and a threshold no larger than that total."
                    )
        return data


class NotificationPreferencesForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = NotificationPreferences
        fields = ["job_finished", "inventory_low", "sync_failed", "capacity_low", "discord_dm"]
        labels = {"capacity_low": "Low active jobs / idle slot warnings"}
