from django import forms
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.views.decorators.debug import sensitive_variables

from .fingerprint_slots import FINGERS, devices_with_slot_conflicts, global_slot_mapping, validate_slots
from .fingerprint_targets import device_choices, eligible_devices, picker_id
from . import branch_assignments
from .models import Branch, Department, Device, DeviceEnrollment, Employee, TerminalProfile
from . import roles


class FingerSlotForm(forms.Form):
    def __init__(self, *args, selected_finger="", **kwargs):
        super().__init__(*args, **kwargs)
        for key in FINGERS:
            self.fields[key] = forms.TypedChoiceField(
                label=key.split("_")[1].title(),
                choices=[("", "Not configured"), *((slot, slot) for slot in range(10))],
                coerce=int, empty_value=None, required=key == selected_finger,
            )

    @property
    def hands(self):
        return [(hand.title(), [self[key] for key in FINGERS if key.startswith(hand + "_")])
                for hand in ("left", "right")]

    def clean(self):
        slots = {finger: slot for finger, slot in super().clean().items() if slot is not None}
        if not self.errors:
            mapping = validate_slots(slots, "verified configuration")
            if mapping.error:
                raise ValidationError(mapping.error)
        return slots


class DeviceAdminForm(forms.ModelForm):
    confirm_slot_conflicts = forms.BooleanField(
        label="I acknowledge the fingerprint slot conflicts", required=False,
    )

    class Meta:
        model = Device
        fields = ("name", "ip", "password", "branch", "remote_enrollment_enabled", "use_global_finger_slots")

    def clean(self):
        values = super().clean()
        if self.instance.pk and "use_global_finger_slots" in self.changed_data and not values.get("confirm_slot_conflicts"):
            mapping = (global_slot_mapping() if values["use_global_finger_slots"]
                       else validate_slots(self.instance.finger_slot_map, "Custom"))
            if devices_with_slot_conflicts([self.instance], mapping.slots):
                self.add_error("confirm_slot_conflicts", "The selected mode conflicts with saved fingerprint slots. Existing fingerprints keep their original slots. Confirm to continue.")
        return values


EMPLOYEE_SECTIONS = {
    "Organization": ("branch", "department", "position", "employment_status"),
    "Employment": ("staff", "salary_staff", "salary_job_title", "job_type", "contract_type",
                   "manager", "job_id", "hire_date", "terminated_date", "is_foreign_employee",
                   "goverment_employee"),
    "Personal information": ("father_name", "date_of_birth", "gender", "marital_status", "photo",
                             "national_id", "nationality", "ethnicity", "blood_group", "disability",
                             "disability_status", "tin_number"),
    "Contact and address": ("phone_number", "email", "corporate_email", "address_id",
                            "province", "district", "village"),
    "Qualifications": ("education_level", "major", "experience", "cover_letter"),
}
EMPLOYEE_MAIN = ("user_id", "name", "role")


class ManagementForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field, forms.DateField):
                field.widget = forms.DateInput(
                    format="%Y-%m-%d", attrs={"type": "date", "data-hr-date": "true"},
                )
            elif isinstance(field, forms.CharField):
                field.strip = False

    def clean(self):
        values = super().clean()
        for name, field in self.fields.items():
            if isinstance(field, forms.CharField) and field.required and not values.get(name, "").strip():
                if name not in self.errors:
                    self.add_error(name, "This field is required.")
        return values


class BranchForm(ManagementForm):
    class Meta:
        model = Branch
        fields = "__all__"


class DepartmentForm(ManagementForm):
    class Meta:
        model = Department
        fields = ("department_name", "department_name_tr", "branch", "parent_department",
                  "type", "department_head", "alternative_department_head")

    def __init__(self, *args, can_view_employees=False, fixed_branch=None, fixed_parent=None,
                 scoped=False, **kwargs):
        super().__init__(*args, **kwargs)
        if scoped:
            for name, value in (("branch", fixed_branch), ("parent_department", fixed_parent)):
                self.initial[name] = value
                self.fields[name].disabled = True
        if not can_view_employees:
            del self.fields["department_head"]
            del self.fields["alternative_department_head"]


class CMSLongTextField(forms.CharField):
    def has_changed(self, initial, data):
        def normalize(value):
            return (value or "").replace("\r\n", "\n").replace("\r", "\n")

        return super().has_changed(normalize(initial), normalize(data))


class BranchChoiceWidget:
    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if hasattr(value, "instance"):
            branch_id = value.instance.branch_id
            option["attrs"]["data-choice-branch"] = "" if branch_id is None else str(branch_id)
        return option


class DepartmentSelect(BranchChoiceWidget, forms.Select):
    pass


class DeviceCheckboxes(BranchChoiceWidget, forms.CheckboxSelectMultiple):
    pass


class DepartmentChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, department):
        label = department.branch if department.branch_id is not None else "Shared"
        return f"{department} ({label})"


class DeviceChoiceLabels:
    def label_from_instance(self, device):
        return device.assignment_label


class DeviceChoiceField(DeviceChoiceLabels, forms.ModelChoiceField):
    pass


class DeviceMultipleChoiceField(DeviceChoiceLabels, forms.ModelMultipleChoiceField):
    pass


class EmployeeForm(ManagementForm):
    user_id = forms.CharField(label="User ID", max_length=64)
    name = forms.CharField(label="Name", max_length=201)
    role = forms.ChoiceField(label="User Role", choices=TerminalProfile.Role.choices, initial=TerminalProfile.Role.USER)
    verification_mode = forms.ChoiceField(label="Verification method", choices=TerminalProfile.Verification.choices,
                                          required=False)
    card_number = forms.CharField(label="Card Number", max_length=64, required=False)
    password = forms.CharField(
        label="Password", max_length=128, required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    department = DepartmentChoiceField(
        queryset=Department.objects.select_related("branch"), required=False, widget=DepartmentSelect,
        empty_label="Not assigned",
    )
    add_devices = DeviceMultipleChoiceField(
        queryset=Device.objects.none(), required=False, widget=DeviceCheckboxes, label="Devices",
    )
    remove_devices = DeviceMultipleChoiceField(
        queryset=Device.objects.none(), required=False, widget=forms.CheckboxSelectMultiple,
        label="Remove existing assignments",
    )
    confirm_remove_devices = forms.BooleanField(required=False, label="Confirm removal of the selected device assignments")
    keep_outside_devices = forms.BooleanField(
        required=False, label="Keep the remaining assignments outside the selected branch",
    )

    class Meta:
        model = Employee
        fields = tuple(name for section in EMPLOYEE_SECTIONS.values() for name in section)
        field_classes = {"cover_letter": CMSLongTextField}

    def __init__(self, *args, user, department_context=None, branch_context=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.department_context = department_context
        self.creating = self.instance._state.adding
        self.operator = user
        self.profile = getattr(self.instance, "terminal_profile", None) if self.instance.pk is not None else None
        self.initial.update({
            "name": str(self.instance).strip(),
            "user_id": self.profile.user_id if self.profile else "",
            "role": self.profile.role if self.profile else TerminalProfile.Role.USER,
            "verification_mode": self.profile.verification_mode if self.profile else TerminalProfile.Verification.FINGERPRINT,
            "card_number": self.profile.card_number if self.profile else "",
        })
        self.fields["name"].strip = True
        self.fields["role"].choices = [
            (value, label) for value, label in ((roles.Role.USER, "User"), (roles.Role.SUPERVISOR, "Supervisor"))
            if roles.can_change(user, self.initial["role"], value)
        ]
        if self.initial["role"] not in (roles.Role.USER, roles.Role.SUPERVISOR):
            self.fields["role"].choices = [("", "Keep current role")] + list(self.fields["role"].choices)
            self.fields["role"].required = False
        self.fields["role"].widget.attrs["aria-describedby"] = "role-summary"
        link = getattr(user, "terminaloperator", None)
        if link and link.profile.role in roles.LOCAL_ROLES:
            unit = link.profile.employee
            self.fields["branch"].queryset = Branch.objects.filter(pk=unit.branch_id)
            self.fields["department"].queryset = Department.objects.filter(pk=unit.department_id)
            self.fields["manager"].queryset = Employee.objects.filter(
                branch_id=unit.branch_id, department_id=unit.department_id,
            )
            self.fields["branch"].required = self.fields["department"].required = True
            if link.profile.role == roles.Role.ENROLLER and not self.instance._state.adding:
                for name in self.Meta.fields:
                    if name in self.fields:
                        self.fields[name].disabled = True
        if self.profile and self.profile.password_hash:
            self.fields["password"].help_text = "Leave blank to keep the saved password."
        self.original_branch_id = self.instance.branch_id
        self.original_department_id = self.instance.department_id
        self.fields["branch"].empty_label = "Not assigned"
        if self.instance._state.adding:
            self.fields["branch"].required = self.fields["department"].required = True
        self.context_branch = branch_context
        if department_context is not None:
            self.initial["department"] = department_context.pk
            self.fields["department"].disabled = True
            if department_context.branch_id is not None:
                self.context_branch = department_context.branch
            if self.context_branch:
                self.initial["branch"] = self.context_branch.pk
                self.fields["branch"].disabled = True
        elif self.instance._state.adding and self.is_bound and not self.data.get("branch"):
            department_id = picker_id(self.data.get("department"))
            if department_id is not None:
                branch_id = self.fields["department"].queryset.filter(pk=department_id).values_list(
                    "branch_id", flat=True,
                ).first()
                if branch_id is not None:
                    self.data = self.data.copy()
                    self.data["branch"] = str(branch_id)

        self.can_view_assignments = user.has_perm("attendance.view_deviceenrollment")
        self.assignments = []
        self.local_devices = []
        if self.can_view_assignments and not self.instance._state.adding:
            assignments = self.instance.enrollments.select_related("device__branch")
            local = self.instance.branch_assignments.filter(active=True).select_related("device")
            if link and link.profile.role in roles.LOCAL_ROLES:
                assignments = assignments.filter(device__branch_id=unit.branch_id)
                local = local.filter(device__branch_id=unit.branch_id)
            self.local_devices = list(local)
            self.assignments = list(assignments)
        linked_ids = {assignment.device_id for assignment in self.assignments}
        if self.can_view_assignments and user.has_perm("attendance.add_deviceenrollment"):
            choices = device_choices().filter(pk__in=branch_assignments.eligible_devices().values("pk"))
            if not self.creating:
                excluded = self.instance.branch_assignments.filter(excluded=True).values("device_id")
                choices = choices.exclude(pk__in=excluded)
            self.fields["add_devices"].queryset = choices.exclude(pk__in=linked_ids).order_by("name", "pk")
        else:
            del self.fields["add_devices"]
        if self.assignments and user.has_perm("attendance.delete_deviceenrollment"):
            self.fields["remove_devices"].queryset = device_choices().filter(
                pk__in=linked_ids,
            ).order_by("name", "pk")
        else:
            del self.fields["remove_devices"]
            del self.fields["confirm_remove_devices"]
        if not self.assignments:
            del self.fields["keep_outside_devices"]
        if link and link.profile.role in roles.LOCAL_ROLES:
            for field in ("add_devices", "remove_devices"):
                if field in self.fields:
                    self.fields[field].queryset = self.fields[field].queryset.filter(branch_id=unit.branch_id)

    @property
    def kept_outside_assignments(self):
        branch = self["branch"].value()
        return [assignment for assignment in self.assignments
                if ("" if assignment.device.branch_id is None else str(assignment.device.branch_id))
                != ("" if branch is None else str(branch))]

    @sensitive_variables("values")
    def clean(self):
        values = super().clean()
        branch = values.get("branch")
        branch_id = branch.pk if branch else None
        department = values.get("department")
        if self.department_context is not None:
            for name, expected in (("branch", branch_id), ("department", self.department_context.pk)):
                if name in self.data and self.data.get(name) != ("" if expected is None else str(expected)):
                    self.add_error(None, "The selected department and branch must match the tree location.")
                    break
        if department and department.branch_id is not None and department.branch_id != branch_id:
            if (branch_id, department.pk) != (self.original_branch_id, self.original_department_id):
                self.add_error("department", "Choose a department from the selected branch or a shared department.")

        if values.get("employment_status") in branch_assignments.INACTIVE:
            if self.data.get("action") == "save_enroll":
                self.add_error("employment_status", "Inactive employees cannot start a registration.")
            if "add_devices" in values:
                values["add_devices"] = []
        elif self.creating and branch_id and "add_devices" in values:
            # A fingerprint session authorizes registration on its selected scanner.
            # All other branch devices retain their local-only memberships.
            if self.data.get("action") == "save_enroll" and self.data.get("fingerprint_device"):
                target = picker_id(self.data["fingerprint_device"])
                values["add_devices"] = list(self.fields["add_devices"].queryset.filter(pk=target))
                if not values["add_devices"]:
                    self.add_error("add_devices", "Choose an eligible scanner at the employee's branch.")
            elif not values["add_devices"]:
                values["add_devices"] = list(self.fields["add_devices"].queryset.filter(branch_id=branch_id))
        if any(device.branch_id != branch_id for device in values.get("add_devices", ())):
            self.add_error("add_devices", "Choose devices from the selected branch.")
        if values.get("remove_devices"):
            if not values.get("confirm_remove_devices"):
                self.add_error("confirm_remove_devices", "Confirm removal before saving these assignments.")
            if self.instance.enrollments.filter(device__in=values["remove_devices"]).filter(
                Q(captures__isnull=False) | Q(fingerprints__isnull=False),
            ).exists():
                self.add_error("remove_devices", "Assignments with fingerprint or capture history cannot be removed.")
        user_id = values.get("user_id")
        role = values.get("role")
        if role == roles.Role.INVALID:
            if self.data.get("action") == "save_enroll":
                self.add_error("role", roles.DISABLED)
            if values.get("password") or values.get("card_number", "") != self.initial["card_number"]:
                self.add_error("role", "Disabled accounts cannot enroll new credentials.")
        if role and roles.Role.SUPERVISOR in (role, self.initial["role"]) and not self.operator.has_perm(
            "attendance.assign_supervisor"
        ):
            self.add_error("role", "Supervisor accounts require separate authorization.")
        if user_id and not user_id.strip():
            self.add_error("user_id", "Enter a valid User ID.")
        if user_id and role != roles.Role.INVALID:
            mode = values.get("verification_mode")
            if mode == TerminalProfile.Verification.CARD and not values.get("card_number", "").strip():
                self.add_error("card_number", "Enter a card number for card verification.")
            if mode == TerminalProfile.Verification.PASSWORD and not values.get("password") and not (
                self.profile and self.profile.password_hash
            ):
                self.add_error("password", "Enter a password for password verification.")
            if "add_devices" in values and DeviceEnrollment.objects.filter(
                device__in=values["add_devices"], user_id=user_id,
            ).exists():
                self.add_error("user_id", "This User ID is already assigned on a selected device.")
        if "branch" in values and branch_id != self.original_branch_id:
            removed = {device.pk for device in values.get("remove_devices", ())}
            if any(assignment.device_id not in removed and assignment.device.branch_id != branch_id
                   for assignment in self.assignments):
                if not values.get("keep_outside_devices"):
                    self.add_error("keep_outside_devices", "Choose whether to keep or remove these assignments.")
        return values

    def clean_role(self):
        return self.cleaned_data.get("role") or self.initial["role"]

    def clean_verification_mode(self):
        return self.cleaned_data.get("verification_mode") or self.initial["verification_mode"]

    def clean_name(self):
        name = self.cleaned_data["name"]
        if name != self.initial["name"]:
            parts = name.split(maxsplit=1)
            if any(len(part) > 100 for part in parts):
                raise forms.ValidationError("The first word and remaining name can each contain up to 100 characters.")
        return name

    def save(self, commit=True):
        if self.instance._state.adding or "name" in self.changed_data:
            parts = self.cleaned_data["name"].split(maxsplit=1)
            self.instance.first_name = parts[0]
            self.instance.last_name = parts[1] if len(parts) == 2 else ""
        return super().save(commit=commit)

    @sensitive_variables()
    def _save_m2m(self):
        super()._save_m2m()
        # These explicit choices leave all other assignments and their PINs intact.
        removed = [device.pk for device in self.cleaned_data.get("remove_devices", ())]
        if removed:
            for device_id in removed:
                branch_assignments.exclude_pair(self.instance.pk, device_id)
            self.instance.enrollments.filter(device_id__in=removed).delete()
        user_id = self.cleaned_data.get("user_id")
        previous = self.profile.role if self.profile else ""
        if user_id:
            current = TerminalProfile.objects.filter(employee=self.instance).values_list("role", flat=True).first()
            if (current or "") != previous or not roles.can_change(
                self.operator, previous or roles.Role.USER, self.cleaned_data["role"]
            ):
                raise ValidationError("The role changed or is not authorized. Reload the employee.")
            profile = self.profile or TerminalProfile(employee=self.instance)
            profile.user_id = user_id
            profile.role = self.cleaned_data["role"]
            profile.verification_mode = self.cleaned_data["verification_mode"]
            profile.card_number = self.cleaned_data["card_number"]
            if self.cleaned_data["password"]:
                profile.password_hash = make_password(self.cleaned_data["password"])
            profile.save()
        added = [self.instance.enrollments.create(device=device, user_id=user_id or None)
                 for device in self.cleaned_data.get("add_devices", ())]
        if user_id and (previous != profile.role or added):
            roles.record_change(self.operator, self.instance, previous, profile.role, added=added)

    def clean_email(self):
        value = self.cleaned_data["email"]
        if value and Employee.objects.filter(email=value).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("An employee already uses this email address.")
        return value


class DeviceEnrollmentForm(ManagementForm):
    device = DeviceChoiceField(
        queryset=Device.objects.none(), empty_label="Select a terminal",
        error_messages={"invalid_choice": "Select an unlinked device at the employee’s branch."},
    )

    class Meta:
        model = DeviceEnrollment
        fields = ("device", "user_id", "uid")
        labels = {"user_id": "Terminal User ID / PIN", "uid": "Internal device UID"}
        help_texts = {"uid": "Optional terminal user UID. The device itself has a separate Device ID."}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding:
            employee = self.instance.employee
            self.fields["device"].queryset = eligible_devices(
                user, employee.branch_id, employee.pk,
            ).filter(assigned_to_employee=False)
            if employee.employment_status in branch_assignments.INACTIVE:
                self.fields["device"].queryset = Device.objects.none()
        else:
            self.fields["device"].queryset = Device.objects.select_related("branch").filter(pk=self.instance.device_id)
            self.fields["device"].disabled = True

    @property
    def assignments(self):
        return self.instance.employee.enrollments.select_related("device__branch")

    @property
    def empty_reason(self):
        branch_id = self.instance.employee.branch_id
        if branch_id is None:
            return "no_branch"
        if self.fields["device"].queryset.exists():
            return ""
        if self.assignments.filter(device__branch_id=branch_id).exists():
            return "all_linked"
        return "no_devices"

    def clean_user_id(self):
        value = self.cleaned_data["user_id"]
        if value is not None and not value.strip():
            return None
        return value

    def clean(self):
        values = super().clean()
        if self.instance.pk and {"user_id", "uid"}.intersection(self.changed_data):
            if self.instance.fingerprints.exists():
                raise forms.ValidationError("This assignment has saved fingerprints. Its verified identity cannot be changed here.")
        return values


class CMSImportForm(forms.Form):
    branches = forms.FileField(label="Branches CSV", widget=forms.FileInput(attrs={"accept": ".csv"}))
    departments = forms.FileField(label="Departments CSV", widget=forms.FileInput(attrs={"accept": ".csv"}))
    employees = forms.FileField(label="Employees CSV", widget=forms.FileInput(attrs={"accept": ".csv"}))
    preview_token = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, table=None, **kwargs):
        super().__init__(*args, **kwargs)
        if table is not None:
            for name in self.fields.keys() - {table, "preview_token"}:
                del self.fields[name]


