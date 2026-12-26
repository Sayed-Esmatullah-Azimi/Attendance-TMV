"""Commit the selected identities before any optional biometric I/O."""
from django.db import transaction

from .branch_assignments import reconcile
from .exchange_archive import Directory, destination, identity_stamp
from .models import Device, DeviceEnrollment, Employee, ExchangeEntry
from .registration_sync import rebind_verified
from .transfer_devices import Conflict


def reload_assignments(terminal):
    terminal.assignments = list(DeviceEnrollment.objects.filter(device=terminal.device)
                                .select_related("employee__terminal_profile"))


@transaction.atomic
def commit_batch(job, terminal, directory, entries):
    branch, department = destination(job.options)
    if job.options.get("reassign") and not job.operator.has_perm("attendance.change_employee"):
        raise Conflict("Permission to change the employee department is required.")
    if not Device.objects.filter(pk=terminal.device.pk, ip=terminal.device.ip).exists():
        raise Conflict("Source address changed.")
    directory.current()
    people, new_people, changed_people, rebindings = [], [], [], []
    renamed = []
    for entry in entries:
        user = terminal.by_uid.get(entry.key)
        if not user:
            raise Conflict("Registration disappeared from this device.")
        person, link = directory.match(user)
        if identity_stamp(terminal, user, person, link) != entry.stamp:
            raise Conflict("Employee identity or assignment changed. Browse users again.")
        created = person is None
        modified = False
        if created:
            person = Employee(first_name=user.name, last_name="", branch=branch, department=department)
            new_people.append(person)
        else:
            if link and link.employee_id != person.pk:
                rebindings.append((link, person))
                modified = True
            if not job.options.get("exact_hierarchy") and not str(person).strip():
                person.first_name = user.name
                renamed.append(person)
                modified = True
            home = (person.branch_id, person.department_id)
            if not job.options.get("exact_hierarchy"):
                if job.options.get("reassign"):
                    person.branch_id, person.department_id = branch.pk, department.pk
                else:
                    if not person.department_id and person.branch_id in (None, branch.pk):
                        person.department_id = department.pk
                    if not person.branch_id and person.department_id == department.pk:
                        person.branch_id = branch.pk
            if home != (person.branch_id, person.department_id):
                changed_people.append(person)
                modified = True
        people.append((entry, user, person, link, created, modified))

    rebind_ids = {link.pk for link, _ in rebindings}
    old_owners = rebind_verified(terminal, rebindings) if rebindings else set()

    Employee.objects.bulk_create(new_people)
    Employee.objects.bulk_update(renamed, ["first_name"])
    Employee.objects.bulk_update(changed_people, ["branch", "department"])
    new_links, changed_links, links = [], [], []
    for entry, user, person, link, created, modified in people:
        if not link:
            link = DeviceEnrollment(device=terminal.device, employee=person)
            new_links.append(link)
        if (link.uid, link.user_id, link.verified_uid, link.verified_pin, link.verified_name) != (
                user.uid, user.user_id, user.uid, user.user_id, user.name):
            link.uid = link.verified_uid = user.uid
            link.user_id = link.verified_pin = user.user_id
            link.verified_name = user.name
            if link.pk:
                changed_links.append(link)
            modified = True
        elif link.pk in rebind_ids:
            changed_links.append(link)
        links.append(link)
        entry.employee_id = person.pk
        entry.detail.update(created=created, modified=modified, saved=True,
                            branch=person.branch_id, department=person.department_id,
                            kept_assignment=(person.branch_id, person.department_id) != (branch.pk, department.pk))
        if not job.options.get("include_fingers", True):
            entry.status = "Downloaded" if created else "Updated" if modified else "Already Saved"

    DeviceEnrollment.objects.bulk_create(new_links)
    DeviceEnrollment.objects.bulk_update(changed_links, ["employee", "uid","user_id","verified_uid","verified_pin","verified_name"])
    # Bulk writes bypass post_save. Apply the same local membership rules once.
    changed = ({p.pk for p in new_people + changed_people} |
               {link.employee_id for link in new_links + changed_links} | old_owners)
    if changed:
        reconcile(employee_ids=changed)
    persisted = DeviceEnrollment.objects.select_related("employee").in_bulk([link.pk for link in links])
    for (entry, user, person, _, _, _), link in zip(people, links):
        saved = persisted.get(link.pk)
        if (not saved or saved.device_id != terminal.device.pk or saved.employee_id != person.pk
                or saved.registration_status != "Verified" or saved.user_id != user.user_id
                or str(saved.employee) != str(person)
                or saved.uid != user.uid or saved.verified_name != user.name
                or (saved.employee.branch_id, saved.employee.department_id) != (person.branch_id, person.department_id)):
            raise Conflict("Employee registration did not pass database verification.")
        if job.options.get("reassign") and (saved.employee.branch_id, saved.employee.department_id) != (
                branch.pk, department.pk):
            raise Conflict("Selected department was not saved. No change committed.")
        entry.stamp = identity_stamp(terminal, user, saved.employee, saved)
    ExchangeEntry.objects.bulk_update(entries, ["employee_id", "detail", "status", "stamp"])


def commit_people(job, terminal, entries, guard, problem):
    scope = job.options.get("department") if job.options.get("exact_hierarchy") else None
    directory = Directory(terminal, scope)
    for start in range(0, len(entries), 64):
        if not guard(job):
            return
        chunk = entries[start:start + 64]
        try:
            commit_batch(job, terminal, directory, chunk)
        except Exception:
            # Retry isolated rows after the failed transaction, using fresh
            # instances so no rolled-back primary keys can be reused.
            for entry in chunk:
                if not guard(job):
                    return
                entry.refresh_from_db()
                reload_assignments(terminal)
                directory = Directory(terminal, scope)
                try:
                    commit_batch(job, terminal, directory, [entry])
                except Exception as error:
                    entry.refresh_from_db()
                    entry.status, entry.message = problem(error)
                    entry.save(update_fields=["status", "message"])
    reload_assignments(terminal)
