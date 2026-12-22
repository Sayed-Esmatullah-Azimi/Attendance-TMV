"""Send a single native restart and monitor the verified terminal under its normal locks."""
import json
import socket
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID

from django.contrib.admin.models import CHANGE, LogEntry
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from zk import const
from zk.exception import ZKError, ZKErrorConnection, ZKErrorResponse, ZKNetworkError

from . import roles
from .exchange_service import BUSY, check_device
from .fingerprint_device import DeviceBusy, exclusive_device
from .models import Device, DeviceCompatibility, EmployeeExchange, EmployeeTransfer, FingerprintSync, TerminalArchive, TerminalRoleEvent
from .transfer_devices import Conflict, Unsupported, digest, locked, terminal_identity
from .views import DEVICE_PORT, _connect_to_device

PREFIX = "Remote device restart | "
POLL_INTERVAL = 2
PROBE_TIMEOUT = .45
SDK_TIMEOUT = 1.5
INITIAL_TIMEOUT = 3
NETWORK_ERRORS = (OSError, ZKNetworkError, ZKErrorConnection)
BUSY_MESSAGE = "This device is busy. Wait for the current operation to finish."


def permitted(user):
    return user.is_active and user.is_staff and user.is_superuser


def audit_rows(device_id):
    return LogEntry.objects.filter(content_type=ContentType.objects.get_for_model(Device),
                                   object_id=str(device_id), action_flag=CHANGE,
                                   change_message__startswith=PREFIX)


def details(log):
    return json.loads(log.change_message[len(PREFIX):])


def update(log, state, message="", *, finished=False, **fields):
    data = details(log)
    data.update(state=state, message=message, finished=finished, **fields)
    log.change_message = PREFIX + json.dumps(data, ensure_ascii=False)
    log.save(update_fields=["change_message"])


def outcome(log):
    data = details(log)
    if not data["finished"] and (timezone.now() - log.action_time).total_seconds() > wait_limit() + 35:
        data.update(state="Restart unconfirmed", finished=True,
                    message="Monitoring ended unexpectedly. Check the terminal before requesting another restart.")
    return dict(id=log.pk, state=data["state"], message=data["message"], finished=data["finished"],
                connected=data.get("connected"), reconnected_at=data.get("reconnected_at"),
                retryable=data.get("retryable", False), metrics=data.get("metrics", {}))


def wait_limit():
    return max(1, settings.DEVICE_RESTART_WAIT_SECONDS)


def tcp_available(device, timeout=PROBE_TIMEOUT):
    try:
        with socket.create_connection((device.ip, DEVICE_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def verify_response(connection, serial):
    if terminal_identity(connection) != digest(serial):
        raise Conflict("A different terminal answered at the selected IP address.")
    connection.get_time()


def busy(device):
    if EmployeeTransfer.objects.filter(Q(source=device) | Q(destination=device), status="Running").exists():
        return True
    jobs = EmployeeExchange.objects.filter(state__in=BUSY).values_list("source_id", "options")
    return any(source == device.pk or device.pk in options.get("devices", [])
               for source, options in jobs)


def ensure_address(device):
    if Device.objects.filter(ip=device.ip).exclude(pk=device.pk).exists():
        raise Conflict("More than one device uses this IP address. Resolve the duplicate before restarting.")


def verified_serial(device, connection):
    identity = terminal_identity(connection)
    serial = check_device(SimpleNamespace(device=device, connection=connection, identity=identity)).upper()
    recorded = DeviceCompatibility.objects.filter(device=device, address=device.ip).exclude(serial="").first()
    if recorded and recorded.serial.upper() != serial:
        raise Conflict("Connected terminal serial differs from the saved serial.")
    trusted = bool(recorded or roles.terminal_binding(device.pk)
                   or FingerprintSync.objects.filter(device=device, enabled=True, serial__iexact=serial).exists()
                   or TerminalArchive.objects.filter(enrollment__device=device, serial__iexact=serial).exists())
    if not trusted:
        raise Conflict("Terminal identity is not recorded. Check its serial on the Global Finger-slot Configuration page before restarting.")
    if (DeviceCompatibility.objects.filter(serial__iexact=serial).exclude(device=device).exists()
            or TerminalRoleEvent.objects.filter(terminal=identity, device_id__isnull=False).exclude(device_id=device.pk).exists()
            or FingerprintSync.objects.filter(serial__iexact=serial, enabled=True).exclude(device=device).exists()
            or TerminalArchive.objects.filter(serial__iexact=serial).exclude(enrollment__device=device).exists()):
        raise Conflict("The terminal serial is associated with multiple devices.")
    return serial, identity


def close(connection, *, reboot_sent=False):
    if connection is None:
        return
    try:
        if not reboot_sent:
            connection.disconnect()
    except (ZKError, OSError):
        pass
    finally:
        socket = getattr(connection, "_ZK__sock", None)
        if socket is not None:
            try:
                socket.close()
            except OSError:
                pass


def monitor(device, log, serial, acknowledged, transport, sent_at, metrics):
    deadline = sent_at + wait_limit()
    outage_at = None
    connected_at = None

    def transition(state, message="", **kwargs):
        if details(log)["state"] != state or kwargs:
            update(log, state, message, metrics=metrics, **kwargs)

    def finish(state, message, connected=False, **kwargs):
        metrics["monitor_seconds"] = round(monotonic() - sent_at, 3)
        if connected and outage_at is not None:
            metrics["observed_outage_seconds"] = round(monotonic() - outage_at, 3)
        transition(state, message, finished=True, connected=connected, retryable=not connected, **kwargs)

    while monotonic() < deadline:
        started = monotonic()
        connection = None
        current = Device.objects.filter(pk=device.pk).first()
        if not current or current.ip != device.ip or current.password != device.password:
            raise Conflict("Device connection settings changed while monitoring.")
        ensure_address(current)
        try:
            if transport == "tcp":
                metrics["availability_checks"] += 1
                if not tcp_available(current, min(PROBE_TIMEOUT, max(.01, deadline - monotonic()))):
                    raise ConnectionError
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            if outage_at is not None:
                transition("Reconnecting")
            metrics["sdk_attempts"] += 1
            connection = _connect_to_device(current, timeout=min(SDK_TIMEOUT, remaining / 5), transport=transport)
            verify_response(connection, serial)
            connected_at = timezone.now().isoformat()
            if outage_at is not None:
                if acknowledged:
                    return finish("Connected", "Device restarted successfully and is now connected.",
                                  connected=True, reconnected_at=connected_at)
                return finish("Restart unconfirmed",
                              "The device is connected, but it did not acknowledge the restart command.",
                              connected=True, reconnected_at=connected_at)
            transition("Waiting for device", "The terminal still responds. Waiting for a restart interruption.")
        except NETWORK_ERRORS:
            connected_at = None
            first_outage = outage_at is None
            if first_outage:
                outage_at = monotonic()
            transition("Restarting device" if first_outage else "Waiting for device",
                       "The terminal is temporarily unavailable.")
        except (ZKErrorResponse, Unsupported):
            connected_at = None
            transition("Waiting for device", "The terminal is responding but has not accepted an SDK session.")
        finally:
            close(connection)
        remaining = min(deadline, started + POLL_INTERVAL) - monotonic()
        if remaining > 0:
            sleep(remaining)

    message = ("The device is connected, but a restart interruption was not observed." if connected_at else
               "The restart command was sent, but the device has not reconnected yet." if acknowledged else
               "The restart was not acknowledged and the device connection could not be verified.")
    finish("Restart unconfirmed", message, connected=bool(connected_at))


def perform(device, log):
    connection = None
    sent = False
    try:
        check = get_user_model().objects.get(pk=log.user_id)
        if not permitted(check):
            raise PermissionDenied
        ensure_address(device)
        transport = "tcp" if tcp_available(device) else "udp"
        metrics = dict(restart_commands=0, availability_checks=1, sdk_attempts=1,
                       initial_sdk_timeout=INITIAL_TIMEOUT, reconnect_sdk_timeout=SDK_TIMEOUT)
        update(log, "Connecting", metrics=metrics)
        try:
            connection = _connect_to_device(device, timeout=INITIAL_TIMEOUT, transport=transport)
        except NETWORK_ERRORS:
            return update(log, "Failed", "Unable to connect to the selected device.", finished=True, connected=False)
        except ZKError:
            return update(log, "Failed", "Device connection was rejected. Check the communication settings.", finished=True)
        serial, identity = verified_serial(device, connection)
        with exclusive_device(identity):
            restart = getattr(connection, "restart", None)
            if not callable(restart):
                return update(log, "Failed", "This device does not support remote restart.", finished=True)
            current = Device.objects.get(pk=device.pk)
            if current.ip != device.ip or current.password != device.password:
                raise Conflict("Device connection settings changed before the restart.")
            ensure_address(current)
            connection.get_time()
            metrics["restart_commands"] = 1
            update(log, "Sending restart command", attempting=True, metrics=metrics)
            sent_at = monotonic()
            sent = True
            try:
                acknowledged = restart() is True
            except (AttributeError, NotImplementedError):
                return update(log, "Failed", "This device does not support remote restart.", finished=True)
            except NETWORK_ERRORS:
                acknowledged = False
            except ZKErrorResponse:
                code = getattr(connection, "_ZK__response", None)
                message = ("This device does not support remote restart."
                           if code in (const.CMD_ACK_ERROR_CMD, const.CMD_ACK_UNKNOWN)
                           else "The terminal rejected the restart command.")
                return update(log, "Failed", message, finished=True)
            finally:
                close(connection, reboot_sent=True)
                connection = None
            update(log, "Restart command sent", "Waiting for the terminal to return.", acknowledged=acknowledged)
            monitor(device, log, serial, acknowledged, transport, sent_at, metrics)
    except PermissionDenied:
        update(log, "Failed", "Restart permission is no longer available.", finished=True)
    except (Conflict, Unsupported) as error:
        update(log, "Restart unconfirmed" if sent else "Failed", str(error), finished=True)
    except DeviceBusy:
        update(log, "Failed", BUSY_MESSAGE, finished=True)
    except NETWORK_ERRORS:
        update(log, "Restart unconfirmed" if sent else "Failed",
               "SDK communication with the selected device failed.", finished=True)
    except Exception:
        update(log, "Restart unconfirmed" if sent else "Failed",
               "The restart could not be verified. Check the terminal before trying again.", finished=True)
    finally:
        close(connection, reboot_sent=sent)


def worker(log_id):
    close_old_connections()
    try:
        log = LogEntry.objects.get(pk=log_id)
        device = Device.objects.filter(pk=log.object_id).first()
        if not device or str(device.ip) != details(log)["address"]:
            return update(log, "Failed", "Device changed after confirmation.", finished=True)
        try:
            with exclusive_device(f"attendance-{device.pk}"), locked(device):
                log.refresh_from_db(fields=["change_message"])
                if details(log).get("attempting") or outcome(log)["finished"]:
                    return
                if busy(device):
                    return update(log, "Failed", BUSY_MESSAGE, finished=True)
                perform(device, log)
        except (DeviceBusy, Conflict):
            update(log, "Failed", BUSY_MESSAGE, finished=True)
    finally:
        close_old_connections()


def launch(log):
    Thread(target=worker, args=(log.pk,), daemon=True, name=f"terminal-restart-{log.pk}").start()


@never_cache
@require_POST
def start(request, pk):
    if not permitted(request.user):
        raise PermissionDenied
    device = get_object_or_404(Device, pk=pk)
    if request.POST.get("address") != str(device.ip):
        return JsonResponse({"error": "Device address changed. Refresh and confirm again."}, status=409)
    try:
        nonce = UUID(request.POST.get("request_id", "")).hex
    except ValueError:
        return JsonResponse({"error": "Invalid restart request."}, status=400)
    try:
        with exclusive_device(f"restart-request-{pk}"):
            records = audit_rows(pk)
            seen = records.filter(user=request.user, change_message__contains=f'"request_id": "{nonce}"').first()
            if seen:
                return JsonResponse(outcome(seen))
            latest = records.first()
            if latest and not outcome(latest)["finished"]:
                if latest.user_id == request.user.pk:
                    return JsonResponse(outcome(latest))
                raise DeviceBusy
            with exclusive_device(f"attendance-{pk}"), locked(device):
                if busy(device):
                    raise DeviceBusy
                if latest and not details(latest)["finished"]:
                    update(latest, "Restart unconfirmed", outcome(latest)["message"], finished=True)
                entry = LogEntry.objects.create(user=request.user, content_type=ContentType.objects.get_for_model(Device),
                    object_id=str(pk), object_repr=device.name[:200], action_flag=CHANGE,
                    change_message=PREFIX + json.dumps(dict(request_id=nonce, address=str(device.ip),
                        device_name=device.name, device_id=pk, requested_at=timezone.now().isoformat(),
                        state="Connecting", message="", finished=False), ensure_ascii=False))
            try:
                launch(entry)
            except RuntimeError:
                update(entry, "Failed", "Could not start restart monitoring.", finished=True)
            return JsonResponse(outcome(entry), status=202)
    except (DeviceBusy, Conflict):
        return JsonResponse({"error": BUSY_MESSAGE}, status=409)


@never_cache
@require_GET
def status(request, pk, restart_id):
    if not permitted(request.user):
        raise PermissionDenied
    log = get_object_or_404(audit_rows(pk), pk=restart_id, user=request.user)
    return JsonResponse(outcome(log))


@never_cache
@require_POST
def retry_connection(request, pk, restart_id):
    if not permitted(request.user):
        raise PermissionDenied
    log = get_object_or_404(audit_rows(pk), pk=restart_id, user=request.user)
    if not outcome(log)["finished"] or not outcome(log)["retryable"]:
        return JsonResponse({"error": "This restart is not waiting for a connection retry."}, status=409)
    device = get_object_or_404(Device, pk=pk)
    if str(device.ip) != details(log)["address"]:
        return JsonResponse({"error": "Device address changed. Use Connect on the device row."}, status=409)
    try:
        with exclusive_device(f"attendance-{pk}"), locked(device):
            if busy(device):
                raise DeviceBusy
            ensure_address(device)
            transport = "tcp" if tcp_available(device) else "udp"
            connection = _connect_to_device(device, timeout=SDK_TIMEOUT, transport=transport)
            try:
                _, identity = verified_serial(device, connection)
                with exclusive_device(identity):
                    connection.get_time()
            finally:
                close(connection)
    except DeviceBusy:
        return JsonResponse({"error": BUSY_MESSAGE}, status=409)
    except (Conflict, Unsupported) as error:
        return JsonResponse({"error": str(error)}, status=409)
    except (*NETWORK_ERRORS, ZKError):
        return JsonResponse({"error": "Unable to verify the device connection."}, status=503)
    return JsonResponse({"connected": True, "message": "The device is connected. The original restart remains unconfirmed."})
