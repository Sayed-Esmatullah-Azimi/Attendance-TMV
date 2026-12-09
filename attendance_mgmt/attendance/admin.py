from urllib.parse import urlencode
from uuid import UUID

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_http_methods

from .fingerprint_slots import FINGERS, slot_mapping, validate_slots
from .models import (
    APIUser, AutoFetchDeviceLog, AutoFetchDeviceStatus, AutoFetchLog, AutoFetchSchedule,
    Device, FingerprintCapture, LocalIP,
)
# Register your models here.

admin.site.register(APIUser)
admin.site.register(LocalIP)


class FingerSlotForm(forms.Form):
    def __init__(self, *args, selected_finger="", **kwargs):
        super().__init__(*args, **kwargs)
        for key, label in FINGERS.items():
            self.fields[key] = forms.TypedChoiceField(
                label=label, choices=[("", "Not configured"), *((slot, slot) for slot in range(10))],
                coerce=int, empty_value=None, required=key == selected_finger,
            )

    def clean(self):
        values = {finger: slot for finger, slot in super().clean().items() if slot is not None}
        if not self.errors:
            mapping = validate_slots(values, "local")
            if mapping.error:
                raise ValidationError(mapping.error)
        return values


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    change_form_template = "admin/attendance/device/change_form.html"
    fields = ("name", "ip", "password", "branch")
    list_display = ("name", "ip", "branch")
    list_filter = ("branch",)

    def get_urls(self):
        return [
            path("<int:device_id>/finger-slots/", self.admin_site.admin_view(self.finger_slots),
                 name="attendance_device_finger_slots"),
        ] + super().get_urls()

    @method_decorator(require_http_methods(["GET", "POST"]))
    def finger_slots(self, request, device_id):
        device = get_object_or_404(Device, pk=device_id)
        if not self.has_change_permission(request, device):
            raise PermissionDenied
        mapping = slot_mapping(device)
        return_url = reverse("admin:attendance_device_change", args=[device.pk])
        selected_finger = ""
        try:
            capture_id = UUID(request.GET.get("capture", ""))
        except ValueError:
            capture_id = None
        if capture_id and FingerprintCapture.objects.filter(
            pk=capture_id, enrollment__device=device, operator=request.user,
        ).exists():
            return_url = reverse("fingerprint_capture", args=[capture_id])
            finger = request.GET.get("finger")
            if finger in FINGERS:
                selected_finger = finger
                return_url += "?" + urlencode({"finger": finger})
        form = FingerSlotForm(request.POST if request.method == "POST" else None, initial=mapping.slots,
                              selected_finger=selected_finger)
        if request.method == "POST" and form.is_valid():
            device.finger_slot_map = form.cleaned_data
            device.save(update_fields=["finger_slot_map"])
            self.log_change(request, device, "Saved finger-slot configuration.")
            self.message_user(request, "Finger-slot configuration saved.", messages.SUCCESS)
            return redirect(return_url)
        return render(request, "admin/attendance/device/finger_slots.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta,
            "title": "Finger-slot configuration", "device": device, "form": form,
            "mapping": mapping, "diagnostic": mapping.diagnostic(device), "return_url": return_url,
            "selected_finger_label": FINGERS.get(selected_finger, ""),
        })

@admin.register(AutoFetchSchedule)
class AutoFetchScheduleAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "last_status",
        "last_run_at",
        "last_message",
    )
    fields = ("name", "last_run_at", "last_status", "last_message", "created_at", "updated_at")
    list_filter = ("last_status",)
    search_fields = ("name", "last_message")
    readonly_fields = fields
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AutoFetchLog)
class AutoFetchLogAdmin(admin.ModelAdmin):
    list_display = (
        "schedule",
        "started_at",
        "finished_at",
        "status",
        "fetch_start_date",
        "fetch_end_date",
        "total_devices",
        "success_count",
        "failed_count",
        "retry_success_count",
    )
    list_filter = ("status", "schedule")
    search_fields = ("schedule__name", "message")
    readonly_fields = (
        "schedule",
        "started_at",
        "finished_at",
        "status",
        "fetch_start_date",
        "fetch_end_date",
        "total_devices",
        "success_count",
        "failed_count",
        "retry_success_count",
        "message",
        "details",
    )

    def has_add_permission(self, request):
        return False


@admin.register(AutoFetchDeviceLog)
class AutoFetchDeviceLogAdmin(admin.ModelAdmin):
    list_display = (
        "device_name_snapshot",
        "device_ip_snapshot",
        "schedule",
        "action_type",
        "attempt_number",
        "fetch_start_date",
        "fetch_end_date",
        "started_at",
        "finished_at",
        "status",
        "records_fetched_count",
        "cms_status",
    )
    list_filter = ("schedule", "action_type", "status", "started_at")
    search_fields = ("device_name_snapshot", "device_ip_snapshot", "message", "error_detail")
    readonly_fields = (
        "run_log",
        "schedule",
        "device",
        "device_name_snapshot",
        "device_ip_snapshot",
        "action_type",
        "attempt_number",
        "fetch_start_date",
        "fetch_end_date",
        "started_at",
        "finished_at",
        "status",
        "message",
        "error_detail",
        "records_fetched_count",
        "cms_status",
        "duration_seconds",
        "created_at",
    )

    def has_add_permission(self, request):
        return False


@admin.register(AutoFetchDeviceStatus)
class AutoFetchDeviceStatusAdmin(admin.ModelAdmin):
    list_display = (
        "device_name_snapshot",
        "device_ip_snapshot",
        "schedule",
        "connection_status",
        "fetch_status",
        "disconnect_status",
        "final_status",
        "last_attempt_at",
        "last_success_at",
        "records_fetched_count",
        "attempt_count",
    )
    list_filter = ("schedule", "connection_status", "fetch_status", "disconnect_status", "final_status", "updated_at")
    search_fields = ("device_name_snapshot", "device_ip_snapshot", "last_error_message")
    readonly_fields = (
        "device",
        "schedule",
        "device_name_snapshot",
        "device_ip_snapshot",
        "connection_status",
        "fetch_status",
        "disconnect_status",
        "final_status",
        "last_attempt_at",
        "last_success_at",
        "last_error_message",
        "records_fetched_count",
        "attempt_count",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False
