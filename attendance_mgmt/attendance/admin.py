import sqlite3
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.signing import BadSignature
from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_http_methods

from .fingerprint_admin import GLOBAL_CONFIG_URL, GlobalFingerSlotAdmin
from .deletion import affected_counts, delete_local_record
from .fingerprint_slots import FINGERS, devices_with_slot_conflicts, global_slot_mapping, slot_mapping
from .forms import DeviceAdminForm, FingerSlotForm
from .organization import apply_preview, preview_token, review
from .branch_assignments import reconcile as reconcile_memberships
from .models import BranchAssignment, FingerprintSync
from .models import (
    APIUser, AutoFetchDeviceLog, AutoFetchDeviceStatus, AutoFetchLog, AutoFetchSchedule,
    Device, FingerprintCapture, GlobalFingerSlotConfiguration, LocalIP, RoleSyncSettings, TerminalOperator,
)
# Register your models here.

class UnifiedDeleteMixin:
    def get_actions(self, request):
        actions = super().get_actions(request)
        if "delete_selected" in actions:
            actions["delete_selected"] = (type(self).delete_selected_local, "delete_selected", "Delete selected records")
        return actions

    def delete_selected_local(self, request, queryset):
        if not self.has_delete_permission(request):
            raise PermissionDenied
        records = list(queryset)
        try:
            with transaction.atomic():
                for record in records:
                    delete_local_record(record)
        except DatabaseError:
            self.message_user(request, "Deletion failed. No records were changed.", messages.ERROR)
            return
        self.log_deletions(request, records)
        self.message_user(request, f"{len(records)} record(s) deleted.", messages.SUCCESS)

    def delete_view(self, request, object_id, extra_context=None):
        obj = get_object_or_404(self.model, pk=object_id)
        if not self.has_delete_permission(request, obj):
            raise PermissionDenied
        if request.method == "GET":
            get_token(request)
            return JsonResponse({"label": str(obj), "counts": affected_counts(obj)})
        if request.method != "POST":
            return JsonResponse({"error": "Method not allowed."}, status=405)
        label = str(obj)
        try:
            delete_local_record(obj)
        except DatabaseError:
            return JsonResponse({"error": "Deletion failed. No records were changed."}, status=409)
        self.log_deletions(request, [obj])
        self.message_user(request, f"{label} was deleted.", messages.SUCCESS)
        return redirect(f"admin:{self.model._meta.app_label}_{self.model._meta.model_name}_changelist")


class UnifiedDeleteAdmin(UnifiedDeleteMixin, admin.ModelAdmin):
    pass


class UnifiedUserAdmin(UnifiedDeleteMixin, UserAdmin):
    pass


class UnifiedGroupAdmin(UnifiedDeleteMixin, GroupAdmin):
    pass


admin.site.unregister(get_user_model())
admin.site.register(get_user_model(), UnifiedUserAdmin)
admin.site.unregister(Group)
admin.site.register(Group, UnifiedGroupAdmin)
admin.site.register(APIUser, UnifiedDeleteAdmin)
admin.site.register(LocalIP, UnifiedDeleteAdmin)
admin.site.register(GlobalFingerSlotConfiguration, GlobalFingerSlotAdmin)


@admin.register(FingerprintSync)
class FingerprintSyncAdmin(UnifiedDeleteAdmin):
    list_display = ("device", "enabled", "interval", "status", "last_success")
    list_editable = ("interval",)
    fields = ("device", "serial", "enabled", "interval", "status", "message", "last_success", "backup")
    readonly_fields = ("device", "serial", "status", "message", "last_success", "backup")
    actions = None

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    has_view_permission = has_change_permission
    has_module_permission = has_change_permission

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.enabled = bool(obj.enabled and obj.approved_identity and obj.backup)
        obj.next_run = None
        fields = ["enabled", "interval", "next_run"]
        if not obj.enabled and obj.request in ("sync", "import"):
            obj.request = obj.preview = obj.approved_identity = ""
            obj.status = "Pending"
            fields.extend(["request", "preview", "approved_identity", "status"])
        obj.save(update_fields=fields)


@admin.register(RoleSyncSettings)
class RoleSyncSettingsAdmin(UnifiedDeleteAdmin):
    list_display = ("__str__", "enabled", "worker_status", "last_success")
    readonly_fields = ("last_success", "worker_status", "heartbeat")
    fieldsets = (
        (None, {"fields": ("enabled", "interval", "worker_status", "last_success")}),
        ("Advanced settings", {"fields": ("outbound", "inbound", "retry", "heartbeat"), "classes": ("collapse",)}),
    )
    actions = None

    @admin.display(description="Background worker status")
    def worker_status(self, obj):
        from django.utils import timezone

        if obj.worker_state == "Stopped" or not obj.heartbeat:
            return "Stopped"
        if (timezone.now() - obj.heartbeat).total_seconds() > max(120, obj.interval * 2):
            return "Heartbeat overdue"
        return obj.worker_state

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def save_model(self, request, obj, form, change):
        obj.save(update_fields=form.changed_data)


@admin.register(TerminalOperator)
class TerminalOperatorAdmin(UnifiedDeleteAdmin):
    list_display = ("operator", "profile")

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_change_permission = has_view_permission
    has_add_permission = has_view_permission
    has_delete_permission = has_view_permission
    has_module_permission = has_view_permission

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "operator":
            kwargs["queryset"] = db_field.related_model.objects.filter(is_superuser=False)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(BranchAssignment)
class BranchAssignmentAdmin(UnifiedDeleteAdmin):
    list_display = ("employee", "device", "active", "excluded")
    search_fields = ("employee__first_name", "employee__last_name", "device__name", "=employee__employee_id")
    list_filter = ("excluded", "active", "device")
    readonly_fields = ("employee", "device", "active")
    list_select_related = ("employee", "device")

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    has_view_permission = has_change_permission
    has_module_permission = has_change_permission

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.active = False
        obj.save(update_fields=["excluded", "active"])
        reconcile_memberships(obj.employee_id)


@admin.register(Device)
class DeviceAdmin(UnifiedDeleteAdmin):
    change_form_template = "admin/attendance/device/change_form.html"
    form = DeviceAdminForm
    fields = (*DeviceAdminForm.Meta.fields, "confirm_slot_conflicts")
    list_display = ("name", "ip", "branch")
    list_editable = ("branch",)
    search_fields = ("name", "ip")
    list_filter = ("branch",)
    actions = None

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        match = getattr(request, "resolver_match", None)
        if db_field.name == "branch" and match and match.url_name == "attendance_device_changelist":
            # The changelist renders one editable form per device. Freeze the
            # branch options once so rendering does not query branches per row.
            choices = getattr(request, "_device_branch_choices", None)
            if choices is None:
                choices = tuple(
                    ([('', field.empty_label)] if field.empty_label is not None else []) +
                    [(field.prepare_value(branch), field.label_from_instance(branch))
                     for branch in field.queryset]
                )
                request._device_branch_choices = choices
            field.choices = choices
        return field

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        form = context["adminform"].form
        use_global = (form["use_global_finger_slots"].value() if "use_global_finger_slots" in form.fields
                      else obj.use_global_finger_slots)
        context.update(global_slot_form=FingerSlotForm(initial=global_slot_mapping().slots), use_global_slots=use_global)
        return super().render_change_form(request, context, add, change, form_url, obj)

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        obj.save(update_fields=set(form.changed_data) - {"confirm_slot_conflicts"})

    def get_urls(self):
        return [
            path("branch-preview/", self.admin_site.admin_view(self.branch_preview),
                 name="attendance_device_branch_preview"),
            path("<int:device_id>/finger-slots/", self.admin_site.admin_view(self.finger_slots),
                 name="attendance_device_finger_slots"),
        ] + super().get_urls()

    @method_decorator(require_http_methods(["GET", "POST"]))
    def branch_preview(self, request):
        if not self.has_change_permission(request) or not request.user.has_perm("attendance.view_branch"):
            raise PermissionDenied
        if request.method == "POST":
            try:
                with transaction.atomic():
                    changed, backup = apply_preview(request.POST, request.user.pk)
                    for device in changed:
                        self.log_change(request, device, f"Assigned to {device.branch} (#{device.branch_id})")
            except BadSignature:
                messages.warning(request, "Preview changed or expired. Review the updated matches.")
                return redirect("admin:attendance_device_branch_preview")
            except (sqlite3.Error, OSError):
                messages.error(request, "Could not verify the database backup. No assignments were saved.")
                return redirect("admin:attendance_device_branch_preview")
            if backup:
                messages.success(request, f"Assigned {len(changed)} devices. Backup: {backup}")
            else:
                messages.info(request, "No devices selected.")
            return redirect("admin:attendance_device_changelist")
        rows, options, snapshot = review()
        return render(request, "admin/attendance/device/branch_preview.html", {
            **self.admin_site.each_context(request), "title": "Review device branches",
            "rows": rows, "options": options, "preview": preview_token(snapshot, request.user.pk),
        })

    @method_decorator(require_http_methods(["GET", "POST"]))
    def finger_slots(self, request, device_id):
        device = get_object_or_404(Device, pk=device_id)
        can_change = self.has_change_permission(request, device)
        if not self.has_view_or_change_permission(request, device) or (request.method == "POST" and not can_change):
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
        editable = can_change and not device.use_global_finger_slots
        action = request.POST.get("action")
        if request.method == "POST" and not editable:
            raise PermissionDenied
        initial = mapping.slots
        if action == "load_global" and not device.finger_slot_map:
            initial = global_slot_mapping().slots
        form = FingerSlotForm(request.POST if action == "save" else None, initial=initial,
                              selected_finger=selected_finger if editable else "")
        conflicts = False
        if action == "save" and form.is_valid():
            conflicts = form.cleaned_data != mapping.slots and bool(devices_with_slot_conflicts([device], form.cleaned_data))
            if conflicts and request.POST.get("confirm_conflicts") != "on":
                form.add_error(None, "Review the fingerprint slot conflicts and confirm to save.")
            elif Device.objects.filter(pk=device.pk, use_global_finger_slots=False).update(finger_slot_map=form.cleaned_data):
                self.log_change(request, device, "Saved custom finger slots.")
                self.message_user(request, "Custom finger-slot configuration saved.", messages.SUCCESS)
                return redirect(return_url)
            else:
                self.message_user(request, "The device mode changed. Review the current configuration.", messages.WARNING)
                return redirect(request.get_full_path())
        return render(request, "admin/attendance/device/finger_slots.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta,
            "title": "Finger-slot configuration", "device": device, "form": form,
            "mapping": mapping, "return_url": return_url, "editable": editable,
            "can_change": can_change, "conflicts": conflicts,
            "preview_global": action == "load_global" and bool(initial) and not device.finger_slot_map,
            "selected_finger_label": FINGERS.get(selected_finger, ""),
        })

@admin.register(AutoFetchSchedule)
class AutoFetchScheduleAdmin(UnifiedDeleteAdmin):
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
class AutoFetchLogAdmin(UnifiedDeleteAdmin):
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
class AutoFetchDeviceLogAdmin(UnifiedDeleteAdmin):
    list_per_page = 50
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
class AutoFetchDeviceStatusAdmin(UnifiedDeleteAdmin):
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
