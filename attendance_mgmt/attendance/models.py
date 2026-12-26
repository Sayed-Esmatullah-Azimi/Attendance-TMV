import uuid

from django.conf import settings
from django.db import models
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.utils import timezone


def default_fetch_start_date():
    return timezone.localdate() - timezone.timedelta(days=1)


def default_fetch_end_date():
    return timezone.localdate()

class Device(models.Model):
    name = models.CharField(max_length=255)
    ip = models.GenericIPAddressField()
    password = models.CharField(max_length=255)
    branch = models.ForeignKey("Branch", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="devices")
    finger_slot_map = models.JSONField(default=dict, blank=True, editable=False)
    use_global_finger_slots = models.BooleanField(default=True, verbose_name="Use Global Finger-slot Configuration")
    global_mapping_approved_at = models.DateTimeField(null=True, blank=True, editable=False)
    global_mapping_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="approved_device_finger_mappings", editable=False,
    )
    global_mapping_approved_slots = models.JSONField(default=dict, blank=True, editable=False)
    remote_enrollment_enabled = models.BooleanField(
        default=True,
        verbose_name="Enable Remote Fingerprint Enrollment",
    )

    def __str__(self):
        return self.name

    @property
    def assignment_label(self):
        label = f"{self.name} ({self.branch if self.branch_id is not None else 'Branch not assigned'})"
        return f"{label} · #{self.pk}" if getattr(self, "duplicate_name", False) else label

class RoleSyncSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    enabled = models.BooleanField("Automatic role synchronization", default=True)
    outbound = models.BooleanField("Django to device sync", default=True)
    inbound = models.BooleanField("Device to Django sync", default=True)
    interval = models.PositiveIntegerField("Synchronization interval (seconds)", default=60,
                                           validators=[MinValueValidator(1), MaxValueValidator(86400)])
    retry = models.BooleanField("Automatic retry", default=True)
    last_success = models.DateTimeField("Last successful synchronization", null=True, editable=False)
    heartbeat = models.DateTimeField(null=True, editable=False)
    worker_state = models.CharField(max_length=32, default="Stopped", editable=False)

    class Meta:
        verbose_name = verbose_name_plural = "Role synchronization"
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name="single_role_sync_config")]

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]

    def __str__(self):
        return "Role synchronization"


class GlobalFingerSlotConfiguration(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    slots = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Global finger-slot configuration"
        verbose_name_plural = "Global finger-slot configuration"
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name="single_global_finger_slot_config")]

    def clean(self):
        from .fingerprint_slots import validate_slots

        super().clean()
        mapping = validate_slots(self.slots, "Global")
        if mapping.error:
            raise ValidationError({"slots": mapping.error})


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

    schedule = models.ForeignKey(AutoFetchSchedule, on_delete=models.SET_NULL, null=True, related_name="logs")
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
    schedule = models.ForeignKey(AutoFetchSchedule, on_delete=models.SET_NULL, null=True, related_name="device_logs")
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
        indexes = [models.Index(fields=["-started_at", "device_name_snapshot", "action_type"],
                                name="device_log_recent_idx")]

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


class DeviceConnectionStatus(models.Model):
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    FAILED = "failed"
    STATUS_CHOICES = [
        (CONNECTED, "Connected"),
        (DISCONNECTED, "Disconnected"),
        (FAILED, "Failed"),
    ]

    device = models.OneToOneField(Device, on_delete=models.CASCADE, related_name="manual_connection_status")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    message = models.CharField(max_length=255, blank=True)
    checked_at = models.DateTimeField(auto_now=True)


class DeviceAttendanceStatus(models.Model):
    COMPLETED = "completed"
    FAILED = "failed"
    STATUS_CHOICES = [(COMPLETED, "Completed"), (FAILED, "Failed")]

    device = models.OneToOneField(Device, on_delete=models.CASCADE, related_name="manual_attendance_status")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    message = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


def cms_choices(*values):
    return [(value, value) for value in values]


class Branch(models.Model):
    branch_id = models.BigAutoField(primary_key=True)
    type = models.CharField(max_length=15, choices=cms_choices(
        "school", "campus", "head office", "training center", "kindergarten", "primary school",
    ))
    branch_type = models.CharField(max_length=10, choices=cms_choices("central", "provincial"),
                                   default="central", db_default="central")
    branch_name = models.CharField(max_length=100, null=True, blank=True)
    branch_name_tr = models.CharField(max_length=100, null=True, blank=True)
    branch_name_dr = models.CharField(max_length=100, null=True, blank=True)
    branch_name_ps = models.CharField(max_length=100, null=True, blank=True)
    code = models.CharField(max_length=10, null=True, blank=True, unique=True, db_collation="nocase")
    branch_code = models.CharField(max_length=45, null=True, blank=True)
    filename = models.CharField(max_length=255, null=True, blank=True)
    province = models.CharField(max_length=45, null=True, blank=True)
    school_region = models.CharField(max_length=5, choices=cms_choices("north", "south"),
                                     null=True, blank=True)
    phone_number = models.CharField(max_length=45, null=True, blank=True)
    email = models.CharField(max_length=45, null=True, blank=True)
    established_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=8, choices=cms_choices("Active", "Inactive"),
                              null=True, blank=True)
    school_type = models.CharField(max_length=255, null=True, blank=True)
    language = models.CharField(max_length=5, choices=cms_choices("dr", "en", "tr", "ps", "other"),
                                default="dr", db_default="dr")
    school_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    finance_code = models.CharField(max_length=255, null=True, blank=True)
    school_principal = models.CharField(max_length=255, null=True, blank=True)
    school_principal_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    transaction_code = models.CharField(max_length=255, null=True, blank=True)
    serial_no = models.BigIntegerField(null=True, blank=True)
    refund_serial_no = models.IntegerField(
        null=True, blank=True, default=0, db_default=0,
        validators=[MinValueValidator(-(2 ** 31)), MaxValueValidator(2 ** 31 - 1)],
    )
    transaction_allow_date = models.DateField(null=True, blank=True)
    finance_pathname = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(null=True, blank=True, editable=False)
    updated_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        db_table = "branches"
        ordering = ["branch_name", "branch_id"]

    def __str__(self):
        return self.branch_name or self.branch_name_dr or self.branch_name_tr or f"Branch {self.pk}"


# The CMS provides lookup indexes on these columns. The import validates in-scope
# references after reading all three tables, including forward references.
class Department(models.Model):
    department_id = models.BigAutoField(primary_key=True)
    department_name = models.CharField(max_length=255)
    department_name_tr = models.CharField(max_length=255, null=True, blank=True)
    branch = models.ForeignKey(Branch, db_column="branch_id", on_delete=models.SET_NULL,
                               db_constraint=False, null=True, blank=True)
    type = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(null=True, blank=True, editable=False)
    updated_at = models.DateTimeField(null=True, blank=True, editable=False)
    department_head = models.ForeignKey(
        "Employee", db_column="department_head", on_delete=models.SET_NULL,
        db_constraint=False, null=True, blank=True, related_name="headed_departments",
    )
    alternative_department_head = models.ForeignKey(
        "Employee", db_column="alternative_department_head", on_delete=models.SET_NULL,
        db_constraint=False, null=True, blank=True, related_name="alternate_headed_departments",
    )
    parent_department = models.ForeignKey(
        "self", db_column="parent_department", on_delete=models.SET_NULL,
        db_constraint=False, null=True, blank=True, related_name="children",
    )

    class Meta:
        db_table = "departments"
        ordering = ["department_name", "department_id"]

    def __str__(self):
        return self.department_name

    def clean(self):
        seen = {self.pk}
        parent_id = self.parent_department_id
        while parent_id is not None:
            if parent_id in seen:
                raise ValidationError({"parent_department": "Choose a parent outside this hierarchy cycle."})
            seen.add(parent_id)
            parent_id = Department.objects.filter(pk=parent_id).values_list(
                "parent_department_id", flat=True,
            ).first()


class Employee(models.Model):
    employee_id = models.BigAutoField(primary_key=True)
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    father_name = models.CharField(max_length=100, null=True, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=6, choices=cms_choices("Male", "Female", "Other"),
                              null=True, blank=True)
    photo = models.CharField(max_length=255, null=True, blank=True)
    marital_status = models.CharField(max_length=8, choices=cms_choices(
        "Single", "Married", "Engaged", "Divorced", "Widowed",
    ), null=True, blank=True)
    national_id = models.CharField(max_length=20, null=True, blank=True)
    hire_date = models.DateField(null=True, blank=True)
    employment_status = models.CharField(max_length=18, choices=cms_choices(
        "Active", "Hiring in Progress", "Terminated", "On Leave", "Resigned",
    ), null=True, blank=True)
    department = models.ForeignKey(Department, db_column="department_id", on_delete=models.SET_NULL,
                                   db_constraint=False, null=True, blank=True)
    job_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    position = models.CharField(max_length=255, null=True, blank=True)
    manager = models.ForeignKey("self", db_column="manager_id", on_delete=models.SET_NULL,
                                db_constraint=False, null=True, blank=True, related_name="reports")
    phone_number = models.CharField(max_length=50, null=True, blank=True)
    email = models.CharField(max_length=50, null=True, blank=True, db_collation="nocase")
    address_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    staff = models.CharField(max_length=100, null=True, blank=True)
    salary_staff = models.CharField(max_length=255, null=True, blank=True)
    salary_job_title = models.CharField(max_length=255, null=True, blank=True)
    job_type = models.CharField(max_length=100, null=True, blank=True)
    major = models.CharField(max_length=100, null=True, blank=True)
    experience = models.CharField(max_length=100, null=True, blank=True)
    corporate_email = models.CharField(max_length=255, null=True, blank=True)
    contract_type = models.CharField(max_length=45, null=True, blank=True)
    nationality = models.CharField(max_length=100, null=True, blank=True)
    ethnicity = models.CharField(max_length=255, null=True, blank=True)
    province = models.CharField(max_length=100, null=True, blank=True)
    district = models.CharField(max_length=100, null=True, blank=True)
    village = models.CharField(max_length=100, null=True, blank=True)
    education_level = models.CharField(max_length=100, null=True, blank=True)
    goverment_employee = models.CharField("government employee", max_length=45, null=True, blank=True)
    disability = models.CharField(max_length=45, null=True, blank=True)
    disability_status = models.CharField(max_length=45, null=True, blank=True)
    tin_number = models.CharField(max_length=45, null=True, blank=True)
    blood_group = models.CharField(max_length=255, null=True, blank=True)
    terminated_date = models.DateField(null=True, blank=True)
    cover_letter = models.TextField(null=True, blank=True)
    is_foreign_employee = models.BooleanField(default=False, db_default=False)
    branch = models.ForeignKey(Branch, db_column="branch_id", on_delete=models.SET_NULL,
                               db_constraint=False, null=True, blank=True)
    created_at = models.DateTimeField(null=True, blank=True, editable=False)
    updated_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        db_table = "employees"
        ordering = ["last_name", "first_name", "employee_id"]
        constraints = [
            models.UniqueConstraint(fields=["email"], condition=~models.Q(email=""),
                                    name="employees_email_unique"),
        ]

    def __str__(self):
        return " ".join(part for part in (self.first_name, self.last_name) if part)


class TerminalProfile(models.Model):
    def __str__(self):
        return f"{self.employee} · {self.user_id} · {self.get_role_display()}"

    class Role(models.TextChoices):
        INVALID = "invalid", "Invalid"
        USER = "user", "User"
        ENROLLER = "enroller", "Enroller"
        MANAGER = "manager", "Manager"
        SUPERVISOR = "supervisor", "Supervisor"

    class Verification(models.TextChoices):
        FINGERPRINT = "fingerprint", "Fingerprint"
        CARD = "card", "Card"
        PASSWORD = "password", "Password"

    employee = models.OneToOneField(Employee, on_delete=models.CASCADE, related_name="terminal_profile")
    user_id = models.CharField(max_length=64)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.USER)
    verification_mode = models.CharField(max_length=16, choices=Verification.choices,
                                         default=Verification.FINGERPRINT)
    card_number = models.CharField(max_length=64, blank=True)
    password_hash = models.CharField(max_length=255, blank=True, editable=False)

    class Meta:
        permissions = [
            ("manage_terminal_roles", "Change employee terminal roles"),
            ("assign_supervisor", "Manage Supervisor accounts and device administrator privileges"),
            ("sync_terminal_roles", "Synchronize employee roles on assigned terminals"),
        ]


class TerminalProvisioning(models.Model):
    profile = models.OneToOneField(TerminalProfile, on_delete=models.CASCADE, related_name="provisioning")
    sealed = models.BinaryField(editable=False)
    card_token = models.CharField(max_length=64, null=True, unique=True, editable=False)
    has_password = models.BooleanField(default=False, editable=False)

    class Meta:
        default_permissions = ()


class TerminalOperator(models.Model):
    operator = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    profile = models.OneToOneField(TerminalProfile, on_delete=models.CASCADE)

    def __str__(self):
        return f"{self.operator} · {self.profile.employee}"


class ActiveEnrollments(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(active=True)


class BranchAssignment(models.Model):
    """Local membership only. Never used for terminal access or synchronization."""
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="branch_assignments")
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="branch_assignments")
    active = models.BooleanField(default=True, editable=False)
    excluded = models.BooleanField(default=False, verbose_name="Exclude from automatic assignment")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["employee", "device"], name="unique_local_employee_device"),
            models.CheckConstraint(condition=~models.Q(active=True, excluded=True), name="excluded_device_inactive"),
        ]

    def __str__(self):
        return f"{self.employee} · {self.device} #{self.device_id}"


class DeviceEnrollment(models.Model):
    active = models.BooleanField(default=True, editable=False)
    objects = ActiveEnrollments()
    all_objects = models.Manager()
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="enrollments")
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="enrollments")
    user_id = models.CharField("terminal User ID / PIN", max_length=64, null=True, blank=True)
    uid = models.PositiveBigIntegerField("internal device UID", null=True, blank=True)
    verified_pin = models.CharField(max_length=64, blank=True, editable=False)
    verified_uid = models.PositiveBigIntegerField(null=True, editable=False)
    verified_name = models.CharField(max_length=201, blank=True, editable=False)
    role_import_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, editable=False,
                                       on_delete=models.SET_NULL, related_name="+")
    role_import_binding = models.CharField(max_length=128, blank=True, editable=False)
    role_import_disabled = models.BooleanField(null=True, editable=False)

    class Meta:
        ordering = ["device__name", "user_id"]
        constraints = [
            models.UniqueConstraint(fields=["device", "user_id"], condition=models.Q(active=True),
                                    name="unique_terminal_user_id"),
            models.UniqueConstraint(fields=["device", "uid"], condition=models.Q(active=True),
                                    name="unique_terminal_uid"),
            models.UniqueConstraint(fields=["device", "employee"], condition=models.Q(active=True, user_id__isnull=True),
                                    name="unique_device_assignment_without_pin"),
        ]

    @property
    def registration_status(self):
        if self.user_id and self.uid and self.verified_pin == self.user_id and self.verified_uid == self.uid:
            return "Verified"
        return "Pending Registration" if self.user_id or self.uid else "Assigned"

    @property
    def outside_employee_branch(self):
        return self.device.branch_id != self.employee.branch_id


class TerminalRoleEvent(models.Model):
    source = models.CharField(max_length=8, default="Django")
    terminal = models.CharField(max_length=64, blank=True)
    queued = models.BooleanField(default=False)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, related_name="+", on_delete=models.SET_NULL)
    employee_id = models.PositiveBigIntegerField(db_index=True)
    device_id = models.PositiveBigIntegerField(null=True)
    enrollment = models.ForeignKey(DeviceEnrollment, on_delete=models.SET_NULL, null=True, related_name="role_events")
    identity = models.CharField(max_length=64, blank=True)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    created = models.DateTimeField(auto_now_add=True)
    previous_role = models.CharField(max_length=16, blank=True)
    role = models.CharField(max_length=16)
    previous_privilege = models.PositiveSmallIntegerField(null=True)
    privilege = models.PositiveSmallIntegerField(null=True)
    result = models.CharField(max_length=24)
    message = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-pk"]
        default_permissions = ("view",)


class FingerprintCapture(models.Model):
    class State(models.TextChoices):
        READY = "ready", "Ready"
        CONNECTING = "connecting", "Connecting to terminal"
        OCCUPIED = "occupied", "Finger slot already enrolled"
        WAITING = "waiting", "Waiting for fingerprint on device"
        MANUAL = "manual", "Enroll on the terminal"
        READING = "reading", "Reading fingerprint from terminal"
        PENDING = "pending", "Fingerprint on device — local save pending"
        SAVED = "saved", "Fingerprint saved locally"
        CANCELLED = "cancelled", "Cancelled"
        TIMEOUT = "timeout", "Timed out"
        ERROR = "error", "Incomplete"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    enrollment = models.ForeignKey(DeviceEnrollment, on_delete=models.CASCADE, related_name="captures")
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    pin = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.READY)
    message = models.CharField(max_length=255, blank=True)
    finger = models.CharField(max_length=24, blank=True)
    slot = models.PositiveSmallIntegerField(null=True)
    slot_approved = models.BooleanField(default=False)
    planned_uid = models.PositiveIntegerField(null=True)
    registered = models.BooleanField(default=False)
    verified = models.BooleanField(default=False)
    previous_digest = models.CharField(max_length=64, blank=True)
    verified_digest = models.CharField(max_length=64, blank=True)
    cancel_requested = models.BooleanField(default=False)

    class Meta:
        permissions = [("enroll_fingerprint", "Can enroll fingerprints on attendance terminals")]


class FingerprintSync(models.Model):
    device = models.OneToOneField(Device, on_delete=models.CASCADE, related_name="fingerprint_sync")
    administrator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    enabled = models.BooleanField(default=False)
    interval = models.PositiveIntegerField("Interval (seconds)", default=3600,
        validators=[MinValueValidator(60), MaxValueValidator(604800)])
    serial = models.CharField(max_length=128, blank=True)
    approved_identity = models.CharField(max_length=64, blank=True)
    preview = models.CharField(max_length=64, blank=True)
    request = models.CharField(max_length=16, blank=True)
    status = models.CharField(max_length=32, default="Pending")
    message = models.CharField(max_length=200, blank=True)
    progress = models.PositiveSmallIntegerField(default=0)
    failures = models.PositiveIntegerField(default=0)
    report = models.JSONField(default=dict)
    last_attempt = models.DateTimeField(null=True)
    last_success = models.DateTimeField(null=True)
    next_run = models.DateTimeField(null=True)
    backup = models.CharField(max_length=128, blank=True)

    class Meta:
        verbose_name = "Fingerprint synchronization"
        verbose_name_plural = verbose_name

    def __str__(self):
        return str(self.device)


class DeviceCompatibility(models.Model):
    device = models.OneToOneField(Device, on_delete=models.CASCADE, related_name="compatibility")
    address = models.GenericIPAddressField()
    checked_at = models.DateTimeField()
    state = models.CharField(max_length=32)
    serial = models.CharField(max_length=128, blank=True)
    metadata = models.JSONField(default=dict)
    # Keep direct evidence separate from transient reachability and inferred matches.
    observation = models.JSONField(default=dict)
    observed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    observed_at = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()


class FingerprintTemplate(models.Model):
    enrollment = models.ForeignKey(DeviceEnrollment, on_delete=models.CASCADE, related_name="fingerprints")
    slot = models.PositiveSmallIntegerField()
    finger = models.CharField(max_length=24)
    captured_at = models.DateTimeField()
    ciphertext = models.BinaryField(editable=False)
    source_serial = models.CharField(max_length=128, blank=True)
    source_pin = models.CharField(max_length=64, blank=True)
    source_uid = models.PositiveIntegerField(null=True)
    algorithm = models.PositiveIntegerField(null=True)
    registered_at = models.DateTimeField(null=True)
    valid = models.BooleanField(null=True)
    synced_at = models.DateTimeField(null=True)
    verified_at = models.DateTimeField(null=True)
    backup_status = models.CharField(max_length=24, default="Saved Locally")

    @property
    def hand(self):
        return self.finger.partition("_")[0].title()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["enrollment", "slot"], name="unique_enrollment_finger_slot"),
        ]

    @property
    def finger_label(self):
        return self.finger.replace("_", " ").capitalize()


class TerminalArchive(models.Model):
    """Last downloaded terminal profile. Credentials are sealed against the enrollment and manifest."""
    enrollment = models.OneToOneField(DeviceEnrollment, on_delete=models.CASCADE, related_name="archive")
    serial = models.CharField(max_length=128)
    algorithm = models.PositiveIntegerField(null=True)
    manifest = models.JSONField(default=dict)
    sealed = models.BinaryField(editable=False)
    downloaded = models.DateTimeField(default=timezone.now)
    warning = models.CharField(max_length=255, blank=True)

    class Meta:
        default_permissions = ()


class EmployeeExchange(models.Model):
    """Durable, operator-owned download or local copy with per-registration checkpoints."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    source = models.ForeignKey(Device, null=True, on_delete=models.SET_NULL)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    state = models.CharField(max_length=24, default="Scanning")
    options = models.JSONField(default=dict)
    message = models.CharField(max_length=255, blank=True)
    backup = models.CharField(max_length=128, blank=True)
    cancelled = models.BooleanField(default=False)

    class Meta:
        default_permissions = ()


class ExchangeEntry(models.Model):
    job = models.ForeignKey(EmployeeExchange, related_name="entries", on_delete=models.CASCADE)
    device_id = models.PositiveBigIntegerField()
    key = models.PositiveBigIntegerField()
    name = models.CharField(max_length=201)
    pin = models.CharField(max_length=64)
    employee_id = models.PositiveBigIntegerField(null=True)
    stamp = models.CharField(max_length=64)
    status = models.CharField(max_length=32, default="Pending")
    message = models.CharField(max_length=255, blank=True)
    target_uid = models.PositiveIntegerField(null=True)
    writing = models.BooleanField(default=False)
    fingerprints = models.PositiveIntegerField(default=0)
    missing = models.PositiveIntegerField(default=0)
    detail = models.JSONField(default=dict)

    class Meta:
        default_permissions = ()
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["job", "device_id", "key"], name="unique_exchange_member")]


def protect_transfer_history(collector, field, transfers, using):
    """Retained for historical migrations; current transfer links use SET_NULL."""
    if transfers.filter(started__isnull=False).exists():
        models.PROTECT(collector, field, transfers, using)
    models.CASCADE(collector, field, transfers, using)


def detach_transfer_history(collector, field, transfers, using):
    """Discard unstarted previews and retain completed transfer evidence."""
    models.CASCADE(collector, field, transfers.filter(started__isnull=True), using)
    models.SET_NULL(collector, field, transfers.filter(started__isnull=False), using)


class EmployeeTransfer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.ForeignKey(Device, null=True, on_delete=detach_transfer_history, related_name="outgoing_transfers")
    destination = models.ForeignKey(Device, null=True, on_delete=detach_transfer_history, related_name="incoming_transfers")
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    operation = models.CharField(max_length=4, choices=[("copy", "Copy"), ("move", "Move")])
    identities = models.CharField(max_length=64)
    status = models.CharField(max_length=32, default="Preview")
    created = models.DateTimeField(auto_now_add=True)
    started = models.DateTimeField(null=True)
    finished = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ("view",)
        permissions = [
            ("copy_employees", "Copy employees between terminals"),
            ("move_employees", "Move employees between terminals"),
            ("view_transfer_history", "View employee transfer history"),
            ("retry_transfers", "Retry failed transfers"),
            ("transfer_privileged", "Transfer privileged terminal accounts"),
        ]


class TransferItem(models.Model):
    transfer = models.ForeignKey(EmployeeTransfer, on_delete=models.CASCADE, related_name="items")
    enrollment_id = models.PositiveBigIntegerField()
    employee_id = models.PositiveBigIntegerField()
    name = models.CharField(max_length=201)
    pin = models.CharField(max_length=64)
    uid = models.PositiveIntegerField(null=True)
    target_uid = models.PositiveIntegerField(null=True)
    fingerprint_count = models.PositiveSmallIntegerField(default=0)
    signature = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=48, default="Pending")
    message = models.CharField(max_length=255, blank=True)
    writing = models.BooleanField(default=False)
    removing = models.BooleanField(default=False)

    class Meta:
        default_permissions = ()
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["transfer", "enrollment_id"], name="one_item_per_assignment"),
        ]


class CMSImportBaseline(models.Model):
    table = models.CharField(max_length=20)
    record_id = models.PositiveBigIntegerField()
    field_digests = models.JSONField()

    class Meta:
        permissions = [("import_cms", "Can preview and apply CMS imports")]
        constraints = [
            models.UniqueConstraint(fields=["table", "record_id"], name="unique_cms_import_baseline"),
        ]

