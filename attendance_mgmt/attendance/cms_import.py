import csv
import hashlib
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from .models import Branch, CMSImportBaseline, Department, DeviceEnrollment, Employee


TABLES = {"branches": Branch, "departments": Department, "employees": Employee}
UNIQUE_COLUMNS = {"branches": "code", "employees": "email"}
NULL_MARKER = "__CMS_SQL_NULL__"
MAX_FILE_BYTES = 16 * 1024 * 1024
SQLITE_MAX_ID = 2 ** 63 - 1
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class Issue:
    table: str
    row: int | None
    column: str
    message: str


@dataclass
class Record:
    line: int
    values: dict
    incoming: dict = field(default_factory=dict)
    previous: dict | None = None
    action: str = "new"
    changes: dict = field(default_factory=dict)


@dataclass
class ImportPlan:
    rows: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)
    assignment_warnings: list = field(default_factory=list)
    signature: str = ""
    applied: bool = False

    @property
    def summary(self):
        return {table: Counter(row.action for row in rows.values())
                for table, rows in self.rows.items()}


def digest(value):
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode("utf-8")).hexdigest()


def clean_cell(column, raw):
    if raw == NULL_MARKER:
        if column.null:
            return None
        raise ValidationError("This column does not allow SQL NULL.")
    converter = column.target_field if column.is_relation else column
    if column.is_relation or column.primary_key:
        value = int(raw)
        if not 0 <= value <= SQLITE_MAX_ID:
            raise ValidationError("Expected a non-negative ID within SQLite's integer range.")
    else:
        value = converter.to_python(raw)
    if converter.choices and value not in dict(converter.flatchoices):
        raise ValidationError("Value is outside the CMS choices.")
    converter.run_validators(value)
    if isinstance(converter, models.TextField) and len(value.encode("utf-8")) > 65535:
        raise ValidationError("Value is larger than the CMS text column permits.")
    if isinstance(converter, models.DateTimeField):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, timezone.get_default_timezone())
        value = value.astimezone(UTC)
    return value


def read_table(plan, table, model, upload):
    records = plan.rows[table] = {}
    if upload is None:
        plan.issues.append(Issue(table, None, "", "Select this CSV file."))
        return None
    source = upload.read(MAX_FILE_BYTES + 1)
    if len(source) > MAX_FILE_BYTES:
        plan.issues.append(Issue(table, None, "", "CSV exceeds the 16 MiB file limit."))
        return None
    try:
        content = source.decode("utf-8-sig")
    except UnicodeDecodeError:
        plan.issues.append(Issue(table, None, "", "Save the CSV as UTF-8."))
        return None
    reader = csv.reader(io.StringIO(content, newline=""), strict=True)
    columns = {f.column: f for f in model._meta.concrete_fields}
    line = 1
    seen_ids = set()
    try:
        headers = next(reader, [])
        counts = Counter(headers)
        if counts.keys() != columns.keys():
            for other_table, other_model in TABLES.items():
                if other_table != table and counts.keys() == {
                    column.column for column in other_model._meta.concrete_fields
                }:
                    plan.issues.append(Issue(
                        table, 1, "", f"This is a {other_table} CSV. Select a {table} CSV.",
                    ))
                    return None
        for name in columns:
            if counts[name] == 0:
                plan.issues.append(Issue(table, 1, name, "Missing header."))
            elif counts[name] > 1:
                plan.issues.append(Issue(table, 1, name, "Duplicate header."))
        for index, header in enumerate(headers, start=1):
            if header not in columns:
                message = "Unexpected and duplicate header." if counts[header] > 1 else "Unexpected header."
                plan.issues.append(Issue(table, 1, f"#{index}", message))
        if any(issue.table == table for issue in plan.issues):
            return None

        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            if not cells:
                continue
            if len(cells) != len(headers):
                plan.issues.append(Issue(table, line, "", "Row length does not match the header."))
                continue
            values = {}
            for name, raw in zip(headers, cells):
                column = columns[name]
                try:
                    values[column.attname] = clean_cell(column, raw)
                except (ValidationError, ValueError, OverflowError):
                    plan.issues.append(Issue(table, line, name, "Invalid value for this CMS column."))
            pk = model._meta.pk
            record_id = values.get(pk.attname)
            if record_id is not None:
                if record_id in seen_ids:
                    plan.issues.append(Issue(table, line, pk.column, "Duplicate primary key in the file."))
                    continue
                seen_ids.add(record_id)
            if len(values) == len(columns):
                records[record_id] = Record(line, values)
    except csv.Error:
        plan.issues.append(Issue(table, line, "", "Malformed CSV or field exceeds the CSV parser limit."))
    return hashlib.sha256(source).hexdigest()


def compare_rows(plan, table, model):
    records = plan.rows[table]
    existing = model.objects.in_bulk(records)
    baseline = {
        row.record_id: row.field_digests
        for row in CMSImportBaseline.objects.filter(table=table).iterator()
        if row.record_id in records
    }
    columns = {column.attname: column.column for column in model._meta.concrete_fields}
    current_digests = {}
    for record_id, row in records.items():
        row.incoming = {name: digest(value) for name, value in row.values.items()}
        obj = existing.get(record_id)
        row.previous = baseline.get(record_id)
        if obj is None:
            continue
        current = {name: digest(getattr(obj, name)) for name in row.values}
        current_digests[record_id] = current
        if row.previous is None:
            row.action = "conflicting"
            plan.issues.append(Issue(table, row.line, model._meta.pk.column,
                                     "CMS ID is already used by a locally created record."))
            continue
        for name, incoming in row.incoming.items():
            if incoming == current[name] or incoming == row.previous.get(name):
                continue
            if current[name] == row.previous.get(name):
                row.changes[name] = row.values[name]
            else:
                row.action = "conflicting"
                plan.issues.append(Issue(table, row.line, columns[name],
                                         "This field was changed in both Django and the CMS."))
        if row.action != "conflicting":
            row.action = "updated" if row.changes else "unchanged"
    return current_digests, baseline


def check_references(plan, table, model):
    records = plan.rows[table]
    for column in model._meta.concrete_fields:
        if not column.is_relation:
            continue
        target = column.related_model
        incoming_ids = plan.rows.get(target._meta.db_table, {})
        pending = {row.values[column.attname] for row in records.values()}
        pending.difference_update(incoming_ids)
        pending.discard(None)
        missing = pending.difference(target.objects.only(target._meta.pk.name).in_bulk(pending))
        for row in records.values():
            reference_id = row.values[column.attname]
            if reference_id in missing:
                plan.issues.append(Issue(table, row.line, column.column,
                                         f"Referenced {target._meta.verbose_name} ID {reference_id} "
                                         "is missing. Import that record first."))


def check_unique_values(plan, table, attribute, empty_allowed=False):
    model = TABLES[table]
    records = plan.rows[table]
    current = dict(model.objects.values_list("pk", attribute))
    owners = {}
    for record_id in current.keys() | records.keys():
        row = records.get(record_id)
        value = current.get(record_id)
        if row and row.action == "new":
            value = row.values[attribute]
        elif row and row.action == "updated":
            value = row.changes.get(attribute, value)
        if value is not None and (value or not empty_allowed):
            owners.setdefault(value.translate(ASCII_LOWER), []).append(record_id)
    for ids in owners.values():
        if len(ids) > 1:
            for record_id in ids:
                row = records.get(record_id)
                if row and row.action != "conflicting":
                    row.action = "conflicting"
                    plan.issues.append(Issue(table, row.line, attribute,
                                             "Value must be unique in this table."))


def check_assignment_branches(plan):
    changed = {
        employee_id: row for employee_id, row in plan.rows.get("employees", {}).items()
        if row.action == "updated" and "branch_id" in row.changes
    }
    mismatches = set()
    employee_ids = list(changed)
    for offset in range(0, len(employee_ids), 500):
        assignments = DeviceEnrollment.objects.filter(
            employee_id__in=employee_ids[offset:offset + 500],
        ).values_list("employee_id", "device__branch_id")
        for employee_id, device_branch_id in assignments:
            if changed[employee_id].changes["branch_id"] != device_branch_id:
                mismatches.add(employee_id)
    plan.assignment_warnings = [
        Issue("employees", row.line, "branch_id", f"Employee ID {employee_id} has a device assignment "
              "outside the imported branch. Review the assignment on the employee page.")
        for employee_id, row in changed.items() if employee_id in mismatches
    ]


def preview_import(uploads, *, table=None):
    plan = ImportPlan()
    targets = TABLES if table is None else {table: TABLES[table]}
    file_digests = {name: read_table(plan, name, model, uploads.get(name))
                    for name, model in targets.items()}
    database_digests = {}
    for name, model in targets.items():
        database_digests[name] = compare_rows(plan, name, model)
        check_references(plan, name, model)
        if name in UNIQUE_COLUMNS:
            check_unique_values(plan, name, UNIQUE_COLUMNS[name], empty_allowed=name == "employees")
    check_assignment_branches(plan)
    plan.signature = digest([file_digests, database_digests])
    return plan


@transaction.atomic
def apply_import(uploads, preview_signature, *, table=None):
    plan = preview_import(uploads, table=table)
    if plan.issues:
        return plan
    if plan.signature != preview_signature:
        plan.issues.append(Issue("", None, "", "Files or records changed. Preview the import again."))
        return plan

    for table, records in plan.rows.items():
        model = TABLES[table]
        # Release old unique values before writing replacements, including swaps.
        unique_column = UNIQUE_COLUMNS.get(table)
        if unique_column:
            ids = [record_id for record_id, row in records.items() if unique_column in row.changes]
            for offset in range(0, len(ids), 500):
                model.objects.filter(pk__in=ids[offset:offset + 500]).update(**{unique_column: None})

        model.objects.bulk_create([model(**row.values) for row in records.values() if row.action == "new"])
        updates = {}
        for record_id, row in records.items():
            if row.changes:
                changes = tuple(row.changes)
                updates.setdefault(changes, []).append(model(pk=record_id, **row.changes))
        for columns, objects in updates.items():
            model.objects.bulk_update(objects, columns)
        CMSImportBaseline.objects.bulk_create(
            [CMSImportBaseline(table=table, record_id=record_id, field_digests=row.incoming)
             for record_id, row in records.items() if row.incoming != row.previous],
            update_conflicts=True, update_fields=["field_digests"], unique_fields=["table", "record_id"],
        )
    # Bulk CMS writes bypass model signals. Reconcile once, within this transaction.
    from .branch_assignments import reconcile
    reconcile()
    plan.applied = True
    return plan
