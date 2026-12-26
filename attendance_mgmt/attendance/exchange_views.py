import json
from collections import Counter, defaultdict
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from . import department_copy, download_picker, exchange_service as service
from .download_report import download_summary, retryable
from .exchange_archive import destination, selection_stamp
from .branch_assignments import INACTIVE
from .management_views import department_groups, department_tree, management_access
from .models import Branch, Department, Device, DeviceEnrollment, Employee, EmployeeExchange, ExchangeEntry
from .transfer_devices import Conflict, digest

access = management_access("view_employee", "view_device", "view_deviceenrollment", "view_employeetransfer")


def authorize(request):
    if not service.allowed(request.user):
        raise PermissionDenied


def local_rows():
    rows = []
    links = DeviceEnrollment.objects.select_related("employee__terminal_profile", "archive", "device").annotate(
        saved_count=Count("fingerprints")).defer("archive__sealed").order_by("employee_id", "-archive__downloaded")
    for link in links:
        archive = getattr(link, "archive", None)
        meta = archive.manifest if archive else {}
        issue = service.available(link)
        rows.append(dict(key=link.pk, name=str(link.employee), employee=link.employee_id, pin=link.user_id,
            uid=link.uid, source=link.device.name, branch=link.employee.branch_id, department=link.employee.department_id,
            privilege=meta.get("role"), card=meta.get("card"), password=meta.get("password"),
            count=link.saved_count, status="Unsupported" if issue else "Ready", message=issue,
            selectable=not issue))
    return rows


@access
@require_http_methods(["GET", "POST"])
def device_download(request, device_id):
    authorize(request)
    device = get_object_or_404(Device.objects.select_related("branch"), pk=device_id)
    if request.method == "GET":
        groups = picker_groups(device.branch)
        template = "management/download_dialog.html" if request.GET.get("picker") else "management/download.html"
        return render(request, template, {"device": device, "groups": groups, "picker": True,
            "panels": (("existing", "Users in Local Database"), ("new", "New Users"))})

    try:
        action = request.POST.get("action")
        if action == "release":
            ticket = download_picker.validate(request.POST.get("ticket", ""), request.user, device)
            download_picker.release(ticket["nonce"])
            return JsonResponse({"closed": True})
        if action in ("inspect", "employees"):
            try:
                if action == "employees" or request.POST.get("selection") == "all":
                    scoped = "department" in request.POST or "branch" in request.POST
                    branch, dept = destination(request.POST) if scoped else (None, None)
                    data = download_picker.open_roster(
                        request.user, device, service.check_device, service.roster,
                        department_id=dept.pk if dept else None, branch_id=branch.pk if branch else None,
                    )
                    if action == "employees":
                        return JsonResponse(data)
                    ticket = download_picker.validate(data["ticket"], request.user, device)
                    download_picker.release(ticket["nonce"])
                    return JsonResponse(dict(total=len(data["employees"]), identity=ticket["identity"], ticket=data["ticket"]))
                total, identity = service.inspect_source(device)
            except Exception as error:
                state, message = service.problem(error)
                return JsonResponse(dict(state=state, error=message), status=409)
            return JsonResponse(dict(total=total, identity=identity))
        if action in ("start", "selected"):
            branch, dept = destination(request.POST)
            options = {"branch": branch.pk, "department": dept.pk, "fill_missing": True}
            if action == "selected" or "ticket" in request.POST:
                ticket = download_picker.validate(request.POST.get("ticket", ""), request.user, device)
                if ticket.get("department") is not None and (ticket["department"] != dept.pk
                        or ticket.get("branch") != branch.pk):
                    raise Conflict("Destination changed. Browse employees for this department again.")
                scope = "all" if action == "start" else request.POST.get("scope", "selected")
                groups = ticket.get("groups", [])
                reasons = ticket.get("reasons", [])
                if (len(groups) != len(ticket["rows"]) or len(reasons) != len(groups)
                        or scope not in ("all", "new", "selected")):
                    raise Conflict("Employee list expired. Browse the device again.")
                if scope == "all":
                    indexes = [index for index, group in enumerate(groups) if group in ("existing", "new")]
                    options["excluded"] = [dict(pin=ticket["rows"][index][0], name=ticket["rows"][index][1],
                                                reason=reasons[index])
                                           for index, group in enumerate(groups) if group == "review"]
                elif scope == "new":
                    indexes = [index for index, group in enumerate(groups) if group == "new"]
                else:
                    indexes = json.loads(request.POST.get("selected", "[]"))
                if (not isinstance(indexes, list) or not indexes or
                        any(type(i) is not int or not 0 <= i < len(ticket["rows"]) for i in indexes)):
                    raise Conflict("Select employees from the current device list.")
                chosen = {ticket["hashes"][i]: ticket["rows"][i] for i in sorted(set(indexes))}
                reassign = request.POST.get("reassign") == "1"
                if reassign and ticket.get("department") is not None:
                    raise Conflict("Existing employees keep their original department.")
                if reassign and not request.user.has_perm("attendance.change_employee"):
                    raise PermissionDenied
                stamps = {ticket["hashes"][i]: ticket["stamps"][i] for i in indexes}
                options.update(essential=True, session=ticket["nonce"], selected=chosen, stamps=stamps,
                               scope=scope,
                               reassign=reassign, include_fingers=request.POST.get("include_fingers", "1") != "0",
                               expected_identity=ticket["identity"],
                               exact_hierarchy=ticket.get("department") is not None)
            elif "identity" in request.POST:
                options["expected_identity"] = request.POST["identity"]
            job = service.start_download(request.user, device, options)
            job.refresh_from_db()
        elif action in ("status", "cancel", "retry"):
            job = get_object_or_404(EmployeeExchange, pk=request.POST.get("job"), source=device,
                                    operator=request.user, options__fill_missing=True)
            if action == "retry":
                job = retry_download(job)
                job.refresh_from_db()
            if action == "cancel" and job.state in service.BUSY:
                job.cancelled = True
                job.save(update_fields=["cancelled"])
        else:
            raise Conflict("Invalid download request.")
        return download_summary(job, review=request.POST.get("review") == "1")
    except service.DeviceBusy:
        return JsonResponse({"error": "A download is already starting."}, status=409)
    except (ValueError, TypeError, OverflowError, ValidationError, Conflict) as exc:
        message = str(exc) if isinstance(exc, Conflict) else "Invalid device download."
        return JsonResponse({"error": message}, status=400)


def retry_download(job):
    if job.state in service.BUSY or not job.options.get("identity"):
        raise Conflict("Wait for the download to finish or start a new download.")
    branch, dept = destination(job.options)
    entries = [entry for entry in job.entries.all() if retryable(entry)]
    if not entries:
        raise Conflict("No failed or incomplete records to retry.")
    options = dict(branch=branch.pk, department=dept.pk, fill_missing=True,
                   retry_of=str(job.pk), expected_identity=job.options["identity"])
    if job.options.get("essential"):
        options.update(essential=True, include_fingers=job.options.get("include_fingers", True),
                       reassign=job.options.get("reassign", False),
                       exact_hierarchy=job.options.get("exact_hierarchy", False))
        if job.options.get("excluded"):
            options["excluded"] = job.options["excluded"]
    return service.start_download(job.operator, job.source, options, retry_entries=entries)


def picker_groups(selected=None):
    grouped = defaultdict(list)
    for department in Department.objects.all():
        grouped[department.branch_id].append(department)
    return department_groups(list(Branch.objects.exclude(status="Inactive")), grouped,
                             defaultdict(dict), None, selected, picker=True)


def department_workspace(request, outbound=False):
    authorize(request)
    devices = Device.objects.order_by("name")
    source = request.GET.get("source", "")
    employee = request.GET.get("employee", "")
    person = Employee.objects.filter(pk=int(employee)).first() if employee.isdecimal() and len(employee) <= 18 else None
    return render(request, "management/department_transfer.html", dict(
        operation="out" if outbound else "in", outbound=outbound, devices=devices,
        groups=picker_groups(person.branch if person else None), picker=True, source=source, person=person))


@access
@require_GET
def workspace(request):
    authorize(request)
    if "reports" not in request.GET:
        return department_workspace(request, outbound=True)
    departments = list(Department.objects.all())
    groups = []
    for branch in Branch.objects.all():
        units = [d for d in departments if d.branch_id in (None, branch.pk)]
        groups.append(dict(branch=branch, open=False,
                           nodes=department_tree(units, None, {})))
    history = EmployeeExchange.objects.filter(operator=request.user).order_by("-created")[:30]
    return render(request, "management/exchange.html", dict(groups=groups, history=history,
        devices=Device.objects.order_by("name"), local=local_rows()))


def snapshot(job):
    rows = []
    devices = dict(Device.objects.values_list("pk", "name"))
    counts = Counter()
    missing = saved = 0
    entries = list(job.entries.all())
    ids = {e.employee_id for e in entries if e.employee_id}
    ids.update(int(pk) for e in entries for pk in e.detail.get("candidates", {}))
    people = {p.pk: p for p in Employee.objects.filter(pk__in=ids).select_related("branch","department")}
    for e in entries:
        counts[e.status] += 1
        detail = {k: v for k, v in e.detail.items() if k in (
            "uid", "count", "privilege", "card", "password", "finger_state", "finger_note", "warning",
            "verified_slots", "pending_slots",
            "saved_count", "password_reset", "card_saved", "password_saved", "automatic", "assigned")}
        person = people.get(e.employee_id)
        if person:
            detail.update(branch_name=str(person.branch or "—"), department_name=str(person.department or "—"))
        if job.state == "Roster" and e.status == "Needs Review":
            detail["suggestions"] = [
                dict(id=pk, name=str(p), branch=str(p.branch or "—"), department=str(p.department or "—"),
                     evidence=e.detail["candidates"][str(pk)], inactive=p.employment_status in INACTIVE)
                for pk in map(int, e.detail["candidates"]) if (p := people.get(pk)) is not None]
        if e.status in ("Downloaded","Updated","Partial","Transferred") or (
                job.options.get("department_copy") and e.status == "Already Exists"):
            saved += e.fingerprints
        missing += e.missing
        rows.append(dict(key=e.key, pin=e.pin, employee=e.employee_id, name=e.name, device=devices.get(e.device_id),
            status=e.status, message=e.message, selectable=job.state=="Roster" and e.status not in service.BLOCKED,
            **detail))
    count_progress = 100 * job.options.get("checked", 0) // max(1, len(job.options.get("count_keys", [])))
    return dict(id=job.pk, count_progress=count_progress, state=job.state, message=job.message, rows=rows, counts=counts, backup=job.backup,
                pending=counts["Pending"], saved=saved, missing=missing, total=job.options.get("total"),
                revalidation=job.options.get("revalidation"),
                retry=any(counts[k] for k in service.RETRY), source=job.source_id)


def ids(data, name):
    values = data.get(name, [])
    if not isinstance(values, list) or not values or any(type(x) is not int or not 0 < x < 2**63 for x in values):
        raise Conflict("Select at least one eligible record.")
    return set(values)


def plan_copy(operator, data):
    keys = ids(data, "keys")
    devices = ids(data, "devices")
    if Device.objects.filter(pk__in=devices).count() != len(devices):
        raise Conflict("Unknown destination.")
    if "department" in data:
        return department_copy.plan(operator, data, keys, devices)
    links = list(DeviceEnrollment.objects.select_related("archive","employee__terminal_profile").filter(pk__in=keys))
    if len(links) != len(keys) or any(service.available(link) for link in links):
        raise Conflict("Refresh local records and select verified archives.")
    if len({link.employee_id for link in links}) != len(keys):
        raise Conflict("Select one source archive per employee.")
    options = {"devices": sorted(devices)}
    job = EmployeeExchange.objects.create(operator=operator, state="Checking", options=options)
    ExchangeEntry.objects.bulk_create([ExchangeEntry(job=job, key=link.pk, device_id=target, name=str(link.employee),
        pin=link.user_id, employee_id=link.employee_id, stamp=digest(link.archive.sealed, link.pk, link.employee_id),
        detail=dict(uid=link.uid, count=len(link.archive.manifest["slots"]), card=link.archive.manifest["card"],
                    password=link.archive.manifest["password"], privilege=link.archive.manifest["role"]))
        for link in links for target in devices])
    return job


def resolve(job, data):
    entry = job.entries.get(key=int(data["key"]), status="Needs Review")
    pk = int(data["employee"])
    if data.get("confirmed") is not True or str(pk) not in entry.detail.get("candidates", {}):
        raise Conflict("Select and verify a suggested identity.")
    person = Employee.objects.exclude(employment_status__in=INACTIVE).filter(pk=pk).first()
    if not person or job.entries.filter(employee_id=pk).exists():
        raise Conflict("Inactive or already selected employee.")
    link = DeviceEnrollment.objects.filter(device=job.source, employee=person).first()
    if link and (link.uid not in (None, entry.key) or link.user_id not in (None, "", entry.pin)):
        raise Conflict("A different registration already belongs to this employee.")
    entry.detail.update(choice=pk, verified_by=job.operator_id, verified_at=timezone.now().isoformat(),
                        finger_state="Not yet checked")
    entry.stamp = selection_stamp(entry.detail["source_stamp"], person, link)
    entry.employee_id, entry.status, entry.message = pk, "Ready to Download", "Identity confirmed by operator."
    entry.save()


@transaction.atomic
def change(request, data):
    action = data["action"]
    if action == "scan":
        device = get_object_or_404(Device, pk=int(data["source"]))
        job = EmployeeExchange.objects.create(operator=request.user, source=device)
    elif action == "check":
        job = plan_copy(request.user, data)
    else:
        job = get_object_or_404(EmployeeExchange, operator=request.user, pk=data["job"])
        if action == "status":
            return job
        if action == "retry" and job.options.get("fill_missing"):
            return retry_download(job)
        if action in ("resolve", "counts") and job.source_id and job.state == "Roster":
            if timezone.now() - job.created > timedelta(minutes=30):
                raise Conflict("Refresh the roster before verifying identities.")
            if action == "resolve":
                resolve(job, data)
            else:
                keys = ids(data, "keys")
                if job.entries.filter(key__in=keys, employee_id__isnull=False).exclude(
                        status__in=service.BLOCKED).count() != len(keys):
                    raise Conflict("Verify the selected identities first.")
                job.options.update(count_keys=sorted(keys), checked=0)
                job.state, job.message = "Counting", ""
                job.save()
                service.launch(job)
            return job
        if action == "cancel" and job.state in service.BUSY:
            job.cancelled = True
            job.save(update_fields=["cancelled"])
            return job
        if action == "resume" and job.state in service.BUSY:
            service.launch(job)
            return job
        if action == "download" and job.state == "Roster" and job.source_id:
            if data.get("confirmed") is not True or timezone.now() - job.created > timedelta(minutes=30):
                raise Conflict("Confirm the roster and employee identities within 30 minutes.")
            branch, dept = destination(data)
            job.options.update(branch=branch.pk, department=dept.pk, reassign=data.get("reassign") is True)
            eligible = job.entries.exclude(status__in=service.BLOCKED)
            if data.get("all") is not True:
                keys = ids(data, "keys")
                eligible = eligible.filter(key__in=keys)
                if eligible.count() != len(keys):
                    raise Conflict("Selection contains unavailable registrations.")
            if not eligible.update(status="Pending", message=""):
                raise Conflict("No eligible users.")
            job.entries.exclude(status="Pending").exclude(status__in=service.BLOCKED).update(status="Skipped")
        elif action == "confirm" and job.state == "Review" and not job.source_id:
            if data.get("confirmed") is not True or timezone.now() - job.updated > timedelta(minutes=30):
                raise Conflict("Preview compatibility again.")
            ready = list(job.entries.filter(status="Ready"))
            if not ready:
                raise Conflict("No compatible destinations.")
            for entry in ready:
                entry.detail["reviewed"] = True
                entry.status, entry.message = "Pending", ""
            ExchangeEntry.objects.bulk_update(ready, ["status","message","detail"])
        elif action == "retry" and job.state in ("Finished","Failed","Cancelled","Review"):
            failed = job.entries.filter(status__in=(*service.RETRY, "Cancelled"))
            if not job.source_id:
                if job.state == "Review" or any(not entry.detail.get("reviewed") for entry in failed):
                    if not failed.update(status="Pending", message=""):
                        raise Conflict("No failed records to retry.")
                    job.state = "Checking"
                    job.cancelled = False
                    job.message = ""
                    job.save()
                    service.launch(job)
                    return job
                failed = failed.filter(detail__reviewed=True)
            if not failed.update(status="Pending", message=""):
                raise Conflict("Run a new preview for unreviewed records.")
        else:
            raise Conflict("Operation changed. Refresh the report.")
        job.state, job.message, job.cancelled = "Running", "", False
        job.save()
    service.launch(job)
    return job


@access
@require_POST
def api(request):
    authorize(request)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise Conflict("Invalid operation.")
        if data.get("action") == "members":
            branch, dept = destination(data)
            return JsonResponse({"rows": list(department_copy.members(branch, dept))})
        job = change(request, data)
        job.refresh_from_db()
        return JsonResponse(snapshot(job))
    except service.DeviceBusy:
        return JsonResponse({"error": "A download is already starting."}, status=409)
    except (ValueError, TypeError, KeyError, OverflowError, ValidationError, ExchangeEntry.DoesNotExist, Conflict) as error:
        return JsonResponse({"error": str(error) if isinstance(error, Conflict) else "Invalid selection."}, status=400)
