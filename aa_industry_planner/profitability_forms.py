from django import forms

from .services.profitability import PRICE_LABELS, consumption


class ProfitabilityForm(forms.Form):
    name = forms.CharField(
        label="Audit name",
        required=False,
        max_length=120,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Optional"}),
    )
    revision = forms.CharField(max_length=64, widget=forms.HiddenInput)
    adjustments = forms.JSONField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, basis, **kwargs):
        super().__init__(*args, **kwargs)
        nodes = basis["chain"]["nodes"]
        consumed = consumption(nodes)
        self.item_ids = {tid for tid, node in nodes.items() if node["missing"]}
        self.input_ids = {tid for tid in self.item_ids if not nodes[tid]["runs"] or consumed[tid]}
        self.target_ids = basis["targets"].keys()

    @staticmethod
    def _amount(value):
        field = forms.DecimalField(min_value=0, max_digits=38, decimal_places=8)
        if not isinstance(value, str) or len(value) > 48:
            raise forms.ValidationError("Enter ISK amounts with up to eight decimal places.")
        amount = field.clean(value)
        return format(amount, "f") if amount else "0"

    def _choices(self, choices, allowed):
        if not isinstance(choices, dict) or choices.keys() - allowed:
            raise forms.ValidationError("A price refers to an item outside this audit.")
        cleaned = {}
        for tid, choice in choices.items():
            if (
                not isinstance(choice, list)
                or len(choice) != 2
                or not isinstance(choice[0], str)
                or choice[0] not in PRICE_LABELS
            ):
                raise forms.ValidationError("Select a Jita quote or enter a manual unit price.")
            mode, amount = choice
            cleaned[tid] = (mode, self._amount(amount) if mode == "manual" else None)
        return cleaned

    def clean_adjustments(self):
        data = self.cleaned_data["adjustments"]
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise forms.ValidationError("Enter valid prices and extra costs.")
        charges = data.get("charges", [])
        if not isinstance(charges, list) or len(charges) > 200:
            raise forms.ValidationError("An audit can contain up to 200 extra costs.")
        cleaned_charges = []
        for charge in charges:
            if not isinstance(charge, dict) or not isinstance(charge.get("item"), str):
                raise forms.ValidationError("Select an item or the whole plan for each extra cost.")
            item = charge["item"]
            if item and item not in self.item_ids:
                raise forms.ValidationError("An extra cost refers to an item outside this audit.")
            description = charge.get("description")
            if not isinstance(description, str) or not 1 <= len(description.strip()) <= 120:
                raise forms.ValidationError(
                    "Give each extra cost a description of up to 120 characters."
                )
            cleaned_charges.append(
                {
                    "item": item,
                    "description": description.strip(),
                    "amount": self._amount(charge.get("amount")),
                }
            )
        return {
            "prices": self._choices(data.get("prices", {}), self.input_ids),
            "sales": self._choices(data.get("sales", {}), self.target_ids),
            "charges": cleaned_charges,
        }
