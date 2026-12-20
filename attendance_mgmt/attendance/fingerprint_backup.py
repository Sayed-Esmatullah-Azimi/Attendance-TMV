"""The scheduled backup remains fingerprint-only and separate from employee download approval."""
from datetime import timedelta
from collections import defaultdict

from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .exchange_archive import Directory, algorithm, collect, decrypt, identity_stamp, save_sample
from .exchange_service import allowed, check_device, entry_for, problem
from .fingerprint_device import DeviceBusy, exclusive_device
from .fingerprint_service import template_key
from .models import DeviceEnrollment, FingerprintSync, FingerprintTemplate
from .transfer_devices import Conflict, connected, digest, locked, terminal_identity


def binding(device, serial):
    return digest(device.pk, device.ip, digest(serial.strip().upper()))


@sensitive_variables()
def inventory(t, serial):
    directory = Directory(t)
    report = dict(users=len(t.users), total=None, matched=0, missing=0, changed=0, saved=0, unmatched=0,
                  conflicts=0, unsupported=0, issues=[], pending=[], absent=0, excluded=0)
    owners = {}
    for user in t.users:
        entry = entry_for(None, t, directory, user)
        if entry.employee_id:
            owners[user.uid] = entry
        else:
            code = "unsupported" if entry.status == "Unsupported" else "conflicts" if entry.message else "unmatched"
            report[code] += 1
            report["issues"].append(dict(uid=user.uid,reason=entry.message or "No verified PIN relationship"))
    if len({entry.employee_id for entry in owners.values()}) != len(owners):
        raise Conflict("Multiple registrations for the same employee.")
    report["matched"] = len(owners)
    report["selective"] = len(owners) != len(t.users)
    version = algorithm(t)
    raw = collect(t, owners)
    report["total"] = getattr(t.connection, "fingers", None)
    names = {v:k for k,v in t.mapping.slots.items()}
    local = {}
    by_employee = defaultdict(set)
    for fp in FingerprintTemplate.objects.filter(enrollment__device=t.device, enrollment__active=True
                                                  ).select_related("enrollment"):
        local[fp.enrollment.employee_id, fp.slot] = fp
        by_employee[fp.enrollment.employee_id].add(fp.slot)
    report["local"] = len(local)
    cipher = template_key()[0]
    samples = {}
    report["pending_verification"] = 0
    report["recheck"] = 0
    attested = set()
    for uid, group in raw.items():
        employee = owners[uid].employee_id
        if group.problem and not group.problem.startswith("Selective read."):
            report["unsupported"] += 1
            report["issues"].append(dict(uid=uid,employee=employee,reason=group.problem))
        for slot, data in group.slots.items():
            if slot in group.attested:
                attested.add((uid, slot))
            else:
                report["pending_verification"] += 1
            saved = local.get((employee,slot))
            if saved:
                if saved.finger != names[slot]:
                    raise Conflict("Local finger mapping changed.")
                if decrypt(saved,cipher) == data:
                    report["saved"] += 1
                    if saved.valid is not True and slot in group.attested:
                        report["recheck"] += 1
                else:
                    report["changed"] += 1
                    if slot not in group.attested or not version:
                        report["conflicts"] += 1
                        report["issues"].append(dict(uid=uid,employee=employee,slot=slot,
                            reason="Changed template requires verified device validity."))
                        continue
            else:
                report["missing"] += 1
                report["pending"].append(dict(employee=employee,slot=slot,finger=names[slot]))
            samples[uid,slot] = data
        report["absent"] += len(by_employee[employee] - group.slots.keys())
    if terminal_identity(t.connection) != t.identity:
        raise Conflict("Serial changed during inventory.")
    stamp = digest(t.identity,t.mapping.slots,version,report,sorted((uid,r.stamp) for uid,r in owners.items()),
                   sorted(samples.items()),sorted(attested),sorted((k,digest(v.ciphertext)) for k,v in local.items()))
    return stamp,report,owners,samples,version,attested


@transaction.atomic
@sensitive_variables()
def persist(state,t,serial,result):
    state.refresh_from_db()
    if not state.enabled or not state.backup or not allowed(state.administrator) or (
            state.approved_identity != binding(state.device,serial) or state.device.ip != t.device.ip):
        raise Conflict("Device approval changed.")
    stamp,report,owners,samples,version,attested = result
    if state.request == "import" and state.preview != stamp:
        raise Conflict("Inventory changed. Preview again.")
    t.assignments = list(DeviceEnrollment.objects.filter(device=t.device).select_related("employee__terminal_profile"))
    directory = Directory(t)
    links = {}
    stored = defaultdict(dict)
    for fp in FingerprintTemplate.objects.filter(enrollment__device=t.device, enrollment__active=True
                                                  ).select_related("enrollment"):
        stored[fp.enrollment_id][fp.slot] = fp
    cipher = template_key()[0]
    names = {v:k for k,v in t.mapping.slots.items()}
    for (uid,slot), data in samples.items():
        if uid not in links:
            user = t.by_uid[uid]
            person,link = directory.match(user)
            if not person or identity_stamp(t,user,person,link) != owners[uid].stamp:
                raise Conflict("Employee identity changed.")
            if not link:
                link = DeviceEnrollment(device=t.device,employee=person)
            if link.registration_status != "Verified":
                link.user_id = link.verified_pin = user.user_id
                link.uid = link.verified_uid = uid
                link.verified_name = user.name
                link.save()
            links[uid] = link
        attestation = (uid,slot) in attested
        save_sample(links[uid],slot,names[slot],data,cipher,attestation,serial,version,attestation,
                    stored=stored[links[uid].pk])
    report.update(saved=len(samples),missing=0,pending=[],local=report["local"]+report["missing"])
    state.status = ("Conflict" if report["conflicts"] or report["absent"] else
                    "Unsupported" if report["unsupported"] else "Pending" if report["pending_verification"]
                    else "Synchronized" if samples else "Pending")
    if state.status == "Synchronized":
        state.last_success = timezone.now()
    state.request = state.preview = state.message = ""
    state.progress, state.report = 100, report
    state.next_run = timezone.now()+timedelta(seconds=state.interval)
    state.save()


@sensitive_variables()
def run(state):
    device = state.device
    query = FingerprintSync.objects.filter(pk=state.pk)
    query.update(status="Synchronizing",progress=0,last_attempt=timezone.now())
    try:
        if not allowed(state.administrator):
            raise Conflict("Administrator authorization revoked.")
        with exclusive_device(f"attendance-{device.pk}"),locked(device),connected(device,roster_only=True) as (t,):
            serial = check_device(t)
            if state.request != "preview" and (not state.enabled or not state.backup or
                    state.approved_identity != binding(device,serial)):
                raise Conflict("Device approval required.")
            query.update(progress=20)
            result = inventory(t,serial)
            stamp,report = result[:2]
            if state.request == "preview":
                query.update(report=report,serial=serial,preview=stamp,progress=100,status="Review",
                             request="",message="Review before import.",next_run=None)
                return
            query.update(progress=65)
            if report["missing"] or report["changed"] or report["recheck"]:
                t.refresh(roster_only=True)
                if inventory(t,serial)[0] != stamp:
                    raise Conflict("Inventory changed during read.")
            query.update(progress=90)
            persist(state,t,serial,result)
    except Exception as exc:
        status,message = problem(exc)
        fields = dict(status=status,message=message,progress=0,failures=state.failures+1,
                      next_run=timezone.now()+timedelta(seconds=min(300,state.interval)))
        if status in ("Conflict","Unsupported"):
            fields.update(enabled=False,approved_identity="",request="",preview="")
        query.update(**fields)


def sweep():
    with exclusive_device("fingerprint-worker"):
        due = FingerprintSync.objects.filter(Q(enabled=True)|~Q(request=""),
            Q(next_run=None)|Q(next_run__lte=timezone.now())).order_by("last_attempt","pk")
        for key in list(due.values_list("pk",flat=True)):
            state = due.filter(pk=key).first()
            if state:
                run(state)


def serve(stop):
    while not stop.wait(5):
        close_old_connections()
        try:
            sweep()
        except DeviceBusy:
            pass
        except Exception:
            close_old_connections()
