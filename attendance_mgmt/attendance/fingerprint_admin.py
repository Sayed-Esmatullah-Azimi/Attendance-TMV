from django import forms
from django.contrib import admin, messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_http_methods

from .fingerprint_slots import FINGERS, devices_with_slot_conflicts, global_slot_mapping, validate_slots
from .forms import DeviceChoiceField, FingerSlotForm
from .models import Device, DeviceCompatibility
from . import device_compatibility as hardware
from .fingerprint_device import DeviceBusy
from .fingerprint_slots import slot_mapping
from .transfer_devices import Conflict


GLOBAL_CONFIG_URL = "admin:attendance_globalfingerslotconfiguration_changelist"
APPROVED_SLOTS = {finger: slot for slot, finger in enumerate(FINGERS)}


class LoadDeviceSlotsForm(forms.Form):
    source_device = DeviceChoiceField(
        label="Device with a verified mapping",
        queryset=Device.objects.exclude(finger_slot_map={}).select_related("branch").order_by("name", "pk"),
    )


class GlobalFingerSlotAdmin(admin.ModelAdmin):
    def get_model_perms(self, request):
        return {"change": self.has_change_permission(request)}

    def get_urls(self):
        return [
            path("<int:pk>/compatibility/", self.admin_site.admin_view(self.compatibility),
                 name="attendance_device_compatibility"),
            path("", self.admin_site.admin_view(self.configure), name="attendance_globalfingerslotconfiguration_changelist"),
        ]

    @method_decorator(require_http_methods(["POST"]))
    def compatibility(self, request, pk):
        if not self.has_change_permission(request) or not request.user.has_perm("attendance.change_device"):
            raise PermissionDenied
        device = get_object_or_404(Device, pk=pk)
        if request.POST.get("action") == "check":
            try:
                report = hardware.scan(device)
            except (DeviceBusy, Conflict):
                return JsonResponse({"error": "Device busy. Retry later."}, status=409)
            return JsonResponse({"state": report.state})
        with transaction.atomic():
            reports = DeviceCompatibility.objects.select_for_update().in_bulk(field_name="device_id")
            mapping = slot_mapping(device)
            token = hardware.evaluate(device, mapping, reports)["token"]
            try:
                evidence = signing.loads(request.POST.get("token", ""), salt=hardware.SALT, max_age=900)
                if not token or evidence != signing.loads(token, salt=hardware.SALT):
                    raise signing.BadSignature
            except signing.BadSignature:
                return JsonResponse({"error": "Review the current mapping again."}, status=409)
            result = request.POST.get("observation")
            if result not in ("match", "different") or request.POST.get("observed") != "on":
                return JsonResponse({"error": "Confirm physical evidence first."}, status=400)
            report = reports[pk]
            report.observation = dict(evidence[0], matches=result == "match")
            report.observed_by = request.user
            report.observed_at = timezone.now()
            report.save(update_fields=["observation", "observed_by", "observed_at"])
            self.log_change(request, device,
                            f"Device #{pk} physical slot comparison: {result}.")
        return JsonResponse({"saved": True})

    @method_decorator(require_http_methods(["GET", "POST"]))
    def configure(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        action = request.POST.get("action")
        current = global_slot_mapping()
        form = FingerSlotForm(request.POST if action == "save" else None, initial=current.slots)
        source = LoadDeviceSlotsForm(request.POST if action == "load" else None)
        can_apply_bulk = request.user.has_perm("attendance.change_device")
        preview_source = None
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
        elif action == "approve_all":
            if not can_apply_bulk:
                raise PermissionDenied
            return self.approve_all(request)

        inventory = []
        devices = Device.objects.select_related("branch").order_by("name", "pk") if (
            can_apply_bulk or request.user.has_perm("attendance.view_device")) else Device.objects.none()
        reports = DeviceCompatibility.objects.in_bulk(field_name="device_id")
        known_conflicts = devices_with_slot_conflicts(devices, current.slots) if current.slots else set()
        for device in devices:
            mapping = current if device.use_global_finger_slots else validate_slots(device.finger_slot_map, "Custom")
            inventory.append(dict(device=device, mode=mapping.source, slots=len(mapping.slots),
                                  error=mapping.error, edit=can_apply_bulk,
                                  approved=bool(device.use_global_finger_slots and device.global_mapping_approved_at
                                                and device.global_mapping_approved_slots == current.slots),
                                  conflict=device.pk in known_conflicts,
                                  **hardware.evaluate(device, mapping, reports)))
        return render(request, "admin/attendance/globalfingerslotconfiguration/configure.html", {
            "inventory": inventory, "global_count": sum(row["mode"] == "Global" for row in inventory),
            "approved_count": sum(row["approved"] for row in inventory),
            "known_conflicts": [row for row in inventory if row["conflict"]],
            **self.admin_site.each_context(request), "opts": self.model._meta,
            "title": "Global Finger-slot Configuration", "form": form, "source_form": source,
            "can_approve_all": can_apply_bulk, "preview_source": preview_source,
            "conflicts": conflicts, "confirm_verified": confirm_verified,
            "configured": len(current.slots), "return_url": reverse("admin:index"),
        })

    @transaction.atomic
    def approve_all(self, request):
        if request.POST.get("confirmed") != "yes":
            self.message_user(request, "Confirm the global mapping approval first.", messages.ERROR)
            return redirect(GLOBAL_CONFIG_URL)
        devices = Device.objects.select_for_update().all()
        conflicts = devices_with_slot_conflicts(devices, APPROVED_SLOTS)
        configuration, _ = self.model.objects.update_or_create(pk=1, defaults={"slots": APPROVED_SLOTS})
        count = devices.update(use_global_finger_slots=True, global_mapping_approved_at=timezone.now(),
                               global_mapping_approved_by=request.user, global_mapping_approved_slots=APPROVED_SLOTS)
        self.log_change(request, configuration, f"Admin approved global finger slots for {count} device(s); "
                        f"{len(conflicts)} known mapping conflict(s).")
        self.message_user(request, f"Admin Approved: {count} device(s). "
                          f"{len(conflicts)} known mapping conflict(s) are listed separately.", messages.SUCCESS)
        return redirect(GLOBAL_CONFIG_URL)
