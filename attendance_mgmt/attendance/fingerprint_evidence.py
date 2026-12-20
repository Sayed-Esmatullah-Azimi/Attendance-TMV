"""Evidence shared by download, recovery, enrollment and transfer. Never log a Finger."""
from collections import Counter
from struct import pack, unpack_from

from django.views.decorators.debug import sensitive_variables
from zk import ZK, const
from zk.finger import Finger

from .fingerprint_slots import FINGERS

SUPPORTED = (9, 10)
SELECTIVE = "Selective read. Full directory and validity could not be verified."
PENDING = "Pending Verification"
INVALID = "Invalid"
READY = "Ready for Transfer"
INCOMPATIBLE = "Incompatible"
VERIFIED = "Verified"
STORED = "Total Stored"


def problem(raw, version, *, native=False):
    if version not in SUPPORTED:
        return "Unknown or unsupported fingerprint algorithm."
    if not raw or len(raw) > 65529 or not any(raw):
        return "Empty or unsupported fingerprint payload."
    # The deployed v10 format carries a big-endian total length at offset 8.
    # Third-party adapters may supply their own length-checked Finger records.
    if native and version == 10:
        if len(raw) <= 10 or int.from_bytes(raw[8:10], "big") != len(raw):
            return "Truncated or unsupported v10 fingerprint layout."
    return ""


@sensitive_variables()
def read_slot(conn, uid, slot):
    """Return (record, device supplied validity). Never trust pyzk's synthetic 1."""
    framed = getattr(conn, "get_user_template_record", None)
    if callable(framed):
        # Explicit adapter contract: a complete, device-framed directory record.
        frame = framed(uid, slot)
        if frame is None:
            return None, False
        size, owner, index, valid = unpack_from("<HHbb", frame)
        if size != len(frame) or size <= 6 or (owner, index) != (uid, slot):
            raise ValueError("Malformed fingerprint record.")
        return Finger(owner, index, valid, frame[6:]), True
    if not isinstance(conn, ZK):
        return conn.get_user_template(uid, slot), False
    # pyzk 0.9 get_user_template() strips one byte and sometimes six more.
    # Read the same command without trimming any bytes inside the declared payload.
    for _ in range(3):
        conn._ZK__send_command(88, pack("<hb", uid, slot), 1032)
        wire = conn._ZK__recieve_chunk()
        if wire is None:
            continue
        size = int.from_bytes(wire[8:10], "big")
        trailer = wire[size:]
        if (size <= 10 or size > len(wire)
                or not (not trailer or len(trailer) == 1 or len(trailer) == 7 and trailer[:6] == bytes(6))):
            raise ValueError("Truncated or unsupported single-slot response.")
        return Finger(uid, slot, 1, wire[:size]), False
    return None, False


def ranged_reader(conn):
    return (isinstance(conn, ZK) and getattr(conn, "tcp", False)
            and callable(getattr(conn, "_ZK__read_chunk", None)) and not getattr(conn, "verbose", False))


class RangeError(ValueError):
    """Only fixed diagnostic messages may cross the worker boundary."""


@sensitive_variables()
def selected_records(conn, requested, proceed):
    """pyzk 0.9 TCP. Read directory metadata, skip unselected bodies at the terminal.

    Ask for the ACK header alone, so an unexpected inline directory cannot be
    consumed. Never continue the session after an unframed or short response.
    """
    count = conn.fingers
    if count == 0:
        return
    ack = conn._ZK__send_command(1503, pack("<bhii", 1, const.CMD_DB_RRQ, const.FCT_FINGERTMP, 0), 8)
    if ack.get("code") != const.CMD_ACK_OK or conn._ZK__tcp_length != 21:
        raise RangeError("Terminal does not support bounded fingerprint reads.")
    header = bytearray()
    while len(header) < 13:
        part = conn._ZK__sock.recv(13 - len(header))
        if not part:
            raise ConnectionError("Incomplete buffer acknowledgement.")
        header.extend(part)
    size = unpack_from("<I", header, 1)[0]

    def read(start, length):
        result = conn._ZK__read_chunk(start, length)
        if not result or len(result) != length:
            raise RangeError("Short fingerprint range.")
        return result

    try:
        if not 0 < count <= 655350 or not 4 + 6*count <= size <= min(4 + 65535*count, 2**31-1):
            raise RangeError("Invalid terminal directory bounds.")
        if unpack_from("<I", read(0, 4))[0] != size - 4:
            raise RangeError("Directory size mismatch.")
        offset = 4
        seen = set()
        for _ in range(count):
            if offset + 6 > size:
                raise RangeError("Truncated directory header.")
            length, uid, slot, valid = unpack_from("<HHbb", read(offset, 6))
            if length <= 6 or offset + length > size:
                raise RangeError("Invalid record bounds.")
            if uid in requested and (requested[uid] is None or slot in requested[uid] or slot not in range(10)):
                if uid not in seen:
                    if not proceed():
                        raise InterruptedError("Read cancelled.")
                    seen.add(uid)
                # Do not fetch invalid, unselected or unmapped biometric payloads.
                raw = read(offset + 6, length - 6) if valid == 1 and slot in range(10) else b""
                yield Finger(uid, slot, valid, raw)
            offset += length
        if offset != size:
            raise RangeError("Unexpected trailing directory records.")
    finally:
        conn.free_data()


def status(fp, mapping=None, algorithm=None):
    link = fp.enrollment
    if fp.valid is False:
        return INVALID
    if (fp.valid is not True or not fp.verified_at or not fp.source_serial
            or not link.active or link.registration_status != "Verified"
            or (fp.source_uid, fp.source_pin) != (link.uid, link.user_id)):
        return PENDING
    if (fp.algorithm not in SUPPORTED or fp.finger not in FINGERS or fp.slot not in range(10)
            or (mapping is not None and mapping.problem_for(fp.finger))
            or (algorithm is not None and algorithm != fp.algorithm)):
        return INCOMPATIBLE
    return READY


def counts(records):
    totals = Counter({k: 0 for k in (STORED, VERIFIED, PENDING, INVALID, READY, INCOMPATIBLE)})
    for fp in records:
        state = status(fp)
        totals[STORED] += 1
        totals[state] += 1
        totals[VERIFIED] += int(state in (READY, INCOMPATIBLE))
    return dict(totals)
