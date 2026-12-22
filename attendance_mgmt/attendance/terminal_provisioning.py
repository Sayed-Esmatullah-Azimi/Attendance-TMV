"""Encrypted local credentials awaiting authorized device provisioning."""
import json
import os

from django.views.decorators.debug import sensitive_variables

from .download_credentials import card_identifier
from .models import TerminalProvisioning


def context(profile):
    return json.dumps(["attendflow-terminal-provisioning-v1", profile.pk,
                       profile.employee_id, profile.user_id]).encode()


@sensitive_variables()
def seal(profile, card, password, material):
    cipher, card_key = material
    nonce = os.urandom(12)
    sealed = nonce + cipher.encrypt(nonce, json.dumps([card, password]).encode(), context(profile))
    return TerminalProvisioning(profile=profile, sealed=sealed, has_password=bool(password),
                                card_token=card_identifier(card_key, int(card)) if card else None)


@sensitive_variables()
def open_credentials(record, profile, material):
    data = bytes(record.sealed)
    return json.loads(material[0].decrypt(data[:12], data[12:], context(profile)))
