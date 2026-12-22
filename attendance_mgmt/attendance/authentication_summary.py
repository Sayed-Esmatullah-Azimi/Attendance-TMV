"""Public credential metadata for scoped employee pages. Never opens sealed data."""
from . import download_credentials as credentials, fingerprint_evidence as evidence

LABELS = {
    "registered": "Registered", "absent": "Not registered", "unknown": "Unknown",
    "pending": "Pending verification", "invalid": "Invalid", "conflict": "Card conflict",
    "reset": "Reset required",
    "local": "Saved locally",
}
METHODS = (("fingerprint", "Fingerprint"), ("card", "RFID Card"), ("password", "Password"))


def badge(state):
    return {"state": state, "label": LABELS[state]}


def device_summary(link):
    archive = getattr(link, "archive", None)
    if archive and not credentials.bound(archive, link):
        archive = None
    metadata = archive.manifest if archive else {}
    records = list(link.fingerprints.all())
    verified = {fp.finger for fp in records if evidence.status(fp) in (evidence.READY, evidence.INCOMPATIBLE)}
    ready = {fp.finger for fp in records if evidence.status(fp) == evidence.READY}
    saved = {fp.finger for fp in records if fp.valid is not False}
    observed = "registered" if verified else "pending" if saved else "invalid" if records else metadata.get("fingerprint_state", "unknown")
    card = credentials.observation(archive, "card") if archive else "unknown"
    password = credentials.observation(archive, "password") if archive else "unknown"
    if archive and not metadata.get("credential_version") and (archive.warning or not metadata.get("complete")):
        card = "pending" if card == "registered" else card
        password = "pending" if password == "registered" else password
    dates = [fp.synced_at for fp in records if fp.synced_at]
    if archive:
        dates.append(archive.downloaded)
    return dict(id=link.device_id, name=link.device.name, fingerprint=observed, card=card, password=password,
                suffix=metadata.get("card_last4", "") if card == "registered" else "",
                saved=saved, verified=verified, ready=ready, last_sync=max(dates, default=None),
                fingerprint_sync=max((fp.synced_at for fp in records if fp.synced_at), default=None),
                credential_sync=archive.downloaded if archive else None,
                role=metadata.get("role"))


def aggregate(rows):
    summary = {"last_sync": max((row["last_sync"] for row in rows if row["last_sync"]), default=None)}
    for method, _ in METHODS:
        states = {row[method] for row in rows}
        state = next((value for value in ("registered", "reset", "conflict", "pending", "invalid") if value in states),
                     "absent" if states == {"absent"} else "unknown")
        summary[method] = badge(state)
        summary[method]["mixed"] = len(states) > 1
        if method != "fingerprint":
            summary[method]["transfer"] = any(row[method] == "registered" and row["role"] == 0 for row in rows)
            summary[method]["last_sync"] = max((row["credential_sync"] for row in rows
                                                if row["credential_sync"] and row[method] != "unknown"), default=None)
    for key in ("saved", "verified", "ready"):
        summary[key] = len(set().union(*(row[key] for row in rows)))
    suffixes = {row["suffix"] for row in rows if row["card"] == "registered"}
    summary["suffix"] = next(iter(suffixes)) if len(suffixes) == 1 else ""
    summary["fingerprint"]["last_sync"] = max((row["fingerprint_sync"] or row["credential_sync"] for row in rows
                                               if row["fingerprint_sync"] or
                                               (row["credential_sync"] and row["fingerprint"] == "absent")), default=None)
    return summary


def comparison(links, profile=None, *, include_local=True):
    rows = [device_summary(link) for link in links]
    summary = aggregate(rows)
    if include_local and profile:
        pending = getattr(profile, "provisioning", None)
        if summary["fingerprint"]["state"] in ("unknown", "absent", "pending") and profile.verification_mode == "fingerprint":
            summary["fingerprint"] = dict(summary["fingerprint"], state="pending", label="Fingerprint Pending")
        if pending and pending.card_token and summary["card"]["state"] != "registered":
            summary["card"] = dict(summary["card"], state="local", label="Card Saved Locally", transfer=True)
        if pending and pending.has_password and summary["password"]["state"] != "registered":
            summary["password"] = dict(summary["password"], state="local", label="Password Saved Locally", transfer=True)
        elif profile.verification_mode == "password" and summary["password"]["state"] in ("unknown", "absent"):
            summary["password"] = dict(summary["password"], state="pending", label="Password Pending")
        summary["pending_device"] = not any(link.registration_status == "Verified" for link in links)
    for method, label in (("card", "Card Registered on Device"), ("password", "Password Configured on Device"),
                          ("fingerprint", "Fingerprint Registered")):
        if summary[method]["state"] == "registered":
            summary[method]["label"] = label
    device_rows = [dict(row, summary=aggregate([row])) for row in rows]
    return summary, device_rows


def icons(summary):
    return [(kind, label, summary[kind]) for kind, label in METHODS]
