from collections import defaultdict
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.views.debug import SafeExceptionReporterFilter
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from .cms_import import NULL_MARKER, TABLES, ImportPlan, Issue, apply_import, preview_import
from .fingerprint_service import ACTIVE_STATES
from .fingerprint_slots import FINGERS, global_slot_mapping, validate_slots
from .fingerprint_targets import eligible_devices, picker_id, picker_options
from .forms import (
    EMPLOYEE_MAIN, EMPLOYEE_SECTIONS, BranchForm, CMSImportForm, DepartmentForm,
    DeviceEnrollmentForm, EmployeeForm,
)
from .models import Branch, Department, Device, DeviceEnrollment, Employee, FingerprintCapture, FingerprintTemplate
from . import authentication_summary, roles
from .role_access import scoped_employees
from .branch_assignments import exclude_pair
from .models import BranchAssignment
from .role_sync import can_import, can_write, propagate, reconcile, set_import_policy, sync_role, synchronizing
from .models import RoleSyncSettings


def management_access(*permissions):
    def decorate(view):
        guarded = permission_required(
            tuple(f"attendance.{permission}" for permission in permissions), raise_exception=True,
        )(view)
        return never_cache(login_required(guarded, login_url="/admin/login/"))

    return decorate


class EmployeeExceptionFilter(SafeExceptionReporterFilter):
    def is_active(self, request):
        return True


CAPTURE_SALT = "attendance.fingerprint.form"


def capture_form_id(request):
    try:
        value, user, path = signing.loads(
            request.POST.get("fingerprint_form", ""), salt=CAPTURE_SALT, max_age=3600,
        )
        if user == str(request.user.pk) and path == request.path:
            return UUID(value)
    except (signing.BadSignature, ValueError):
        pass
    raise ValidationError("The enrollment form expired. Reload the employee page before starting again.")


def capture_target(request, form):
    device_id = picker_id(request.POST.get("fingerprint_device"))
    removed = {device.pk for device in form.cleaned_data.get("remove_devices", ())}
    choices = {device.pk for device in form.cleaned_data.get("add_devices", ())}
    choices.update(item.device_id for item in form.assignments if item.device_id not in removed)
    if device_id is None and len(choices) == 1:
        device_id = next(iter(choices))
    if choices and device_id not in choices:
        raise ValidationError("Choose one of the assigned devices for this scan.")
    if device_id is None:
        raise ValidationError("Select a specific terminal before enrolling.")
    branch = form.cleaned_data.get("branch")
    branch_id = branch.pk if branch else None
    device = eligible_devices(request.user, branch_id, form.instance.pk).filter(pk=device_id).first()
    pin = form.cleaned_data["user_id"]
    assigned = DeviceEnrollment.objects.filter(employee_id=form.instance.pk, device=device) if device else None
    if not device or device.pk in {item.pk for item in form.cleaned_data.get("remove_devices", ())}:
        raise ValidationError("Choose a terminal that will remain assigned to this employee.")
    if assigned.exists():
        if assigned.filter(user_id=pin).exists():
            return device
        if assigned.filter(user_id__isnull=True).count() == 1 and request.user.has_perm("attendance.change_deviceenrollment"):
            if not DeviceEnrollment.objects.filter(device=device, user_id=pin).exists():
                return device
        raise ValidationError("The terminal has another PIN or the PIN is unavailable. Review the device assignment.")
    if DeviceEnrollment.objects.filter(device=device, user_id=pin).exists():
        raise ValidationError("This User ID is already assigned to another employee on this terminal.")
    return device


def save_capture_mapping(request, employee, device, pin, capture_id):
    links = DeviceEnrollment.objects.filter(employee=employee, device=device)
    link = links.filter(user_id=pin).first()
    if link is None:
        link = links.filter(user_id__isnull=True).first()
        if link is None:
            link = DeviceEnrollment.objects.create(employee=employee, device=device, user_id=pin)
        else:
            link.user_id = pin
            link.save(update_fields=["user_id"])
    return begin_capture(request, link, capture_id)


def begin_capture(request, link, capture_id):
    pin = link.user_id
    attempts = FingerprintCapture.objects.filter(enrollment=link, pin=pin).exclude(
        state__in=(FingerprintCapture.State.SAVED, FingerprintCapture.State.CANCELLED),
    )
    # Resume the terminal holder first, even when an older UI created another draft.
    if not request.user.has_perm("attendance.change_device"):
        attempts = attempts.filter(operator=request.user)
    existing = (attempts.filter(state__in=ACTIVE_STATES).order_by("created_at", "pk").first()
                or attempts.order_by("-verified", "-created_at", "pk").first())
    return existing or FingerprintCapture.objects.create(pk=capture_id, operator=request.user, enrollment=link, pin=pin)


@management_access("view_employee", "view_deviceenrollment", "enroll_fingerprint")
@require_http_methods(["POST"])
@transaction.atomic
def enroll_assigned(request, pk, enrollment_pk):
    row = get_object_or_404(DeviceEnrollment.objects.select_related("employee__terminal_profile", "device"),
                            pk=enrollment_pk, employee_id=pk)
    role = roles.role_for(row.employee)
    if not row.user_id or role == roles.Role.INVALID or (
        role == roles.Role.SUPERVISOR and not roles.can_sync(request.user, row.device, role)
    ):
        raise PermissionDenied
    return redirect("fingerprint_capture", pk=begin_capture(request, row, uuid4()).pk)


def report_registration(request, employee, device_ids):
    rows = employee.enrollments.filter(device_id__in=device_ids).prefetch_related("role_events")
    verified = 0
    for row in rows:
        roles.describe_assignment(row, roles.role_for(employee))
        if (row.uid and row.verified_uid == row.uid and row.verified_pin == row.user_id
                and row.sync_status == "Synchronized" and row.role_event.privilege is not None):
            verified += 1
    if verified == len(device_ids):
        messages.success(request, f"Employee saved. Device registrations verified: {verified}.")
    else:
        messages.warning(request, f"Employee saved. Verified {verified} of {len(device_ids)} devices. "
                                  "Check Assigned devices for any outstanding registrations.")


@sensitive_variables("form")
def edit_record(request, form_class, title, return_url, *, instance=None, initial=None,
                sections=None, collapse_details=False, template_name="management/record_form.html", cancel_url=None,
                **form_options):
    employee_form = form_class is EmployeeForm
    can_capture = employee_form and request.user.has_perms((
        "attendance.view_deviceenrollment", "attendance.enroll_fingerprint",
    ))
    do_capture = employee_form and request.POST.get("action") == "save_enroll"
    if do_capture and not can_capture:
        raise PermissionDenied
    capture_id = None
    if employee_form:
        request.exception_reporter_filter = EmployeeExceptionFilter()
    form = form_class(request.POST if request.method == "POST" else None, instance=instance,
                      initial=initial, **form_options)
    if request.method == "POST":
        try:
            with transaction.atomic():
                if do_capture:
                    capture_id = capture_form_id(request)
                    if FingerprintCapture.objects.filter(pk=capture_id, operator=request.user).exists():
                        return redirect("fingerprint_capture", pk=capture_id)
                if form.is_valid():
                    device = capture_target(request, form) if do_capture else None
                    record = form.save(commit=False)
                    if record._state.adding:
                        if hasattr(record, "created_at"):
                            record.created_at = record.updated_at = timezone.now()
                        record.save()
                    else:
                        changed = [field.name for field in record._meta.concrete_fields
                                   if field.name in form.changed_data]
                        if isinstance(form, EmployeeForm) and "name" in form.changed_data:
                            changed.extend(("first_name", "last_name"))
                        if changed:
                            record.save(update_fields=changed)
                    form.save_m2m()
                    if device is not None:
                        run = save_capture_mapping(request, record, device, form.cleaned_data["user_id"], capture_id)
                        return redirect("fingerprint_capture", pk=run.pk)
                    if employee_form and form.cleaned_data.get("add_devices"):
                        device_ids = [item.pk for item in form.cleaned_data["add_devices"]]
                        transaction.on_commit(lambda: report_registration(request, record, device_ids), robust=True)
                    return redirect(return_url(record) if callable(return_url) else return_url)
        except ValidationError as exc:
            form.add_error(None, exc)
        except DatabaseError:
            form.add_error(None, "The record could not be saved. Reload and check for a conflicting edit.")

    if isinstance(form, EmployeeForm):
        main = [form[name] for name in EMPLOYEE_MAIN]
    elif collapse_details:
        main = [form["department_name"]]
        sections = {"Additional details": [name for name in form.fields if name != "department_name"]}
    else:
        main = list(form.visible_fields())
    expandable = [
        (label, [form[name] for name in names
                 if not isinstance(form, EmployeeForm) or name not in ("branch", "department")])
        for label, names in (sections or {}).items()
    ]
    capture_picker = None
    if can_capture:
        capture_picker = picker_options(request.user, picker_id(form["branch"].value()), form.instance.pk)
    return render(request, template_name, {
        "form": form, "main_fields": main, "sections": expandable,
        "role_descriptions": {"user": "Normal employee", "supervisor": "Device administrator",
                              "": "The saved role will stay unchanged."},
        "credential_fields": [form[name] for name in ("verification_mode", "card_number", "password")]
        if employee_form else [],
        "record": instance if hasattr(instance, "created_at") else None, "title": title,
        "return_url": return_url(instance) if callable(return_url) else return_url,
        "cancel_url": cancel_url,
        "employee_form": employee_form,
        "capture_picker": capture_picker, "can_capture": can_capture,
        "fingerprint_form_token": signing.dumps(
            (str(capture_id or uuid4()), str(request.user.pk), request.path), salt=CAPTURE_SALT,
        ) if can_capture else "",
        "fingerprint_selected": request.POST.get("fingerprint_device", ""),
        "has_verified_fingerprint": bool(employee_form and instance and
            request.user.has_perm("attendance.view_deviceenrollment") and
            FingerprintTemplate.objects.filter(enrollment__employee=instance, enrollment__active=True,
                                               valid=True, verified_at__isnull=False).exists()),
        "organization_fields": [form["department"], form["branch"]] if isinstance(form, EmployeeForm) else None,
        "collapse_details": collapse_details,
        "department_path": department_path(form.department_context, picker_id(form["branch"].value())) if isinstance(form, EmployeeForm)
        and form.department_context is not None else None,
    })


@management_access("view_branch")
@require_http_methods(["GET"])
def branches(request):
    return render(request, "management/branches.html", {"branches": Branch.objects.all()})


@management_access("view_branch", "add_branch")
@require_http_methods(["GET", "POST"])
def add_branch(request):
    return edit_record(request, BranchForm, "Add branch", reverse("branches"))


@management_access("view_branch", "change_branch")
@require_http_methods(["GET", "POST"])
def edit_branch(request, pk):
    return edit_record(request, BranchForm, "Edit branch", reverse("branches"),
                       instance=get_object_or_404(Branch, pk=pk))


def department_tree(departments, selected, members):
    children = defaultdict(list)
    by_id = {item.pk: item for item in departments}
    for item in departments:
        children[item.parent_department_id if item.parent_department_id in by_id else None].append(item)
    remaining = dict(by_id)
    expanded = set()
    current = selected
    while current is not None and current.pk in by_id and current.pk not in expanded:
        expanded.add(current.pk)
        current = by_id.get(current.parent_department_id)
    nodes = []
    # Display imported cycles once, starting with the first reachable node.
    for root in children[None] + departments:
        stack = [(root, nodes, ())]
        while stack:
            item, siblings, ancestors = stack.pop()
            if remaining.pop(item.pk, None) is None:
                continue
            node = {"department": item, "children": [], "open": item.pk in expanded,
                    "employees": members.get(item.pk, [])}
            if item == selected:
                for ancestor in ancestors:
                    ancestor["open"] = True
            siblings.append(node)
            stack.extend((child, node["children"], (*ancestors, node)) for child in reversed(children[item.pk]))
    return nodes


def department_path(department, branch_id=None):
    path = []
    seen = set()
    current = department
    while current is not None and current.pk not in seen:
        seen.add(current.pk)
        if branch_id and current.branch_id not in (None, branch_id):
            break
        path.append(current.department_name)
        current = Department.objects.filter(pk=current.parent_department_id).first() if current.parent_department_id is not None else None
    return " / ".join(reversed(path))


def tree_url(department):
    url = reverse("departments")
    return f"{url}?department={department.pk}" if department else url


def branch_tree_url(branch_id):
    url = reverse("departments")
    return f"{url}?branch={branch_id}" if branch_id else url


@management_access("view_department")
@require_http_methods(["GET"])
def departments(request):
    grouped = defaultdict(list)
    items = list(Department.objects.all())
    branch_list = list(Branch.objects.all())
    branch_ids = {branch.pk for branch in branch_list}
    for item in items:
        grouped[item.branch_id if item.branch_id in branch_ids else None].append(item)
    selected = next((item for item in items if str(item.pk) == request.GET.get("department")), None)
    selected_branch = next((branch for branch in branch_list if str(branch.pk) == request.GET.get("branch")), None)
    if selected and selected.branch_id is not None:
        selected_branch = next((branch for branch in branch_list if branch.pk == selected.branch_id), None)
    members = defaultdict(lambda: defaultdict(list))
    if request.user.has_perm("attendance.view_employee"):
        employees = Employee.objects.only("first_name", "last_name", "branch", "department")
        for employee in scoped_employees(request.user, employees).order_by("first_name", "last_name", "pk"):
            home = employee.branch_id if employee.branch_id in branch_ids else None
            members[home][employee.department_id].append(employee)
    groups = department_groups(branch_list, grouped, members, selected, selected_branch)
    return render(request, "management/departments.html", {
        "groups": groups, "selected": selected, "selected_branch": selected_branch,
        "selected_path": department_path(selected, selected_branch.pk if selected_branch else None),
    })


def department_groups(branch_list, grouped, members, selected, selected_branch, *, picker=False):
    groups = []
    shared = [item for item in grouped[None] if item.branch_id is None]
    for branch in [*branch_list, None]:
        key = branch.pk if branch else None
        if not branch and (picker or not (grouped[None] or members[None])):
            continue
        units = grouped[key] + shared if branch else grouped[None]
        visible = {item.pk for item in units}
        other = [person for dept, people in members[key].items() if dept not in visible for person in people]
        active = branch == selected_branch and (branch is not None or selected is not None)
        groups.append({"branch": branch, "open": active, "other": other,
                       "nodes": department_tree(units, selected if active else None, members[key])})
    return groups


def shared_branch(request, department):
    if department and department.branch_id is None and "branch" in request.GET:
        return get_object_or_404(Branch, pk=picker_id(request.GET["branch"]))
    return None


@management_access("view_department", "add_department")
@require_http_methods(["GET", "POST"])
def add_department(request, parent_pk=None, branch_pk=None):
    parent = get_object_or_404(Department, pk=parent_pk) if parent_pk is not None else None
    branch = get_object_or_404(Branch, pk=branch_pk) if branch_pk is not None else shared_branch(request, parent)
    location = tree_url(parent)
    if parent and branch:
        location += f"&branch={branch.pk}"
    return edit_record(request, DepartmentForm, "Add Subdepartment" if parent else "Add Department",
                       location if parent else tree_url, collapse_details=True,
                       cancel_url=location if parent else branch_tree_url(branch_pk),
                       scoped=parent is not None or branch is not None,
                       fixed_parent=parent_pk, fixed_branch=branch.pk if branch else (parent.branch_id if parent else None),
                       can_view_employees=request.user.has_perm("attendance.view_employee"))


@management_access("view_department", "change_department")
@require_http_methods(["GET", "POST"])
def edit_department(request, pk):
    return edit_record(request, DepartmentForm, "Edit department", tree_url, collapse_details=True,
                       instance=get_object_or_404(Department, pk=pk),
                       can_view_employees=request.user.has_perm("attendance.view_employee"))


@management_access("view_employee")
@require_http_methods(["GET"])
def employees(request):
    results = scoped_employees(request.user, Employee.objects.select_related("branch", "department"))
    can_view_assignments = request.user.has_perm("attendance.view_deviceenrollment")
    devices = Device.objects.select_related("branch").order_by("name", "pk") if can_view_assignments else None
    branches = Branch.objects.all()
    departments = Department.objects.all()
    assignments = DeviceEnrollment.objects.select_related("device__branch")
    local = BranchAssignment.objects.filter(active=True).select_related("device__branch")
    if hasattr(request, "terminal_unit"):
        unit = request.terminal_unit
        branches = branches.filter(pk=unit.branch_id)
        departments = departments.filter(pk=unit.department_id)
        assignments = assignments.filter(device__branch_id=unit.branch_id)
        local = local.filter(device__branch_id=unit.branch_id)
        if can_view_assignments:
            devices = devices.filter(branch_id=unit.branch_id)
    query = request.GET.get("q", "").strip()
    filters = {
        name: value for name in ("branch", "department", "device")
        if (value := request.GET.get(name, "")) and value.isascii() and value.isdecimal()
        and len(value) <= 19 and int(value) <= 2 ** 63 - 1
    }
    for term in query.split():
        matches = Q(first_name__icontains=term) | Q(last_name__icontains=term) | Q(position__icontains=term)
        if can_view_assignments:
            matches |= Q(Exists(assignments.filter(employee_id=OuterRef("pk"), user_id=term, verified_pin=term)))
        results = results.filter(matches)
    results = results.filter(**{f"{name}_id": value for name, value in filters.items() if name != "device"})
    if can_view_assignments:
        results = results.select_related("terminal_profile__provisioning").defer(
            "terminal_profile__provisioning__sealed")
        if "device" in filters:
            pair = {"employee_id": OuterRef("pk"), "device_id": filters["device"]}
            results = results.filter(Exists(assignments.filter(**pair)) | Exists(local.filter(**pair)))
        results = results.prefetch_related(Prefetch(
            "enrollments", queryset=assignments.select_related("archive").defer("archive__sealed").prefetch_related(
                Prefetch("fingerprints", queryset=FingerprintTemplate.objects.defer("ciphertext"))
            ).order_by("device__name", "device_id"), to_attr="assigned_enrollments",
        ), Prefetch("branch_assignments", queryset=local.order_by("device__name", "device_id"), to_attr="local_devices"))
    parameters = request.GET.copy()
    parameters.pop("page", None)
    page = Paginator(results, 25).get_page(request.GET.get("page"))
    if can_view_assignments:
        for employee in page:
            links = [link for link in employee.assigned_enrollments
                     if "device" not in filters or str(link.device_id) == filters["device"]]
            summary, _ = authentication_summary.comparison(links, getattr(employee, "terminal_profile", None),
                                                           include_local="device" not in filters)
            employee.authentication_icons = authentication_summary.icons(summary)
            employee.authentication_pending = summary.get("pending_device", False)
    return render(request, "management/employees.html", {
        "page": page,
        "branches": branches, "departments": departments,
        "devices": devices, "can_view_assignments": can_view_assignments,
        "filters": filters, "q": query, "query_string": parameters.urlencode(),
    })


def employee_url(record):
    return reverse("employee_details", args=[record.pk]) if record else reverse("employees")


def employee_list_url(request):
    url = reverse("employees")
    candidate = request.GET.get("return_to", "")
    if (candidate.startswith(url) and url_has_allowed_host_and_scheme(candidate, allowed_hosts=set())
            and urlsplit(candidate).path == url):
        return candidate
    return url


def employee_details_url(request, record):
    target = employee_url(record)
    origin = employee_list_url(request)
    return f"{target}?{urlencode({'return_to': origin})}" if origin != reverse("employees") else target


@management_access("view_employee", "add_employee")
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("password")
def add_employee(request, department_pk=None):
    department = None
    if department_pk is not None:
        if not request.user.has_perm("attendance.view_department"):
            raise PermissionDenied
        department = get_object_or_404(Department.objects.select_related("branch"), pk=department_pk)
    context = shared_branch(request, department)
    location = tree_url(department) + (f"&branch={context.pk}" if context else "")
    return edit_record(request, EmployeeForm, "Add employee",
                       (lambda record: location) if department is not None else employee_url, branch_context=context,
                       sections=EMPLOYEE_SECTIONS, user=request.user, department_context=department)


@management_access("view_employee", "change_employee")
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("password")
def edit_employee(request, pk):
    return edit_record(request, EmployeeForm, "Edit employee", lambda record: employee_details_url(request, record),
                       sections=EMPLOYEE_SECTIONS,
                       instance=get_object_or_404(Employee, pk=pk), user=request.user)


@management_access("view_employee")
@require_http_methods(["GET"])
def employee_details(request, pk):
    employee = get_object_or_404(Employee.objects.select_related("branch", "department", "manager",
        "terminal_profile__provisioning").defer("terminal_profile__provisioning__sealed"), pk=pk)
    sections = {}
    for label, names in EMPLOYEE_SECTIONS.items():
        sections[label] = [
            (Employee._meta.get_field(name).verbose_name,
             getattr(employee, f"get_{name}_display", lambda: getattr(employee, name))())
            for name in names
        ]
    can_view_enrollment = request.user.has_perm("attendance.view_deviceenrollment")
    role = roles.role_for(employee)
    assignments = employee.enrollments.select_related("device__branch")
    local = employee.branch_assignments.filter(active=True).select_related("device__branch")
    if hasattr(request, "terminal_unit"):
        assignments = assignments.filter(device__branch_id=request.terminal_unit.branch_id)
        local = local.filter(device__branch_id=request.terminal_unit.branch_id)
    enrollments = assignments.select_related("archive").defer("archive__sealed").prefetch_related("role_events", Prefetch(
        "fingerprints", queryset=FingerprintTemplate.objects.defer("ciphertext").order_by("slot"),
    )) if can_view_enrollment else []
    config = RoleSyncSettings.current() if can_view_enrollment else None
    for row in enrollments:
        row.employee = employee
        roles.describe_assignment(row, role)
        if synchronizing(row.device_id):
            row.sync_status = "Synchronizing"
        row.can_sync = bool((row.uid or (row.role_event and row.role_event.queued))
                            and row.user_id and can_write(request.user, row, role)
                            and role != roles.Role.INVALID)
        row.can_enroll = bool(row.user_id and request.user.has_perm("attendance.enroll_fingerprint")
                              and role != roles.Role.INVALID and (role != roles.Role.SUPERVISOR
                                                                 or roles.can_sync(request.user, row.device, role)))
        row.can_import = row.can_sync and config.inbound and can_import(request.user, row)
        row.can_export = row.can_sync and config.outbound and (
            row.actual_privilege != 14 or request.user.has_perm("attendance.assign_supervisor")
        )
        row.can_resolve = row.role_status == "Conflict" and (row.can_import or row.can_export)
        row.can_propagate = row.can_import and config.outbound and any(
            peer.device_id != row.device_id and peer.uid and peer.user_id
            and can_write(request.user, peer, roles.Role.SUPERVISOR) for peer in enrollments
        )
    revision = max((row.role_event.pk for row in enrollments if row.role_event), default=0)
    if any(row.sync_status == "Synchronizing" for row in enrollments):
        revision = f"{revision}-busy"
    if request.GET.get("role_revision"):
        return JsonResponse({"revision": revision})
    events = ()
    if can_view_enrollment and request.user.has_perm("attendance.view_terminalroleevent"):
        history = roles.TerminalRoleEvent.objects.filter(employee_id=employee.pk)
        if hasattr(request, "terminal_unit"):
            history = history.filter(enrollment__in=assignments)
        events = history.select_related("operator", "approved_by")[:50]
    from . import fingerprint_evidence as evidence
    finger_records = defaultdict(list)
    verified = False
    visible_local = list(local.order_by("device__name", "device_id")) if can_view_enrollment else []
    devices = {row.device_id: row.device for row in [*enrollments, *visible_local]}
    global_mapping = global_slot_mapping() if enrollments else None
    for row in enrollments:
        row.finger_stats = evidence.counts(row.fingerprints.all())
        verified |= bool(row.finger_stats[evidence.VERIFIED])
        mapping = (global_mapping if row.device.use_global_finger_slots
                   else validate_slots(row.device.finger_slot_map, "Custom"))
        for fp in row.fingerprints.all():
            fp.transfer_status = evidence.status(fp)
            if fp.finger not in FINGERS:
                continue
            state = {evidence.INVALID: "invalid", evidence.PENDING: "pending"}.get(fp.transfer_status, "verified")
            transfer = evidence.status(fp, mapping)
            if transfer == evidence.READY and mapping.slots.get(fp.finger) != fp.slot:
                transfer = "Review slot mapping"
            finger_records[fp.finger].append({
                "deviceId": row.device_id, "device": row.device.name, "slot": fp.slot,
                "state": state, "verified": timezone.localtime(fp.verified_at).strftime("%Y-%m-%d %H:%M %Z")
                if fp.verified_at else None, "transfer": transfer,
            })
    hands = [(side, [(key, label) for key, label in FINGERS.items() if key.startswith(side + "_")])
             for side in ("left", "right")]
    authentication, authentication_devices = authentication_summary.comparison(
        enrollments, getattr(employee, "terminal_profile", None) if can_view_enrollment else None)
    return render(request, "management/employee_details.html", {
        "hands": hands, "finger_records": dict(finger_records),
        "finger_count": sum(any(record["state"] != "invalid" for record in records)
                            for records in finger_records.values()),
        "authentication": authentication, "authentication_devices": authentication_devices,
        "finger_devices": sorted(devices.values(), key=lambda device: (device.name.casefold(), device.pk)),
        "role_label": roles.Role(role).label, "role_description": roles.DESCRIPTIONS[role],
        "role_revision": revision,
        "role_history": events, "can_sync": any(row.can_sync for row in enrollments),
        "employee": employee, "sections": sections, "enrollments": enrollments,
        "local_devices": visible_local,
        "profile": getattr(employee, "terminal_profile", None),
        "has_verified_fingerprint": verified,
        "pending_captures": FingerprintCapture.objects.filter(
            enrollment__employee=employee, enrollment__active=True, operator=request.user,
        ).exclude(state__in=(FingerprintCapture.State.SAVED, FingerprintCapture.State.CANCELLED))
        .select_related("enrollment__device").order_by("-created_at")
        if can_view_enrollment and request.user.has_perm("attendance.enroll_fingerprint") else (),
        "department_path": department_path(employee.department) if employee.department_id is not None else None,
        "employee_list_url": employee_list_url(request),
    })


@management_access("view_employee", "view_deviceenrollment", "sync_terminal_roles")
@require_http_methods(["POST"])
def sync_employee_role(request, pk):
    employee = get_object_or_404(Employee, pk=pk)
    role = roles.role_for(employee)
    if request.POST.get("role") != role:
        messages.error(request, "The role changed. Check the employee and try again.")
        return redirect("employee_details", pk=pk)
    selected = {picker_id(value) for value in request.POST.getlist("enrollments")}
    action = request.POST.get("decision", "")
    assignments = employee.enrollments.select_related("employee__terminal_profile", "device")
    config = RoleSyncSettings.current()
    if not selected and not action:
        grouped = defaultdict(list)
        for row in assignments.prefetch_related("role_events"):
            roles.describe_assignment(row, role)
            if ((row.uid or (row.role_event and row.role_event.queued)) and row.user_id
                    and role != roles.Role.INVALID and can_write(request.user, row, role)):
                grouped[row.device_id].append(row)
        if not grouped:
            raise PermissionDenied
        events = []
        for rows in grouped.values():
            events.extend(reconcile(rows[0].device, rows, config=config))
        verified = sum(event.result in ("Synchronized", "Local Only") for event in events)
        notify = messages.success if verified == len(events) else messages.warning
        notify(request, f"Verified {verified} of {len(events)} assignments. See Assigned devices for details.")
        return redirect("employee_details", pk=pk)
    rows = list(assignments.filter(pk__in=selected))
    event_id = picker_id(request.POST.get("event"))
    if (not selected or len(rows) != len(selected) or action not in ("", "django", "device", "trust", "revoke")
            or (action and (len(rows) != 1 or not event_id))
            or any(not row.uid or not can_write(request.user, row, role) for row in rows)):
        raise PermissionDenied
    if action in ("trust", "revoke"):
        set_import_policy(request.user, rows[0], action == "trust", event_id)
        messages.success(request, "Device import policy updated.")
        return redirect("employee_details", pk=pk)
    if action == "device" and (not config.inbound or not can_import(request.user, rows[0])):
        raise PermissionDenied
    if action == "django" and not config.outbound:
        raise PermissionDenied
    for row in rows:
        event = sync_role(request.user, row, decision=action, event_id=event_id)
        if action == "device" and config.outbound and request.POST.get("propagate") == "yes":
            propagate(request.user, row, event)
        notify = messages.success if event.result == "Synchronized" else messages.warning
        notify(request, f"{row.device.name}: {event.result}. {event.message}")
    return redirect("employee_details", pk=pk)


@management_access("view_employee", "view_deviceenrollment", "add_deviceenrollment")
@require_http_methods(["GET", "POST"])
def add_enrollment(request, pk):
    employee = get_object_or_404(Employee.objects.select_related("branch"), pk=pk)
    if roles.role_for(employee) == roles.Role.SUPERVISOR and not request.user.has_perm("attendance.assign_supervisor"):
        raise PermissionDenied
    return edit_record(request, DeviceEnrollmentForm, f"Link terminal for {employee}", employee_details_url(request, employee),
                       instance=DeviceEnrollment(employee=employee), user=request.user,
                       template_name="management/link_terminal.html")


@management_access("view_employee", "view_deviceenrollment", "change_deviceenrollment")
@require_http_methods(["GET", "POST"])
def edit_enrollment(request, pk, enrollment_pk):
    assignment = get_object_or_404(DeviceEnrollment.objects.select_related("employee"),
                                   pk=enrollment_pk, employee_id=pk)
    if roles.role_for(assignment.employee) == roles.Role.SUPERVISOR and not request.user.has_perm("attendance.assign_supervisor"):
        raise PermissionDenied
    return edit_record(request, DeviceEnrollmentForm, f"Edit terminal PIN for {assignment.employee}",
                       employee_details_url(request, assignment.employee), instance=assignment, user=request.user)


def deletion_dependencies(record):
    if isinstance(record, Branch):
        checks = ((Department.objects.filter(branch=record), "Departments use this branch."),
                  (Employee.objects.filter(branch=record), "Employees use this branch."),
                  (Device.objects.filter(branch=record), "Devices use this branch."))
    elif isinstance(record, Department):
        checks = ((record.children.all(), "This department has subdepartments."),
                  (Employee.objects.filter(department=record), "Employees belong to this department."))
    elif isinstance(record, Employee):
        checks = ((record.reports.all(), "This employee manages other employees."),
                  (record.headed_departments.all(), "This employee is a department head."),
                  (record.alternate_headed_departments.all(), "This employee is an alternate department head."),
                  (record.enrollments.all(), "This employee has device assignments. Review them first."))
    elif isinstance(record, Device):
        checks = ((DeviceEnrollment.all_objects.filter(device=record), "Employees are assigned to this device or it has enrollment history."),
                  (record.outgoing_transfers.filter(started__isnull=False), "This device has outgoing employee transfers."),
                  (record.incoming_transfers.filter(started__isnull=False), "This device has incoming employee transfers."),
                  (record.auto_fetch_logs.all(), "This device has attendance fetch history."),
                  (Device.objects.filter(pk=record.pk, auto_fetch_status__isnull=False), "This device has a saved fetch status."))
    else:
        checks = ((record.fingerprints.all(), "This assignment has saved fingerprints."),
                  (record.captures.all(), "This assignment has fingerprint capture history."))
    return [reason for related, reason in checks if related.exists()]


@never_cache
@login_required(login_url="/admin/login/")
@require_http_methods(["GET", "POST"])
def delete_record(request, pk, model, enrollment_pk=None):
    name = model._meta.model_name
    permissions = (f"attendance.view_{name}", f"attendance.delete_{name}")
    if model is DeviceEnrollment:
        permissions += ("attendance.view_employee",)
    if not request.user.has_perms(permissions) or (model is Device and not request.user.is_staff):
        raise PermissionDenied
    records = model.objects.all()
    if model is DeviceEnrollment:
        record = get_object_or_404(records.select_related("device", "employee"), pk=enrollment_pk, employee_id=pk)
        label = f"{record.employee} · {record.device}"
        cancel_url = success_url = employee_details_url(request, record.employee)
        action = "Remove device assignment"
        consequence = "This removes the local link and its terminal PIN. The employee and device records stay available."
    else:
        record = get_object_or_404(records, pk=pk)
        label = str(record)
        action = f"Delete {name}"
        consequence = f"This permanently deletes the local {name} record."
        if model is Employee:
            consequence += " Any local terminal profile for this employee is also removed."
            cancel_url, success_url = employee_details_url(request, record), employee_list_url(request)
        elif model is Department:
            cancel_url = tree_url(record)
            success_url = tree_url(record.parent_department) if record.parent_department_id else branch_tree_url(record.branch_id)
        else:
            cancel_url = success_url = reverse("branches") if model is Branch else "/"

    employee = record.employee if model is DeviceEnrollment else record if model is Employee else None
    if employee and roles.role_for(employee) == roles.Role.SUPERVISOR and not request.user.has_perm("attendance.assign_supervisor"):
        raise PermissionDenied
    blocked = deletion_dependencies(record)
    if request.method == "POST":
        try:
            with transaction.atomic():
                blocked = deletion_dependencies(record)
                if not blocked:
                    if model is DeviceEnrollment:
                        exclude_pair(record.employee_id, record.device_id)
                    record.delete()
        except DatabaseError:
            blocked = ["The record or its dependencies changed. Review the record and try again."]
        if not blocked:
            messages.success(request, f"{label} was removed from the local database.")
            return redirect(success_url)
    return render(request, "management/confirm_delete.html", {
        "label": label, "action": action, "consequence": consequence, "blocked": blocked, "cancel_url": cancel_url,
    }, status=409 if blocked and request.method == "POST" else 200)


@management_access("view_device", "view_employee", "view_deviceenrollment")
@require_http_methods(["GET"])
def device_employees(request, pk):
    device = get_object_or_404(Device.objects.select_related("branch"), pk=pk)
    registrations = device.enrollments.all()
    local = device.branch_assignments.filter(active=True)
    assigned = scoped_employees(request.user, Employee.objects.filter(
        Q(pk__in=registrations.values("employee_id")) | Q(pk__in=local.values("employee_id"))
    )).select_related("branch", "department").prefetch_related(
        Prefetch("enrollments", queryset=registrations, to_attr="registrations")
    )
    return render(request, "management/device_employees.html", {"device": device, "employees": assigned})


IMPORT_SIGNING_SALT = "attendance.cms-import"


@management_access("import_cms")
@require_http_methods(["GET", "POST"])
def cms_import(request, table=None):
    if table is not None and table not in TABLES:
        raise Http404("Unknown CSV import table.")
    is_post = request.method == "POST"
    form = CMSImportForm(request.POST if is_post else None, request.FILES if is_post else None,
                         table=table)
    plan = None
    token = ""
    if is_post and form.is_valid():
        try:
            if request.POST.get("action") == "apply":
                try:
                    preview = signing.loads(form.cleaned_data["preview_token"],
                                            salt=IMPORT_SIGNING_SALT, max_age=3600)
                    signature = (
                        preview["signature"]
                        if preview["user"] == str(request.user.pk) and preview.get("table") == table
                        else ""
                    )
                except signing.BadSignature:
                    signature = ""
                plan = apply_import(form.cleaned_data, signature, table=table)
            else:
                plan = preview_import(form.cleaned_data, table=table)
                if not plan.issues:
                    token = signing.dumps(
                        {"user": str(request.user.pk), "table": table, "signature": plan.signature},
                        salt=IMPORT_SIGNING_SALT,
                    )
        except DatabaseError:
            plan = ImportPlan(issues=[Issue("", None, "", "The database could not complete the import. "
                                           "No changes were applied. Preview again before retrying.")])
    context = {
        "form": form, "plan": plan, "preview_token": token, "null_marker": NULL_MARKER,
        "title": f"Import {table.title()}" if table else "Import from CMS",
        "table_label": table.title() if table else "",
        "form_action": reverse("table_csv_import", args=[table]) if table else reverse("cms_import"),
        "return_url": reverse(table) if table else "",
    }
    template = "management/import_report.html" if request.headers.get("X-CMS-Preview") == "1" else (
        "management/cms_import.html"
    )
    return render(request, template, context)
