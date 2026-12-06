from django.contrib import admin
from .models import APIUser, AutoFetchDeviceLog, AutoFetchDeviceStatus, AutoFetchLog, AutoFetchSchedule, Device, LocalIP
# Register your models here.

admin.site.register(Device)
admin.site.register(APIUser)
admin.site.register(LocalIP)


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
