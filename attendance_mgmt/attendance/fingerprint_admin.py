from django import forms
from django.contrib import admin, messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_http_methods

from .fingerprint_slots import devices_with_slot_conflicts, global_slot_mapping, validate_slots
from .forms import DeviceChoiceField, DeviceMultipleChoiceField, FingerSlotForm
from .models import Device


GLOBAL_CONFIG_URL = "admin:attendance_globalfingerslotconfiguration_changelist"
BULK_PREVIEW_SALT = "attendance.apply-global-finger-slots"


class LoadDeviceSlotsForm(forms.Form):
    source_device = DeviceChoiceField(
        label="Device with a verified mapping",
        queryset=Device.objects.exclude(finger_slot_map={}).select_related("branch").order_by("name", "pk"),
    )


class ApplyGlobalSlotsForm(forms.Form):
    devices = DeviceMultipleChoiceField(
        queryset=Device.objects.filter(use_global_finger_slots=False).select_related("branch").order_by("name", "pk"),
        widget=forms.CheckboxSelectMultiple, label="Compatible devices",
    )


class GlobalFingerSlotAdmin(admin.ModelAdmin):
    def get_model_perms(self, request):
        return {"change": self.has_change_permission(request)}

    def get_urls(self):
        return [path("", self.admin_site.admin_view(self.configure), name="attendance_globalfingerslotconfiguration_changelist")]

    @method_decorator(require_http_methods(["GET", "POST"]))
    def configure(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        action = request.POST.get("action")
        current = global_slot_mapping()
        form = FingerSlotForm(request.POST if action == "save" else None, initial=current.slots)
        source = LoadDeviceSlotsForm(request.POST if action == "load" else None)
        can_apply_bulk = request.user.has_perm("attendance.change_device")
        bulk = ApplyGlobalSlotsForm(request.POST if action == "preview_bulk" else None) if can_apply_bulk else None
        preview_source = None
        preview_devices = None
        preview_token = ""
        conflicts = set()
        confirm_verified = request.POST.get("confirm_verified") == "on"

        if action == "load" and source.is_valid():
            device = source.cleaned_data["source_device"]
            candidate = validate_slots(device.finger_slot_map, "Custom")
            if candidate.error or not candidate.slots:
                source.add_error("source_device", candidate.error or "This device has no verified slots to load.")
            else:
                form = FingerSlotForm(initial=candidate.slots)
                preview_source = device
        elif action == "save" and form.is_valid():
            proposed = form.cleaned_data
            if proposed != current.slots:
                conflicts = devices_with_slot_conflicts(Device.objects.filter(use_global_finger_slots=True), proposed)
            if not confirm_verified:
                form.add_error(None, "Confirm these slot numbers are verified for the devices that will use them.")
            elif conflicts and request.POST.get("confirm_conflicts") != "on":
                form.add_error(None, "Review the fingerprint slot conflicts and confirm to save.")
            else:
                configuration, _ = self.model.objects.update_or_create(pk=1, defaults={"slots": proposed})
                self.log_change(request, configuration, "Saved global finger slots.")
                self.message_user(request, "Global finger-slot configuration saved.", messages.SUCCESS)
                return redirect(GLOBAL_CONFIG_URL)
        elif action in ("preview_bulk", "apply_bulk"):
            if not can_apply_bulk:
                raise PermissionDenied
            if not current.slots:
                self.message_user(request, "Save a verified global mapping before applying it to devices.", messages.ERROR)
            elif action == "preview_bulk" and bulk.is_valid():
                preview_devices = bulk.cleaned_data["devices"]
                conflicts = devices_with_slot_conflicts(preview_devices, current.slots)
                preview_token = signing.dumps({"ids": [device.pk for device in preview_devices], "slots": current.slots},
                                             salt=BULK_PREVIEW_SALT)
            elif action == "apply_bulk":
                return self.apply_bulk(request)

        return render(request, "admin/attendance/globalfingerslotconfiguration/configure.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta,
            "title": "Global Finger-slot Configuration", "form": form, "source_form": source,
            "bulk_form": bulk, "preview_source": preview_source, "preview_devices": preview_devices,
            "preview_token": preview_token, "conflicts": conflicts, "confirm_verified": confirm_verified,
            "configured": len(current.slots), "return_url": reverse("admin:index"),
        })

    @transaction.atomic
    def apply_bulk(self, request):
        try:
            preview = signing.loads(request.POST.get("preview_token", ""), salt=BULK_PREVIEW_SALT, max_age=3600)
        except signing.BadSignature:
            self.message_user(request, "Preview the affected devices again before applying changes.", messages.ERROR)
            return redirect(GLOBAL_CONFIG_URL)
        current = global_slot_mapping()
        devices = Device.objects.filter(pk__in=preview["ids"], use_global_finger_slots=False)
        if preview["slots"] != current.slots or devices.count() != len(preview["ids"]):
            self.message_user(request, "The mapping or selected devices changed. Review a new preview.", messages.ERROR)
        elif request.POST.get("confirm_bulk") != "on":
            self.message_user(request, "Confirm device compatibility before applying the global mapping.", messages.ERROR)
        elif devices_with_slot_conflicts(devices, current.slots) and request.POST.get("confirm_conflicts") != "on":
            self.message_user(request, "Preview and acknowledge the fingerprint slot conflicts before applying.", messages.ERROR)
        else:
            count = devices.update(use_global_finger_slots=True)
            configuration = self.model.objects.get(pk=1)
            self.log_change(request, configuration, f"Applied global finger slots to {count} device(s).")
            self.message_user(request, f"Global configuration applied to {count} device(s).", messages.SUCCESS)
        return redirect(GLOBAL_CONFIG_URL)
