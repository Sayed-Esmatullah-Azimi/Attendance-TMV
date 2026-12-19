"""Local organizational changes only. No terminal I/O."""
import os
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unicodedata import normalize
from uuid import uuid4

from django.core import signing
from django.db import connection, transaction

from .models import Branch, Device, DeviceEnrollment


def name_key(name):
    return " ".join(normalize("NFC", name or "").casefold().split())


@dataclass
class Match:
    device: Device
    branch: Branch | None
    warning: str

    def identity(self):
        return [self.device.pk, self.device.name, self.device.ip, self.branch.pk if self.branch else None, self.warning]


def device_matches(branches):
    names = defaultdict(dict)
    for branch in branches:
        for label in (branch.branch_name, branch.branch_name_dr, branch.branch_name_ps, branch.branch_name_tr):
            if key := name_key(label):
                names[key][branch.pk] = branch

    homes = defaultdict(set)
    links = DeviceEnrollment.objects.filter(device__branch=None, active=True, employee__branch__isnull=False)
    for device_id, branch_id in links.values_list("device_id", "employee__branch_id"):
        homes[device_id].add(branch_id)

    devices = list(Device.objects.only("name", "ip", "branch").order_by("name", "pk"))
    addresses = Counter(device.ip for device in devices)
    rows = []
    for device in devices:
        if device.branch_id is not None:
            continue
        candidates = names[name_key(device.name)]
        branch = next(iter(candidates.values())) if len(candidates) == 1 else None
        warning = ""
        if not candidates:
            warning = "No exact name match"
        elif not branch:
            warning = "Multiple branches match"
        elif branch.status != "Active":
            warning = "Branch is not active"
        elif addresses[device.ip] > 1:
            warning = "Duplicate device address"
        elif homes[device.pk] - {branch.pk}:
            warning = "Employee branch differs"
        rows.append(Match(device, branch, warning))
    return rows


def review():
    branches = list(Branch.objects.all())
    rows = device_matches(branches)
    options = [branch for branch in branches if branch.status == "Active"]
    snapshot = [[row.identity() for row in rows], [[b.pk, str(b)] for b in options]]
    return rows, options, snapshot


def preview_token(snapshot, user_id):
    return signing.dumps([user_id, snapshot], salt="device-branches", compress=True)


def backup_database(prefix="before-branch-assignment"):
    # Keep a private SQLite snapshot outside static files and the project tree.
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AttendFlow" / "Backups"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / f"{prefix}-{uuid4().hex}.sqlite3"
    source = Path(connection.settings_dict["NAME"]).resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(path)) as backup:
            db.backup(backup)
            if backup.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise OSError("Invalid database backup")
    return path.name


@transaction.atomic
def apply_preview(data, user_id):
    reviewed = signing.loads(data.get("preview", ""), salt="device-branches", max_age=1800)
    rows, options, snapshot = review()
    if reviewed != [user_id, snapshot]:
        raise signing.BadSignature("Preview changed")
    choices = {str(branch.pk): branch for branch in options}
    changes = []
    for row in rows:
        key = f"branch_{row.device.pk}"
        if key not in data or (data[key] and data[key] not in choices):
            raise signing.BadSignature("Invalid selection")
        if data[key]:
            changes.append((row.device, choices[data[key]]))
    if not changes:
        return [], None

    filename = backup_database()
    for device, branch in changes:
        if not Device.objects.filter(pk=device.pk, branch=None).update(branch=branch):
            raise signing.BadSignature("Device already assigned")
        device.branch = branch
    from .branch_assignments import reconcile
    reconcile()
    return [device for device, _ in changes], filename
