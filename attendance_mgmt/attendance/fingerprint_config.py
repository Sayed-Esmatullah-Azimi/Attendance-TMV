import base64
import binascii
import hmac
import os
import sys
from dataclasses import dataclass, field

from django.db import DatabaseError
from django.views.decorators.debug import sensitive_variables

from .models import FingerprintTemplate


KEY_NAME = "ATTENDANCE_FINGERPRINT_KEY"


@dataclass(frozen=True)
class FingerprintConfiguration:
    dependency_available: bool
    source: str
    key_status: str
    saved_status: str
    error: str
    material: tuple | None = field(default=None, repr=False)


@sensitive_variables()
def windows_user_key():
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, kind = winreg.QueryValueEx(key, KEY_NAME)
            return value if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else None
    except OSError:
        return None


def encryption_dependency():
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM, InvalidTag


def template_context(enrollment_id, device_id, slot):
    return f"{enrollment_id}:{device_id}:{slot}".encode()


@sensitive_variables()
def fingerprint_configuration():
    try:
        aes_gcm, invalid_tag = encryption_dependency()
    except (ImportError, OSError):
        aes_gcm = None

    value = os.environ.get(KEY_NAME)
    source = "Django process environment"
    if value is None:
        # CMD and the Django autoreloader may inherit an older environment after setx.
        value = windows_user_key()
        source = "Windows current-user environment" if value is not None else "None"

    key = None
    if value is None:
        key_status = "Missing"
    elif not value.strip():
        key_status = "Empty"
    else:
        try:
            decoded = base64.b64decode(value, altchars=b"-_", validate=True)
            if len(decoded) != 32:
                key_status = "Wrong decoded length"
            else:
                key = decoded
                key_status = "Valid (32 bytes)"
        except (ValueError, binascii.Error):
            key_status = "Invalid Base64"

    material = None
    recovery = "For first-time setup, configure an external key. Otherwise restore the original from backup."
    saved_status = "No locally saved templates in this database"
    try:
        sample = FingerprintTemplate.objects.order_by("pk").values_list(
            "enrollment_id", "enrollment__device_id", "slot", "ciphertext",
        ).first()
        if sample is not None:
            recovery = "Restore the original key from your secure backup. Do not create a replacement."
            saved_status = "Saved templates exist (key could not be checked)"
    except DatabaseError:
        sample = None
        saved_status = "Could not check saved templates"
        recovery = "Check the fingerprint database migration and restore the original key if one was used."

    if key is not None and aes_gcm is not None and saved_status != "Could not check saved templates":
        cipher = aes_gcm(key)
        if sample is not None:
            enrollment_id, device_id, slot, ciphertext = sample
            try:
                cipher.decrypt(ciphertext[:12], ciphertext[12:], template_context(enrollment_id, device_id, slot))
                saved_status = "Key verified against one saved template"
            except (invalid_tag, ValueError):
                saved_status = "Key could not unlock a saved template"
        if saved_status != "Key could not unlock a saved template":
            material = (cipher, hmac.digest(key, b"attendflow fingerprint comparison v1", "sha256"))

    if aes_gcm is None:
        error = "Fingerprint encryption is unavailable in Django’s Python. Install requirements-fingerprint.txt with that interpreter."
    elif key_status in ("Missing", "Empty"):
        error = f"ATTENDANCE_FINGERPRINT_KEY is {key_status.lower()}. {recovery}"
    elif key_status == "Invalid Base64":
        error = f"ATTENDANCE_FINGERPRINT_KEY is not valid Base64. Use the original value without surrounding quotes or spaces. {recovery}"
    elif key_status == "Wrong decoded length":
        error = f"ATTENDANCE_FINGERPRINT_KEY must decode to exactly 32 bytes. {recovery}"
    elif saved_status == "Key could not unlock a saved template":
        error = "The configured key could not unlock an existing fingerprint. Restore the original key before enrolling."
    elif material is None:
        error = "Could not check the saved fingerprint database. Check its migration and availability before enrolling."
    else:
        error = ""
    return FingerprintConfiguration(aes_gcm is not None, source, key_status, saved_status, error, material)
