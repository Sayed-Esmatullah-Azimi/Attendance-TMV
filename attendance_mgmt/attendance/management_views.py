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
from django.http import Http404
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
from .fingerprint_targets import eligible_devices, picker_id, picker_options
from .forms import (
    EMPLOYEE_MAIN, EMPLOYEE_SECTIONS, BranchForm, CMSImportForm, DepartmentForm,
    DeviceEnrollmentForm, EmployeeForm,
)
from .models import Branch, Department, Device, DeviceEnrollment, Employee, FingerprintCapture, FingerprintTemplate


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
    attempts = FingerprintCapture.objects.filter(enrollment=link, pin=pin).exclude(
        state__in=(FingerprintCapture.State.SAVED, FingerprintCapture.State.CANCELLED),
    )
    # Resume the terminal holder first, even when an older UI created another draft.
    if not request.user.has_perm("attendance.change_device"):
        attempts = attempts.filter(operator=request.user)
    existing = (attempts.filter(state__in=ACTIVE_STATES).order_by("created_at", "pk").first()
                or attempts.order_by("-verified", "-created_at", "pk").first())
    return existing or FingerprintCapture.objects.create(pk=capture_id, operator=request.user, enrollment=link, pin=pin)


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
                    return redirect(return_url(record) if callable(return_url) else return_url)
        except ValidationError as exc:
            form.add_error(None, exc)
        except DatabaseError:
            form.add_error(None, "The record could not be saved. Reload and check for a conflicting edit.")

    if isinstance(form, EmployeeForm):
        main = [form[name] if name != "fingerprint" else None for name in EMPLOYEE_MAIN]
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
            FingerprintTemplate.objects.filter(enrollment__employee=instance).exists()),
        "organization_fields": [form["branch"], form["department"]] if isinstance(form, EmployeeForm) else None,
        "collapse_details": collapse_details,
        "department_path": department_path(form.department_context) if isinstance(form, EmployeeForm)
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


def department_tree(departments, selected):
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
            node = {"department": item, "children": [], "open": item.pk in expanded}
            if item == selected:
                for ancestor in ancestors:
                    ancestor["open"] = True
            siblings.append(node)
            stack.extend((child, node["children"], (*ancestors, node)) for child in reversed(children[item.pk]))
    return nodes


def department_path(department):
    path = []
    seen = set()
    current = department
    while current is not None and current.pk not in seen:
        seen.add(current.pk)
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
    if selected:
        selected_branch = next((branch for branch in branch_list if branch.pk == selected.branch_id), None)
    groups = [
        {"branch": branch, "nodes": department_tree(grouped[branch.pk], selected),
         "open": branch == selected_branch or (selected is not None and selected.branch_id == branch.pk)}
        for branch in branch_list
    ]
    if grouped[None]:
        groups.append({"nodes": department_tree(grouped[None], selected),
                       "open": selected is not None and selected.branch_id not in branch_ids})
    return render(request, "management/departments.html", {
        "groups": groups, "selected": selected, "selected_branch": selected_branch,
        "selected_path": department_path(selected),
    })


@management_access("view_department", "add_department")
@require_http_methods(["GET", "POST"])
def add_department(request, parent_pk=None, branch_pk=None):
    parent = get_object_or_404(Department, pk=parent_pk) if parent_pk is not None else None
    branch = get_object_or_404(Branch, pk=branch_pk) if branch_pk is not None else None
    return edit_record(request, DepartmentForm, "Add Subdepartment" if parent else "Add Department",
                       tree_url(parent) if parent else tree_url, collapse_details=True,
                       cancel_url=tree_url(parent) if parent else branch_tree_url(branch_pk),
                       scoped=parent is not None or branch is not None,
                       fixed_parent=parent_pk, fixed_branch=parent.branch_id if parent else branch_pk,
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
    results = Employee.objects.select_related("branch", "department")
    can_view_assignments = request.user.has_perm("attendance.view_deviceenrollment")
    devices = Device.objects.select_related("branch").order_by("name", "pk") if can_view_assignments else None
    query = request.GET.get("q", "").strip()
    filters = {
        name: value for name in ("branch", "department", "device")
        if (value := request.GET.get(name, "")) and value.isascii() and value.isdecimal()
        and len(value) <= 19 and int(value) <= 2 ** 63 - 1
    }
    for term in query.split():
        results = results.filter(Q(first_name__icontains=term) | Q(last_name__icontains=term) |
                                 Q(position__icontains=term))
    results = results.filter(**{f"{name}_id": value for name, value in filters.items() if name != "device"})
    if can_view_assignments:
        if "device" in filters:
            results = results.filter(Exists(DeviceEnrollment.objects.filter(
                employee_id=OuterRef("pk"), device_id=filters["device"],
            )))
        results = results.prefetch_related(Prefetch(
            "enrollments", queryset=DeviceEnrollment.objects.select_related("device__branch")
            .order_by("device__name", "device_id"), to_attr="assigned_enrollments",
        ))
    parameters = request.GET.copy()
    parameters.pop("page", None)
    return render(request, "management/employees.html", {
        "page": Paginator(results, 25).get_page(request.GET.get("page")),
        "branches": Branch.objects.all(), "departments": Department.objects.all(),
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
    return edit_record(request, EmployeeForm, "Add employee",
                       (lambda record: tree_url(department)) if department is not None else employee_url,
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
                                                               "terminal_profile"), pk=pk)
    sections = {}
    for label, names in EMPLOYEE_SECTIONS.items():
        sections[label] = [
            (Employee._meta.get_field(name).verbose_name,
             getattr(employee, f"get_{name}_display", lambda: getattr(employee, name))())
            for name in names
        ]
    can_view_enrollment = request.user.has_perm("attendance.view_deviceenrollment")
    enrollments = employee.enrollments.select_related("device__branch").prefetch_related(Prefetch(
        "fingerprints", queryset=FingerprintTemplate.objects.defer("ciphertext").order_by("slot"),
    )) if can_view_enrollment else None
    return render(request, "management/employee_details.html", {
        "employee": employee, "sections": sections, "enrollments": enrollments,
        "profile": getattr(employee, "terminal_profile", None),
        "has_verified_fingerprint": can_view_enrollment and FingerprintTemplate.objects.filter(
            enrollment__employee=employee,
        ).exists(),
        "pending_captures": FingerprintCapture.objects.filter(
            enrollment__employee=employee, enrollment__active=True, operator=request.user,
        ).exclude(state__in=(FingerprintCapture.State.SAVED, FingerprintCapture.State.CANCELLED))
        .select_related("enrollment__device").order_by("-created_at")
        if can_view_enrollment and request.user.has_perm("attendance.enroll_fingerprint") else (),
        "department_path": department_path(employee.department) if employee.department_id is not None else None,
        "employee_list_url": employee_list_url(request),
    })


@management_access("view_employee", "view_deviceenrollment", "add_deviceenrollment")
@require_http_methods(["GET", "POST"])
def add_enrollment(request, pk):
    employee = get_object_or_404(Employee.objects.select_related("branch"), pk=pk)
    return edit_record(request, DeviceEnrollmentForm, f"Link terminal for {employee}", employee_details_url(request, employee),
                       instance=DeviceEnrollment(employee=employee), user=request.user,
                       template_name="management/link_terminal.html")


@management_access("view_employee", "view_deviceenrollment", "change_deviceenrollment")
@require_http_methods(["GET", "POST"])
def edit_enrollment(request, pk, enrollment_pk):
    assignment = get_object_or_404(DeviceEnrollment.objects.select_related("employee"),
                                   pk=enrollment_pk, employee_id=pk)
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

    blocked = deletion_dependencies(record)
    if request.method == "POST":
        try:
            with transaction.atomic():
                blocked = deletion_dependencies(record)
                if not blocked:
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
    assigned = Employee.objects.filter(enrollments__device=device, enrollments__active=True).select_related(
        "branch", "department",
    ).distinct()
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
