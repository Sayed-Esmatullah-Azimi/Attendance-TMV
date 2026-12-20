from io import BytesIO, StringIO
from struct import pack
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from zk import ZK, const
from zk.finger import Finger
from zk.user import User

from . import fingerprint_evidence as evidence, fingerprint_recovery as recovery
from .exchange_archive import save_sample
from .fingerprint_service import template_key
from .models import DeviceEnrollment, FingerprintTemplate
from .test_transfer import TerminalCase
from .transfer_devices import Conflict


class RecoveryTests(TerminalCase):
    def setUp(self):
        super().setUp()
        self.link = DeviceEnrollment.objects.get()
        self.link.verified_pin = self.link.user_id
        self.link.verified_uid = self.link.uid
        self.link.verified_name = str(self.link.employee)
        self.link.save()
        cipher = template_key()[0]
        for slot, name in enumerate(["left_thumb", "right_index"]):
            save_sample(self.link, slot, name, self.first.slots[81, slot], cipher, False, "source", 10, False)

    def command(self, *args):
        out = StringIO()
        call_command("revalidate_fingerprints", *args, stdout=out)
        self.assertNotIn("synthetic", out.getvalue())
        return out.getvalue()

    def test_preview_then_backed_up_apply_preserves_bytes_and_is_idempotent(self):
        original = dict(FingerprintTemplate.objects.values_list("pk", "ciphertext"))
        with patch("attendance.management.commands.revalidate_fingerprints.backup_database",
                   return_value="checked.sqlite3") as backup, patch.object(
                self.first, "get_templates", wraps=self.first.get_templates) as bulk:
            self.assertIn("Eligible corrections: 2", self.command("--dry-run"))
            self.assertEqual(bulk.call_count, 2)
            self.assertEqual(FingerprintTemplate.objects.filter(valid=None).count(), 2)
            backup.assert_not_called()
            self.assertIn("Revalidated: 2", self.command("--apply"))
            self.assertIn("Eligible corrections: 0", self.command("--apply"))
            backup.assert_called_once()
        self.assertEqual(dict(FingerprintTemplate.objects.values_list("pk", "ciphertext")), original)
        self.assertEqual(evidence.counts(recovery.records())[evidence.READY], 2)
        self.assertFalse(self.first.registrations or self.first.uploads or self.first.removals)

    def test_missing_backup_aborts_and_stale_proof_is_rejected(self):
        with patch("attendance.management.commands.revalidate_fingerprints.backup_database", side_effect=OSError):
            with self.assertRaises(CommandError):
                self.command("--apply")
        report = recovery.preview(recovery.records())
        DeviceEnrollment.objects.update(verified_name="Changed")
        with self.assertRaises(Conflict):
            recovery.apply_verified(report)
        self.assertEqual(FingerprintTemplate.objects.filter(valid=None).count(), 2)

    def test_mixed_only_selected_native_records_eligible(self):
        self.first.people[100] = User(100, "Unselected", 0, "", "", "222")
        def read(uid, slot):
            self.assertEqual(uid, 81)
            return Finger(uid, slot, 1, self.first.slots[uid, slot])
        with patch.object(self.first, "get_templates", side_effect=AssertionError) as bulk:
            with patch.object(self.first, "get_user_template", create=True, side_effect=read):
                self.assertIn("no device validity flag", self.command())
            with patch.object(self.first, "get_user_template_record", create=True,
                              side_effect=lambda uid, slot: read(uid, slot).repack()) as one:
                self.assertIn("Eligible corrections: 2", self.command())
                self.assertEqual(one.call_count, 4)
            bulk.assert_not_called()

    def test_invalid_truncated_duplicate_and_changed_source_are_not_promoted(self):
        self.first.extra_fingers = [Finger(81, 0, 1, self.first.slots[81, 0])]
        self.assertIn("Duplicate fingerprint slot", self.command())
        self.first.extra_fingers = []
        self.first.slots[81, 1] = b"changed"
        self.assertIn("Original retained", self.command())
        self.first.version = 77
        self.assertIn("Unsupported or changed", self.command())
        self.first.version = 10
        self.first.serial = "other"
        self.assertIn("serial changed", self.command())
        self.first.serial = "source"
        self.first.people[81].user_id = "changed"
        self.assertIn("Eligible corrections: 0", self.command())
        self.assertFalse(FingerprintTemplate.objects.filter(valid=True).exists())

    def test_different_reads_and_encrypted_tampering(self):
        original = self.first.get_templates()
        with patch.object(self.first, "get_templates", side_effect=[original, [
                Finger(81, 0, 1, b"changed"), original[1]]]):
            self.assertIn("Source readback differed", self.command())
        FingerprintTemplate.objects.filter(slot=1).update(ciphertext=b"tampered")
        self.assertIn("AES-GCM authentication failed", self.command())
        FingerprintTemplate.objects.filter(slot=0).update(valid=False)
        self.assertEqual(evidence.counts(recovery.records())[evidence.INVALID], 1)

    def test_offline_retry_once_per_device(self):
        self.first.offline = True
        with patch("attendance.fingerprint_recovery.sleep") as retry:
            self.assertIn("Source offline", self.command("--dry-run"))
            retry.assert_called_once()
        self.assertFalse(self.first.registrations or self.first.uploads)

    def test_pyzk_preserves_trailing_zeroes_and_rejects_truncation(self):
        conn = object.__new__(ZK)
        conn._ZK__send_command = lambda *args: None
        data = b"12345678" + (32).to_bytes(2, "big") + bytes(22)
        conn._ZK__recieve_chunk = lambda: data + b"\0"
        record, proof = evidence.read_slot(conn, 81, 1)
        self.assertFalse(proof)
        self.assertEqual(len(record.template), 32)
        conn._ZK__recieve_chunk = lambda: data[:-1]
        with self.assertRaises(ValueError):
            evidence.read_slot(conn, 81, 1)
        self.assertTrue(evidence.problem(data[:-1], 10, native=True))
        self.assertTrue(evidence.problem(data, 11, native=True))

    def test_invalid_flag_isolated_from_other_slot(self):
        proof = self.first.get_templates()
        proof[0].valid = 0
        with patch.object(self.first, "get_templates", return_value=proof):
            report = self.command()
        self.assertIn("Device marked slot invalid", report)
        self.assertIn("Eligible corrections: 1", report)

    def test_buffered_tcp_skips_unselected_users_and_slots_and_checks_framing(self):
        records = [Finger(99, 1, 1, b"private"), Finger(81, 0, 1, b"other-slot"),
                   Finger(81, 1, 1, b"selected"), Finger(81, 2, 0, b"invalid")]
        payload = b"".join(row.repack() for row in records)
        buffer = pack("<I", len(payload)) + payload
        conn = object.__new__(ZK)
        conn.tcp, conn.fingers = True, len(records)
        conn._ZK__tcp_length = 21
        conn._ZK__send_command = lambda *args: dict(code=const.CMD_ACK_OK)
        header = b"\0" + pack("<I", len(buffer)) + bytes(8)
        class Socket:
            recv = BytesIO(header).read
        conn._ZK__sock = Socket()
        requests = []
        def read(offset, size):
            requests.append((offset, size))
            return buffer[offset:offset+size]
        conn._ZK__read_chunk = read
        conn.free_data = lambda: None
        result = list(evidence.selected_records(conn, {81:{1,2}}, lambda: True))
        self.assertEqual([(r.uid,r.fid,r.valid) for r in result], [(81,1,1),(81,2,0)])
        self.assertEqual(requests, [(0,4),(4,6),(17,6),(33,6),(39,8),(47,6)])
        conn._ZK__sock.recv = BytesIO(header).read
        buffer = buffer[:-1]
        conn.fingers = 3
        with self.assertRaises(evidence.RangeError):
            list(evidence.selected_records(conn, {81:{1,2}}, lambda: True))

    def test_global_inventory_includes_inherited_and_custom(self):
        response = self.client.get(reverse("admin:attendance_globalfingerslotconfiguration_changelist"))
        self.assertEqual(len(response.context["inventory"]), 2)
        for device in [self.source, self.target]:
            self.assertContains(response, device.ip)
        self.assertContains(response, "Verification Required", count=2)

    def test_selective_verification_reads_indexed_owner_and_never_reads_moved_payload(self):
        records = [Finger(99, 0, 1, b"private"), Finger(81, 1, 1, b"selected")]
        conn = object.__new__(ZK)
        conn.tcp, conn.fingers = True, len(records)
        conn.free_data = lambda: None
        calls = []

        def load_buffer():
            payload = b"".join(record.repack() for record in records)
            buffer = pack("<I", len(payload)) + payload
            conn._ZK__tcp_length = 21
            stream = BytesIO(b"\0" + pack("<I", len(buffer)) + bytes(8))
            class Socket:
                recv = stream.read
            conn._ZK__sock = Socket()
            def send(command, arguments, size):
                if command == 1503:
                    return {"code": const.CMD_ACK_OK}
                from struct import unpack
                offset, length = unpack("<ii", arguments)
                calls.append((offset,length))
                conn._ZK__data = buffer[offset:offset+length]
                conn._ZK__tcp_length = length + 8
                return {"code": const.CMD_DATA}
            conn._ZK__send_command = send
            calls.clear()

        load_buffer()
        index = {}
        advance = lambda *_: True
        first = list(evidence.selected_records(conn, {81: {1}}, lambda: True, index=index, advance=advance))
        self.assertEqual([r.template for r in first], [b"selected"])
        self.assertEqual(calls, [(0, 4), (4, 6), (17, 6), (23, 8)])
        load_buffer()
        self.assertEqual([r.template for r in evidence.selected_records(
            conn, {81: {1}}, lambda: True, expected=index, advance=advance)], [b"selected"])
        self.assertEqual(calls, [(0, 4), (17, 6), (23, 8)])
        records[1] = Finger(25, 1, 1, b"unwanted")
        load_buffer()
        with self.assertRaisesRegex(evidence.RangeError, "moved or changed"):
            list(evidence.selected_records(conn, {81: {1}}, lambda: True, expected=index, advance=advance))
        self.assertEqual(calls, [(0, 4), (17, 6)])
        load_buffer()
        with self.assertRaises(InterruptedError):
            list(evidence.selected_records(conn, {81: {1}}, lambda: True,
                                           advance=lambda *_: False))
        self.assertEqual(calls, [(0, 4)])
