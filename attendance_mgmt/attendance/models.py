from django.db import models
from django.core.exceptions import ValidationError
from django.utils import timezone


def default_fetch_start_date():
    return timezone.localdate() - timezone.timedelta(days=1)


def default_fetch_end_date():
    return timezone.localdate()

class Device(models.Model):
    name = models.CharField(max_length=255)
    ip = models.GenericIPAddressField()
    password = models.CharField(max_length=255)

    def __str__(self):
        return self.name

class APIUser(models.Model):
    username = models.CharField(max_length=255)
    password = models.CharField(max_length=255) 

class LocalIP(models.Model):
	local_IP = models.GenericIPAddressField()


class AutoFetchSchedule(models.Model):
    STATUS_SUCCESS = "success"
    STATUS_FAILED = "failed"
    STATUS_SKIPPED = "skipped"
    STATUS_RUNNING = "running"

    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
        (STATUS_RUNNING, "Running"),
    ]

    INTERVAL_CHOICES = [
        (5, "Every 5 minutes"),
        (10, "Every 10 minutes"),
        (15, "Every 15 minutes"),
        (30, "Every 30 minutes"),
        (60, "Every 60 minutes"),
        (120, "Every 120 minutes"),
    ]

    name = models.CharField(max_length=255)
    start_time = models.TimeField()
    end_time = models.TimeField()
    fetch_start_date = models.DateField(default=default_fetch_start_date)
    fetch_end_date = models.DateField(default=default_fetch_end_date)
    interval_minutes = models.PositiveSmallIntegerField(choices=INTERVAL_CHOICES, default=5)
    is_active = models.BooleanField(default=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_SKIPPED)
    last_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_time", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        today = timezone.localdate()
        errors = {}

        if self.fetch_start_date and self.fetch_start_date > today:
            errors["fetch_start_date"] = "Fetch start date cannot be in the future."
        if self.fetch_end_date and self.fetch_end_date > today:
            errors["fetch_end_date"] = "Fetch end date cannot be in the future."
        if self.fetch_start_date and self.fetch_end_date and self.fetch_start_date > self.fetch_end_date:
            errors["fetch_start_date"] = "Fetch start date must be before or equal to fetch end date."
            errors["fetch_end_date"] = "Fetch end date must be after or equal to fetch start date."

        if errors:
            raise ValidationError(errors)

    @property
    def next_expected_run(self):
        if not self.is_active:
            return None
        if self.last_run_at:
            return self.last_run_at + timezone.timedelta(minutes=self.interval_minutes)
        return None


class AutoFetchLog(models.Model):
    STATUS_SUCCESS = AutoFetchSchedule.STATUS_SUCCESS
    STATUS_FAILED = AutoFetchSchedule.STATUS_FAILED
    STATUS_SKIPPED = AutoFetchSchedule.STATUS_SKIPPED
    STATUS_RUNNING = AutoFetchSchedule.STATUS_RUNNING

    schedule = models.ForeignKey(AutoFetchSchedule, on_delete=models.CASCADE, related_name="logs")
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=AutoFetchSchedule.STATUS_CHOICES)
    fetch_start_date = models.DateField(null=True, blank=True)
    fetch_end_date = models.DateField(null=True, blank=True)
    total_devices = models.PositiveIntegerField(default=0)
    success_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    retry_success_count = models.PositiveIntegerField(default=0)
    message = models.TextField(blank=True)
    details = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.schedule} - {self.status} - {self.started_at:%Y-%m-%d %H:%M}"


class AutoFetchDeviceLog(models.Model):
    ACTION_CONNECT = "connect"
    ACTION_FETCH = "fetch"

    STATUS_SUCCESS = "success"
    STATUS_FAILED = "failed"
    STATUS_SKIPPED = "skipped"
    STATUS_TIMEOUT = "timeout"
    STATUS_CMS_ERROR = "cms_error"
    STATUS_RUNNING = "running"
    STATUS_SUCCESS_AFTER_RETRY = "success_after_retry"
    STATUS_FAILED_AFTER_RETRY = "failed_after_retry"

    ACTION_CHOICES = [
        (ACTION_CONNECT, "Connect"),
        (ACTION_FETCH, "Fetch"),
    ]

    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
        (STATUS_TIMEOUT, "Timeout"),
        (STATUS_CMS_ERROR, "CMS Error"),
        (STATUS_RUNNING, "Running"),
        (STATUS_SUCCESS_AFTER_RETRY, "Success After Retry"),
        (STATUS_FAILED_AFTER_RETRY, "Failed After Retry"),
    ]

    run_log = models.ForeignKey(AutoFetchLog, on_delete=models.CASCADE, related_name="device_logs")
    schedule = models.ForeignKey(AutoFetchSchedule, on_delete=models.CASCADE, related_name="device_logs")
    device = models.ForeignKey(Device, on_delete=models.SET_NULL, null=True, blank=True, related_name="auto_fetch_logs")
    device_name_snapshot = models.CharField(max_length=255)
    device_ip_snapshot = models.GenericIPAddressField()
    action_type = models.CharField(max_length=20, choices=ACTION_CHOICES)
    fetch_start_date = models.DateField(null=True, blank=True)
    fetch_end_date = models.DateField(null=True, blank=True)
    attempt_number = models.PositiveSmallIntegerField(default=1)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    message = models.TextField(blank=True)
    error_detail = models.TextField(blank=True)
    records_fetched_count = models.PositiveIntegerField(default=0)
    cms_status = models.CharField(max_length=120, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-started_at", "device_name_snapshot", "action_type"]

    def __str__(self):
        return f"{self.device_name_snapshot} - {self.get_action_type_display()} - {self.get_status_display()}"

    @property
    def dashboard_status_label(self):
        if self.status == self.STATUS_SUCCESS_AFTER_RETRY:
            return "Success After Retry"
        if self.status == self.STATUS_FAILED_AFTER_RETRY:
            return "Failed After Retry"
        if self.action_type == self.ACTION_CONNECT and self.status == self.STATUS_SUCCESS:
            return "Connected"
        if self.action_type == self.ACTION_CONNECT and self.status == self.STATUS_FAILED:
            return "Connection Failed"
        if self.action_type == self.ACTION_FETCH and self.status == self.STATUS_SUCCESS:
            return "Fetch Successful"
        if self.action_type == self.ACTION_FETCH and self.status == self.STATUS_FAILED:
            return "Fetch Failed"
        return self.get_status_display()


class AutoFetchDeviceStatus(models.Model):
    STATUS_PENDING = "pending"
    STATUS_CONNECTING = "connecting"
    STATUS_CONNECTED = "connected"
    STATUS_FETCHING = "fetching"
    STATUS_FETCHED = "fetched"
    STATUS_DISCONNECTED = "disconnected"
    STATUS_FAILED = "failed"
    STATUS_TIMEOUT = "timeout"
    STATUS_SKIPPED = "skipped"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_CONNECTING, "Connecting"),
        (STATUS_CONNECTED, "Connected"),
        (STATUS_FETCHING, "Fetching"),
        (STATUS_FETCHED, "Fetched"),
        (STATUS_DISCONNECTED, "Disconnected"),
        (STATUS_FAILED, "Failed"),
        (STATUS_TIMEOUT, "Timeout"),
        (STATUS_SKIPPED, "Skipped"),
    ]

    device = models.OneToOneField(Device, on_delete=models.CASCADE, related_name="auto_fetch_status")
    schedule = models.ForeignKey(AutoFetchSchedule, on_delete=models.SET_NULL, null=True, blank=True, related_name="device_statuses")
    device_name_snapshot = models.CharField(max_length=255)
    device_ip_snapshot = models.GenericIPAddressField()
    connection_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    fetch_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    disconnect_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    final_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error_message = models.TextField(blank=True)
    records_fetched_count = models.PositiveIntegerField(default=0)
    attempt_count = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["device_name_snapshot"]

    def __str__(self):
        return f"{self.device_name_snapshot} - {self.get_final_status_display()}"

