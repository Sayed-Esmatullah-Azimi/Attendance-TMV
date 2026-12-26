"""Operator-facing download outcomes, including jobs saved before the status split."""
from collections import Counter

from django.db.models import Count, Sum
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone

from .exchange_archive import SELECTIVE
from .exchange_service import BUSY
from .models import Branch, Department

SAVED = {"Downloaded", "Updated", "Partial"}
FAILED = {"Failed", "Offline", "Busy"}


def limited(entry):
    return entry.status in SAVED and entry.message == SELECTIVE and not entry.missing


def retryable(entry):
    return entry.status in FAILED or (entry.status == "Partial" and not limited(entry))


def identity_reason(entry):
    candidates = list(entry.detail.get("candidates", {}).values())
    if len(candidates) > 1:
        return "Multiple local candidates. PIN and name do not identify one employee."
    if candidates:
        evidence = candidates[0]
        if "CMS ID equals PIN" in evidence and "Name matches" not in evidence:
            return "PIN matches a CMS ID but the name does not match."
        if evidence == ["Similar employee ID"]:
            return "Similar local ID only. No verified PIN match."
        if evidence == ["Name matches"]:
            return "Name alone cannot verify identity."
    return entry.message or "Identity requires review."


def credential_state(entry, key):
    if key == "password" and entry.detail.get("password_reset"):
        return "masked by device"
    if entry.detail.get(key + "_saved"):
        return "saved"
    if entry.detail.get(key):
        return "reported but not saved"
    return "not reported by device" if key in entry.detail else "unknown"


def reasons_for(entry):
    if entry.status == "Needs Review":
        return [identity_reason(entry)]
    if entry.status not in SAVED:
        return [entry.message or entry.status]
    notes = []
    if limited(entry):
        notes.append("Selective read. Full fingerprint coverage and device validity are unverified.")
        if not entry.fingerprints:
            notes.append("No readable fingerprints. Registration is unknown.")
    elif entry.status == "Partial":
        notes.append(entry.message or "Incomplete credential read.")
        note = entry.detail.get("finger_note")
        if note and note != SELECTIVE and note not in notes:
            notes.append(note)
    if entry.detail.get("kept_assignment"):
        notes.append("Existing department or branch retained.")
    if entry.detail.get("privilege") not in (None, 0, 14):
        notes.append("Role saved. Writing this role is unsupported.")
    return notes


def selection_summary(job, review):
    busy = job.state in BUSY
    changed = job.options.get("changed", [])
    excluded = job.options.get("excluded", [])
    excluded_outside = sum(row["reason"].startswith("Employee ID exists outside") for row in excluded)
    total = len(job.options.get("selected", ())) or job.entries.count()
    counts, details = Counter(), []
    if busy:
        for row in job.entries.order_by().values("status").annotate(n=Count("pk"), saved=Sum("fingerprints")):
            counts[row["status"]] = row["n"]
            counts["fingers"] += row["saved"]
    else:
        for entry in job.entries.all():
            saved = entry.detail.get("saved", entry.status in (*SAVED, "Already Saved"))
            if not saved and (entry.status in FAILED or entry.status == "Needs Review" or
                              (job.options.get("exact_hierarchy") and entry.status in (
                                  "Conflict", "Genuine Conflict", "Unsupported"))):
                counts["failed"] += 1
            if entry.status == "Outside Hierarchy":
                counts["outside"] += 1
            if saved:
                counts["fingers"] += entry.fingerprints
                counts["pending_slots"] += entry.detail.get("pending_slots", 0)
                counts["verified_slots"] += entry.detail.get("verified_slots", 0)
                for key in ("cards_saved", "password_backups", "credentials_unavailable"):
                    counts[key] += entry.detail.get(key, 0)
                if entry.detail.get("created", entry.status == "Downloaded"):
                    counts["new"] += 1
                elif entry.detail.get("modified") or entry.fingerprints or entry.status == "Updated":
                    counts["updated"] += 1
                else:
                    counts["unchanged"] += 1
            notes = []
            if entry.detail.get("credentials_unavailable"):
                notes.append("Some credentials could not be verified or backed up. Review Authentication Methods.")
            if saved and entry.detail.get("pending_slots"):
                notes.append("Stored fingerprints pending verification. The read did not establish device validity.")
            if entry.status not in ("Downloaded", "Updated", "Already Saved"):
                reason = identity_reason(entry) if entry.status == "Needs Review" else entry.message or entry.status
                if saved:
                    counts["warnings"] += 1
                    reason = "Employee saved. Fingerprints · " + reason
                notes.append(reason)
            if entry.detail.get("kept_assignment"):
                counts["kept"] += 1
                notes.append("Previous department or branch retained.")
            counts["retry"] += int(retryable(entry))
            if review and notes:
                details.append(dict(pin=entry.pin, name=entry.name, reason=" ".join(notes)))
        if review:
            details.extend(dict(pin=pin, name=name, reason=reason) for pin,name,reason in changed)
            details.extend(excluded)
            if job.message and not details:
                details.append(dict(pin="", name="", reason=job.message))
    committed = counts["new"] + counts["updated"] + counts["unchanged"]
    missing = max(0, total - committed) if not busy else 0
    failures = missing if job.state in FAILED else counts["failed"]
    # A retained home is a valid opt-out, never a placement in the requested department.
    placed = max(0, committed - counts["kept"])
    return JsonResponse(dict(job=job.pk, state=job.state, busy=busy, essential=True,
        stage=job.options.get("stage", "Starting"), stage_done=job.options.get("stage_done", 0),
        stage_total=job.options.get("stage_total", 0),
        stage_elapsed=max(0, int(timezone.now().timestamp() - job.options.get("stage_started", timezone.now().timestamp()))),
        timings_ms=job.options.get("timings_ms", {}),
        sdk_commands=job.options.get("sdk_commands"), db_queries=job.options.get("db_queries"),
        elapsed=int(((timezone.now() if busy else job.updated) - job.created).total_seconds()),
        total=total, processed=max(0, total-counts["Pending"]) if not busy or job.options.get("listed") else 0,
        created=counts["new"], updated=counts["updated"], unchanged=counts["unchanged"],
        outside=counts["outside"],
        excluded_outside=excluded_outside, unresolved=len(excluded) - excluded_outside,
        fingerprints=counts["fingers"], skipped=missing-failures, failed=failures, kept=counts["kept"],
        pending_slots=counts["pending_slots"], verified_slots=counts["verified_slots"],
        downloaded=placed, message=job.message if not busy else "",
        finger_errors=counts["warnings"], cards_saved=counts["cards_saved"],
        password_backups=counts["password_backups"], credentials_unavailable=counts["credentials_unavailable"],
        exceptions=details, retryable=counts["retry"]))


def download_summary(job, *, review=False):
    if job.options.get("essential"):
        return selection_summary(job, review)
    busy = job.state in BUSY
    counts, reasons = Counter(), Counter()
    exceptions = []
    fingers = created = existing = partial = restricted = kept = retries = 0
    pending_slots = verified_slots = 0
    if busy:
        for group in job.entries.order_by().values("status").annotate(n=Count("pk"), saved=Sum("fingerprints")):
            counts[group["status"]] = group["n"]
            fingers += group["saved"]
    else:
        for entry in job.entries.all():
            counts[entry.status] += 1
            if entry.status in SAVED:
                fingers += entry.fingerprints
                pending_slots += entry.detail.get("pending_slots", 0)
                verified_slots += entry.detail.get("verified_slots", 0)
                if entry.detail.get("created", entry.status == "Downloaded"):
                    created += 1
                else:
                    existing += 1
                restricted += int(limited(entry))
                partial += int(entry.status == "Partial" and not limited(entry))
                kept += int(bool(entry.detail.get("kept_assignment")))
            retries += int(retryable(entry))
            notes = reasons_for(entry)
            reasons.update(notes)
            if review and notes:
                edit = ""
                if entry.detail.get("kept_assignment") and entry.employee_id:
                    edit = reverse("edit_employee", args=[entry.employee_id])
                exceptions.append(dict(name=entry.name, pin=entry.pin, uid=entry.key,
                    employee=entry.employee_id, reason=" ".join(notes), edit=edit,
                    saved=entry.status in SAVED, fingers=entry.fingerprints,
                    card=credential_state(entry, "card"), password=credential_state(entry, "password"),
                    missing=entry.missing, retryable=retryable(entry)))
    total = sum(counts.values())
    failed = sum(counts[key] for key in FAILED)
    saved = sum(counts[key] for key in SAVED)
    skipped = total - saved - counts["Pending"]
    target = ""
    if not busy:
        branch = Branch.objects.filter(pk=job.options.get("branch")).first()
        dept = Department.objects.filter(pk=job.options.get("department")).first()
        target = " / ".join(str(item) for item in (branch, dept) if item)
    return JsonResponse(dict(stage=job.options.get("stage", "Starting") if busy else job.state,
        stage_done=job.options.get("stage_done", 0), stage_total=job.options.get("stage_total", 0),
        elapsed=int(((timezone.now() if busy else job.updated) - job.created).total_seconds()),
        job=job.pk, busy=busy, state=job.state, total=total, processed=total-counts["Pending"],
        downloaded=saved, updated=existing, created=created, existing=existing, target=target,
        fingerprints=fingers, partial=partial, limited=restricted, kept=kept, skipped=skipped,
        pending_slots=pending_slots, verified_slots=verified_slots,
        omitted=skipped-failed, failed=failed, exceptions=exceptions, reasons=reasons,
        retryable=retries, message=job.message))
