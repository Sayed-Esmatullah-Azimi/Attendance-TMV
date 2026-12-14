from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.utils.deprecation import MiddlewareMixin

from .models import DeviceEnrollment, Employee, FingerprintCapture
from .roles import Role, role_for


def scoped_employees(user, queryset):
    link = getattr(user, "terminaloperator", None)
    if not link or link.profile.role == Role.SUPERVISOR:
        return queryset
    unit = link.profile.employee
    if not unit.branch_id or not unit.department_id:
        return queryset.none()
    queryset = queryset.filter(branch_id=unit.branch_id, department_id=unit.department_id)
    if link.profile.role == Role.ENROLLER:
        return queryset.exclude(terminal_profile__role__in=[Role.SUPERVISOR, Role.MANAGER, Role.ENROLLER, Role.INVALID])
    return queryset.exclude(terminal_profile__role=Role.SUPERVISOR)


class TerminalAccess(MiddlewareMixin):
    employee_views = {
        "employees", "add_employee", "add_department_employee", "edit_employee", "employee_details",
        "add_enrollment", "edit_enrollment", "fingerprint_devices", "fingerprint_connection",
        "fingerprint_capture", "sync_employee_role", "enroll_assigned",
    }

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not request.user.is_authenticated:
            return
        match = request.resolver_match
        if match.namespace == "admin" and match.url_name in ("login", "logout", "password_change", "password_change_done"):
            return
        link = getattr(request.user, "terminaloperator", None)
        if not link:
            return
        role = link.profile.role
        if role == Role.SUPERVISOR:
            if not match.namespace:
                if view_func.__module__ == "polls.views":
                    permission = "view_autofetchdevicelog" if match.url_name == "index" else "change_device"
                elif view_func.__module__ == "attendance.views":
                    permission = "view_device" if match.url_name == "index" else "change_device"
                else:
                    return
                if not request.user.has_perm(f"attendance.{permission}"):
                    raise PermissionDenied
            return
        if role not in (Role.MANAGER, Role.ENROLLER):
            raise PermissionDenied
        request.terminal_unit = link.profile.employee
        if match.url_name == "index":
            if view_func.__module__ == "polls.views":
                if role != Role.MANAGER or not request.user.has_perm("attendance.view_autofetchdevicelog"):
                    raise PermissionDenied
                request.log_branch = link.profile.employee.branch_id
                if not request.log_branch:
                    raise PermissionDenied
                return
            return redirect("employees")
        if match.namespace or match.url_name not in self.employee_views:
            raise PermissionDenied
        unit = request.terminal_unit
        if not unit.branch_id or not unit.department_id:
            raise PermissionDenied
        if match.url_name == "sync_employee_role" and role != Role.MANAGER:
            raise PermissionDenied
        if view_kwargs.get("department_pk", unit.department_id) != unit.department_id:
            raise PermissionDenied
        employee_id = view_kwargs.get("pk")
        if match.url_name == "fingerprint_capture":
            employee_id = FingerprintCapture.objects.filter(
                pk=employee_id, enrollment__device__branch_id=unit.branch_id,
            ).values_list("enrollment__employee_id", flat=True).first()
            if employee_id is None:
                raise PermissionDenied
        if "enrollment_pk" in view_kwargs and not DeviceEnrollment.objects.filter(
            pk=view_kwargs["enrollment_pk"], device__branch_id=unit.branch_id,
        ).exists():
            raise PermissionDenied
        if employee_id is not None:
            employee = scoped_employees(request.user, Employee.objects.all()).filter(pk=employee_id).first()
            if not employee or (request.method == "POST" and employee.pk == unit.pk):
                raise PermissionDenied
            if match.url_name != "employee_details" and role_for(employee) == Role.MANAGER:
                raise PermissionDenied
