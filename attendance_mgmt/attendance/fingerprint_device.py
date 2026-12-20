import hashlib
import os
import socket
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings
from zk.exception import ZKErrorResponse, ZKNetworkError

from .views import _connect_to_device


class DeviceBusy(Exception):
    pass


class CaptureCancelled(Exception):
    pass


class UnsupportedCapture(Exception):
    pass


class DeviceStateError(Exception):
    pass


@contextmanager
def exclusive_device(device_id, *, wait=False):
    # Local SQLite workers share this OS lock. The OS releases it if a worker exits.
    db_name = settings.DATABASES["default"]["NAME"]
    db_identifier = str(db_name)
    if not db_identifier.startswith(("file:", ":memory:")):
        db_identifier = str(Path(db_name).resolve())
    instance = hashlib.sha256(os.fsencode(db_identifier)).hexdigest()[:20]
    lock_path = Path(tempfile.gettempdir()) / f"attendflow-{instance}-terminal-{device_id}.lock"
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                while True:
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except PermissionError:
                        if not wait:
                            raise
                        time.sleep(0.2)
            else:
                import fcntl
                fcntl.flock(lock_file, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError, OSError) as exc:
            raise DeviceBusy from exc
        yield


@dataclass(frozen=True)
class RosterUser:
    uid: int
    pin: str
    name: str
    privilege: int = 0
    card: int = field(default=0, repr=False)


class CaptureSocket:
    """Keep pyzk 0.9's blocking enrollment receive cancellable and bounded."""

    def __init__(self, sock, cancelled, on_started, duration=90):
        self.sock = sock
        self.cancelled = cancelled
        self.deadline = time.monotonic() + duration
        self.on_started = on_started

    def __getattr__(self, name):
        return getattr(self.sock, name)

    def settimeout(self, value):
        # The vendor's per-receive timeout must not extend the operation deadline.
        # pyzk 0.9 sets 60 only after STARTENROLL is acknowledged.
        if value == 60 and self.on_started is not None:
            self.on_started()
            self.on_started = None

    def recv(self, *args):
        while True:
            if self.cancelled():
                raise CaptureCancelled
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.sock.settimeout(min(remaining, 0.75))
            try:
                return self.sock.recv(*args)
            except socket.timeout:
                continue


class PyzkFingerprintAdapter:
    def __init__(self, device):
        self.connection = _connect_to_device(device)
        self.requires_terminal_check = False

    @property
    def numeric_pin(self):
        return self.connection.user_packet_size == 28

    def roster(self):
        users = self.connection.get_users()
        if len(users) != self.connection.users or self.connection.user_packet_size not in (28, 72):
            raise DeviceStateError
        return [RosterUser(user.uid, str(user.user_id), user.name, user.privilege, user.card) for user in users]

    def can_create(self, pin, name):
        if self.numeric_pin and (
            not pin.isascii() or not pin.isdecimal() or int(pin) > 2**32 - 1 or str(int(pin)) != pin
        ):
            return False
        if "\0" in pin or "\0" in name:
            return False
        encoding = self.connection.encoding
        return len(pin.encode(encoding)) <= 24 and 0 < len(name.encode(encoding)) <= (
            8 if self.numeric_pin else 24
        )

    def register(self, uid, pin, name, privilege=0, card=0):
        self.connection.set_user(uid=uid, user_id=pin, name=name, privilege=privilege, card=card)

    def slot_templates(self, uid):
        # Use the bulk directory parser so the selected template is not altered by
        # get_user_template's firmware-dependent trimming of response bytes.
        fingers = self.connection.get_templates()
        if len(fingers) != self.connection.fingers:
            raise DeviceStateError
        templates = {}
        for finger in fingers:
            if finger.uid == uid:
                if (finger.fid in templates or finger.valid != 1 or not finger.template
                        or finger.fid not in range(10) or finger.size != len(finger.template)):
                    raise DeviceStateError
                templates[finger.fid] = bytes(finger.template)
        return templates

    def template(self, uid, slot):
        return self.slot_templates(uid).get(slot)

    def restore_verification(self):
        self.requires_terminal_check = False
        for restore in (lambda: self.connection.reg_event(0), self.connection.cancel_capture,
                        self.connection.verify_user):
            try:
                if restore() is False:
                    self.requires_terminal_check = True
            except Exception:
                self.requires_terminal_check = True
        return not self.requires_terminal_check

    def capture(self, uid, pin, slot, cancelled, on_started):
        connection = self.connection
        if not callable(getattr(connection, "enroll_user", None)):
            raise UnsupportedCapture("The installed adapter has no remote enrollment command.")
        # pyzk 0.9 serializes enrollment User IDs numerically on UDP.
        if not connection.tcp and (
            not pin.isascii() or not pin.isdecimal() or int(pin) > 2**32 - 1 or str(int(pin)) != pin
        ):
            raise UnsupportedCapture("The selected PIN cannot be sent exactly by pyzk over UDP.")
        sock = getattr(connection, "_ZK__sock", None)
        if sock is None:
            raise UnsupportedCapture("The installed adapter does not expose a cancellable enrollment connection.")
        try:
            if connection.enable_device() is not True:
                raise DeviceStateError("The terminal did not enable its sensor for enrollment.")
        except ZKErrorResponse as exc:
            raise DeviceStateError("The terminal rejected the command to enable its sensor.") from exc
        if cancelled():
            raise CaptureCancelled
        timeout = sock.gettimeout()
        connection._ZK__sock = CaptureSocket(sock, cancelled, on_started)
        try:
            return connection.enroll_user(uid=uid, temp_id=slot, user_id=pin) is True
        except ZKErrorResponse as exc:
            if str(exc).startswith("Cant Enroll user"):
                raise UnsupportedCapture("The terminal rejected pyzk's STARTENROLL command.") from exc
            raise DeviceStateError("The terminal rejected another pyzk enrollment command.") from exc
        except ZKNetworkError as exc:
            if isinstance(exc.__context__, (CaptureCancelled, TimeoutError)):
                raise exc.__context__ from None
            raise DeviceStateError("The terminal connection failed during remote enrollment.") from exc
        finally:
            connection._ZK__sock = sock
            sock.settimeout(timeout)
            self.restore_verification()

    def close(self):
        try:
            self.connection.disconnect()
        except Exception:
            self.requires_terminal_check = True
            sock = getattr(self.connection, "_ZK__sock", None)
            if sock is not None:
                sock.close()
