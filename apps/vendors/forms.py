"""Model forms for vendor management."""

from django import forms
from django.db.models import Q

from apps.core.phone import to_e164

from .models import AffiliateDocumentType, Vendor, VendorDocument, VendorDriver, VendorInsurance

_TEXT = {"class": "field w-full"}


class VendorForm(forms.ModelForm):
    class Meta:
        model = Vendor
        fields = [
            "name",
            "contact_name",
            "phone",
            "email",
            "status",
            "service_area",
            "website",
            "usdot_number",
            "gnet_grid_id",
            "vehicle_types",
            "notes",
        ]
        widgets = {
            "name": forms.TextInput(attrs=_TEXT),
            "contact_name": forms.TextInput(attrs=_TEXT),
            "phone": forms.TextInput(attrs=_TEXT),
            "email": forms.EmailInput(attrs=_TEXT),
            "status": forms.Select(
                attrs={"class": "field w-full", "data-tom": "", "data-search": "off"}
            ),
            "service_area": forms.TextInput(attrs=_TEXT),
            "website": forms.URLInput(attrs=_TEXT),
            "usdot_number": forms.TextInput(attrs=_TEXT),
            "gnet_grid_id": forms.TextInput(attrs={**_TEXT, "autocomplete": "off"}),
            "vehicle_types": forms.SelectMultiple(
                attrs={
                    "class": "field w-full",
                    "data-tom": "",
                    "multiple": "multiple",
                    "data-placeholder": "Select vehicle types…",
                }
            ),
            "notes": forms.Textarea(attrs={"class": "field w-full", "rows": 3}),
        }

    def clean_phone(self) -> str:
        raw = (self.cleaned_data.get("phone") or "").strip()
        return to_e164(raw) or raw


# The app's flatpickr, never the native picker; these dates are usually in the past.
_DATE = {"class": "field w-full", "data-flatpickr": "", "data-fp-past": ""}


class VendorDriverForm(forms.ModelForm):
    class Meta:
        model = VendorDriver
        fields = ["name", "phone", "email", "license_number", "active", "notes"]
        widgets = {
            "name": forms.TextInput(attrs=_TEXT),
            "phone": forms.TextInput(attrs=_TEXT),
            "email": forms.EmailInput(attrs=_TEXT),
            "license_number": forms.TextInput(attrs=_TEXT),
            "notes": forms.Textarea(attrs={"class": "field w-full", "rows": 2}),
        }


class VendorInsuranceForm(forms.ModelForm):
    class Meta:
        model = VendorInsurance
        fields = [
            "insurer",
            "policy_number",
            "coverage_amount",
            "effective_date",
            "expiry_date",
            "certificate",
            "notes",
        ]
        widgets = {
            "insurer": forms.TextInput(attrs=_TEXT),
            "policy_number": forms.TextInput(attrs=_TEXT),
            "coverage_amount": forms.NumberInput(attrs={"class": "field w-full", "min": 0}),
            "effective_date": forms.DateInput(attrs=_DATE),
            "expiry_date": forms.DateInput(attrs=_DATE),
            "certificate": forms.FileInput(attrs={"class": "sr-only", "accept": ".pdf,image/*"}),
            "notes": forms.Textarea(attrs={"class": "field w-full", "rows": 2}),
        }

    def clean(self):
        cleaned = super().clean()
        effective_date = cleaned.get("effective_date")
        expiry_date = cleaned.get("expiry_date")
        if effective_date and expiry_date and expiry_date < effective_date:
            raise forms.ValidationError("Expiry date can't be before the effective date.")
        return cleaned


class VendorDocumentForm(forms.ModelForm):
    # Optional on the form: an upload with no type picked is filed as Other.
    document_type = forms.ModelChoiceField(
        queryset=AffiliateDocumentType.objects.none(),
        required=False,
        empty_label=None,
        widget=forms.Select(attrs={"class": "field w-full", "data-tom": "", "data-search": "off"}),
    )

    class Meta:
        model = VendorDocument
        fields = ["document_type", "label", "file"]
        widgets = {
            "label": forms.TextInput(attrs=_TEXT),
            "file": forms.FileInput(attrs={"class": "sr-only"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Other is always offered (and preselected) even if deactivated: it's the default.
        other = AffiliateDocumentType.objects.other()
        field = self.fields["document_type"]
        field.queryset = AffiliateDocumentType.objects.filter(Q(active=True) | Q(pk=other.pk))
        field.initial = other.pk
        label = self.fields["label"]
        label.required = False
        label.help_text = "Optional. Left blank, it takes the document type's name."

    def clean_document_type(self) -> AffiliateDocumentType:
        return self.cleaned_data.get("document_type") or AffiliateDocumentType.objects.other()

    def clean_label(self) -> str:
        # Optional (SET-19): a blank label is filed under the document type's name.
        label = (self.cleaned_data.get("label") or "").strip()
        if label:
            return label
        doc_type = self.cleaned_data.get("document_type") or AffiliateDocumentType.objects.other()
        return doc_type.name
