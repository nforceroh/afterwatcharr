from django import forms

from tracker.models import AppSettings, ArrInstance, EmbyUser


class AppSettingsForm(forms.ModelForm):
    emby_api_key = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={"placeholder": "Leave blank to keep existing key", "autocomplete": "off"}
        ),
        label="Emby API key",
    )
    clear_emby_api_key = forms.BooleanField(required=False, label="Clear stored Emby API key")

    class Meta:
        model = AppSettings
        fields = [
            "emby_url",
            "tag_prefix",
            "completion_threshold_percent",
            "dedup_window_minutes",
            "playback_reporting_enabled",
        ]
        widgets = {
            "emby_url": forms.URLInput(attrs={"placeholder": "http://emby:8096"}),
            "tag_prefix": forms.TextInput(attrs={"placeholder": "watched-"}),
        }

    def save(self, commit: bool = True) -> AppSettings:
        instance = super().save(commit=False)
        if self.cleaned_data.get("clear_emby_api_key"):
            instance.emby_api_key = ""
        elif self.cleaned_data.get("emby_api_key"):
            instance.emby_api_key = self.cleaned_data["emby_api_key"].strip()
        if commit:
            instance.save()
        return instance


class ArrInstanceForm(forms.ModelForm):
    api_key = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={"placeholder": "Leave blank to keep existing key", "autocomplete": "off"}
        ),
        label="API key",
    )

    class Meta:
        model = ArrInstance
        fields = ["name", "kind", "url", "enabled"]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Radarr 1080p"}),
            "url": forms.URLInput(attrs={"placeholder": "http://radarr:7878"}),
        }

    def clean(self):
        cleaned = super().clean()
        if not self.instance.pk and not cleaned.get("api_key"):
            self.add_error("api_key", "API key is required for a new *arr instance.")
        return cleaned

    def save(self, commit: bool = True) -> ArrInstance:
        instance = super().save(commit=False)
        if self.cleaned_data.get("api_key"):
            instance.api_key = self.cleaned_data["api_key"].strip()
        if commit:
            instance.save()
        return instance


class EmbyUserUpdateForm(forms.ModelForm):
    class Meta:
        model = EmbyUser
        fields = ["tag_slug_override", "ignored"]
        widgets = {
            "tag_slug_override": forms.TextInput(attrs={"placeholder": "auto from username"}),
        }
