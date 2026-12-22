"""Store selected terminal credentials without exposing raw values in exchange metadata."""
import json
import hmac
import os
from collections import Counter
from types import SimpleNamespace

from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .exchange_archive import context, unpack
from .fingerprint_service import EnrollmentProblem, template_key
from .models import DeviceEnrollment, ExchangeEntry, TerminalArchive, TerminalProfile, TerminalProvisioning
from .transfer_devices import digest

VERSION = 1


def card_identifier(key, card):
    return hmac.digest(key, b"AttendFlow card lookup v1:" + str(card).encode("ascii"), "sha256").hex()


def observation(archive, method):
    if archive.manifest.get("credential_version") == VERSION:
        return archive.manifest.get(method + "_state", "unknown")
    return "registered" if archive.manifest.get(method) else "unknown"


def bound(archive, link):
    return (link.active and link.registration_status == "Verified"
            and (archive.manifest.get("credential_version") != VERSION
                 or archive.manifest.get("identity") == identity(link)))


def identity(link):
    return digest(link.device_id, link.employee_id, link.uid, link.user_id, link.verified_name)


@sensitive_variables()
def card_state(value, blocked):
    if type(value) is not int or not 0 <= value < 2**32:
        return "unknown", 0
    if not value:
        return "absent", 0
    return ("conflict", 0) if blocked else ("registered", value)


@sensitive_variables()
def password_state(value):
    if value == "":
        return "absent", ""
    if not isinstance(value, str):
        return "unknown", ""
    if not value.strip("*• ") or not value.isascii() or not value.isprintable() or len(value) > 8:
        return "reset", ""
    return "registered", value


@sensitive_variables()
def save(job, terminal, serial, entries):
    material = None
    try:
        if entries:
            material = template_key()
    except EnrollmentProblem:
        pass
    for offset in range(0, len(entries), 64):
        chunk = entries[offset:offset + 64]
        snapshots = terminal.credential_snapshots
        selected = {entry.key: snapshots[entry.key] for entry in chunk if entry.key in snapshots}
        try:
            store_chunk(terminal, serial, chunk, selected, material)
        except Exception:
            # A failed archive/readback rolls back only optional credentials.
            for entry in chunk:
                entry.refresh_from_db(fields=["detail"])
                entry.detail["credentials_unavailable"] = 1
            ExchangeEntry.objects.bulk_update(chunk, ["detail"])


@transaction.atomic
@sensitive_variables()
def store_chunk(terminal, serial, entries, selected, material, *, record_entries=True):
    if material is None:
        for entry in entries:
            entry.detail["credentials_unavailable"] = 1
        if record_entries:
            ExchangeEntry.objects.bulk_update(entries, ["detail"])
        return
    cipher, card_key = material
    links = {link.employee_id: link for link in DeviceEnrollment.objects.filter(
        device=terminal.device, employee_id__in=[entry.employee_id for entry in entries]
    ).select_related("archive")}
    cards = {u.card for u in selected.values() if type(u.card) is int and 0 < u.card < 2**32}
    tokens = {card_identifier(card_key, card) for card in cards}
    owners = {}
    for token, owner in TerminalArchive.objects.filter(
        manifest__card_token__in=tokens
    ).values_list("manifest__card_token", "enrollment__employee_id"):
        owners.setdefault(token, set()).add(owner)
    for token, owner in TerminalProvisioning.objects.filter(card_token__in=tokens).values_list(
        "card_token", "profile__employee_id"
    ):
        owners.setdefault(token, set()).add(owner)
    if cards:
        # Keep legacy manual card values out of query parameters and SQL diagnostics.
        for number, owner in TerminalProfile.objects.exclude(card_number="").values_list(
            "card_number", "employee_id"
        ).iterator():
            if number.isascii() and number.isdecimal() and int(number) in cards:
                owners.setdefault(card_identifier(card_key, int(number)), set()).add(owner)
    fresh, updated, expected = [], [], {}
    for entry in entries:
        link = links.get(entry.employee_id)
        source = selected.get(entry.key)
        if not (entry.detail.get("saved") and link and source and link.registration_status == "Verified"
                and (link.uid, link.user_id, link.verified_name) == (source.uid, source.user_id, source.name)):
            entry.detail["credentials_unavailable"] = 1
            continue
        old = getattr(link, "archive", None)
        if old and (old.serial != serial or old.manifest.get("credential_version") != VERSION or not bound(old, link)):
            # Legacy or differently bound backups remain intact.
            entry.detail["credentials_unavailable"] = 1
            continue
        previous = unpack(old, cipher) if old and cipher else None
        token = card_identifier(card_key, source.card) if type(source.card) is int and source.card > 0 else None
        blocked = bool(token and (terminal.credential_card_counts[source.card] != 1
                                  or owners.get(token, set()) - {link.employee_id}))
        card_status, card = card_state(source.card, blocked)
        password_status, password = password_state(source.password)
        if previous and previous.card and card != previous.card:
            if card:
                card_status = "conflict"
            card = previous.card
        if previous and previous.password and password != previous.password:
            if password:
                password_status = "reset"
            password = previous.password
        if card_status == "registered":
            owners.setdefault(card_identifier(card_key, card), set()).add(link.employee_id)
        manifest = dict(credential_version=VERSION, identity=identity(link), complete=False, slots={},
                        card=bool(card), password=bool(password), role=source.privilege,
                        card_state=card_status, password_state=password_status)
        if getattr(terminal.connection, "fingers", None) == 0:
            manifest["fingerprint_state"] = "absent"
        if card:
            manifest.update(card_last4=str(card)[-4:] if len(str(card)) > 4 else "",
                            card_token=card_identifier(card_key, card))
        payload = [link.verified_name, source.privilege, password, source.group_id, card]
        archive = old or TerminalArchive(enrollment=link)
        unchanged = bool(previous and old.manifest == manifest and
                         [previous.name, previous.privilege, previous.password, previous.group_id, previous.card] == payload)
        archive.serial, archive.manifest, archive.downloaded = serial, manifest, timezone.now()
        if not unchanged:
            nonce = os.urandom(12)
            archive.sealed = nonce + cipher.encrypt(nonce, json.dumps(payload).encode(),
                                                   context(link, serial, archive.algorithm, manifest))
            expected[link.pk] = payload
        (updated if old else fresh).append(archive)
        card_saved = card_status == "registered" and not (previous and previous.card)
        password_saved = password_status == "registered" and not (previous and previous.password)
        entry.detail.update(cards_saved=int(card_saved), password_backups=int(password_saved),
                            credentials_unavailable=sum(state in ("unknown", "reset", "conflict")
                                                        for state in (card_status, password_status)))
        if card_saved or password_saved:
            entry.detail["modified"] = True
            if entry.status == "Already Saved":
                entry.status = "Updated"
    TerminalArchive.objects.bulk_create(fresh)
    TerminalArchive.objects.bulk_update(updated, ["sealed", "downloaded", "manifest"])
    for archive in TerminalArchive.objects.filter(enrollment_id__in=expected).select_related("enrollment"):
        user = unpack(archive, cipher)
        if [user.name, user.privilege, user.password, user.group_id, user.card] != expected.pop(archive.enrollment_id):
            raise ValueError("Credential archive readback failed.")
    if expected:
        raise ValueError("Credential archive missing after save.")
    if record_entries:
        ExchangeEntry.objects.bulk_update(entries, ["detail", "status"])


@sensitive_variables()
def save_destination(terminal, serial, link, user):
    records = SimpleNamespace(device=terminal.device, connection=terminal.connection,
                              credential_card_counts=Counter(row.card for row in terminal.users if row.card))
    entry = SimpleNamespace(key=user.uid, employee_id=link.employee_id, detail={"saved": True}, status="Transferred")
    store_chunk(records, serial, [entry], {user.uid: user}, template_key(), record_entries=False)
    return not entry.detail.get("credentials_unavailable")
