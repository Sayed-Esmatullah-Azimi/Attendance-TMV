# AttendFlow daily operations and Windows setup

## For HR staff

1. In Employees, choose Add Employee. Choose a department. For a shared department, choose a branch if the tree did not supply one. Enter User ID and name, and keep User for normal attendance. Supervisor grants device administration and requires authorization.
2. The form selects all eligible branch devices by default. Normal Save with registration permissions requests registration after commit. Save and enroll fingerprint targets the chosen scanner and keeps other devices assigned locally. If an authorized registration is offline, the worker retries it.
3. Choose Save and enroll fingerprint, or open Employee details and choose Enroll fingerprint beside the assigned device. Choose a finger, select Start and follow the scanner prompts. Wait for a verified save. For multiple devices the scanner choice identifies where the employee will scan.
4. For transfers, select source, destination, employees, and Copy or Move. Select Transfer employees. Review the names in the confirmation and keep the page open until completion. Copy leaves the original intact. Move removes the source registration only after destination verification and local persistence.
5. Sync Now checks all eligible assignments. Advanced details contains technical identifiers, assignment corrections, fingerprint slots and history. If an ID already belongs to someone on the device, verify ownership before linking. Do not create a second registration.

## Local assignments and registration

Assigned means the employee belongs to the device locally. Pending Registration means a registration record exists without a matching verified PIN and UID. Verified reflects saved identifiers from a previous readback. Check the connection separately for current availability.

CMS imports, migrations and organization changes only reconcile local memberships. They never queue registrations. Existing terminal links remain intact across branch changes. Archived Move sources and explicit removals stay out of automatic assignment. Resigned and Terminated employees receive no new memberships. A shared department has no fixed branch. Resolve any conflicting fixed department before assignment.

Superusers can use Employee details → Manage exception to exclude an automatic membership. In Administration → Branch assignments, filter by excluded to restore one. Use the separate registration workflow to verify an existing physical user. Never identify a user by name alone.

## One-time administrator setup

Migration 0020_branch_assignments creates the local membership table and fills eligible pairs once. No new package is needed. After deployment, reload the web and worker processes when active operations have finished. Do not start a second worker alongside an old one.

Use Windows CMD under the same Windows account that runs AttendFlow. For an older installation back up SQLite and the existing fingerprint key first. See [the backup command](TERMINAL_ROLES.md#deployment-in-windows-cmd). Run each command separately and stop on error.

```bat
cd /d "C:\Users\Legion\Desktop\attendance-app TMF - Wifi\New Attendance\attendance-app"
set "PYTHONPATH=%CD%\attendance-mgmt\Lib\site-packages"
cd attendance_mgmt
py -3.12 -B manage.py check
py -3.12 -B manage.py migrate --plan
py -3.12 -B manage.py migrate
py -3.12 -B manage.py check_fingerprint_config
schtasks /Query /TN "AttendFlow Role Synchronization"
```

Only if the task is missing or the installation moved, register it from the same directory.

```bat
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\install-role-sync.ps1
```

If the task is Ready and the old worker has stopped, start it once. If it is Running, skip the first command. Start Django through the existing deployment method or use the local development command below.

```bat
schtasks /Run /TN "AttendFlow Role Synchronization"
py -3.12 -B manage.py runserver 127.0.0.1:8000
```

The scheduled role worker starts at sign-in for the installing account. It does not start Django itself. Keep that account signed in for background operation. Check Administration → Role synchronization for Running and a recent heartbeat. Automatic sync, both directions and retry default to on, with a 60-second interval.

In Administration → Assign devices to branches, choose the actual branch for each unassigned terminal used for new registrations and save the list. Never infer a branch from an IP address. Verify each K50's configured finger mapping and remote enrollment capability once. Existing mappings and encryption keys are reused. A confirmed key check proves local decryption only. Never replace the key when saved templates exist.

HR staff need employee view and add or change permissions, assignment view and add permissions and fingerprint enrollment permission for automatic registration. Grant the relevant branch and department view permissions for those screens. Device role changes additionally require role management, role synchronization and authorized device access. Supervisor changes require assign_supervisor. The existing transfer, account and last-administrator safeguards still apply.

## Hardware and security limits

The installed pyzk writer supports 0 and 14. Existing Invalid, Manager and Enroller records keep their original roles unless an authorized operator explicitly changes them. A verified downgrade from 14 to 0 can update an eligible unlinked profile to User. Physical elevation requires approval or existing explicitly authorized trust. A physical role cannot grant Django privileges. K50 firmware can require manual sensor enrollment. The application never guesses slot numbers or overwrites an unverified identity. A disconnected device can delay the immediate save response. If a write was interrupted and its outcome is unknown, review the existing terminal record before retrying.

## Verification

146 tests ran against isolated SQLite with simulated terminals. 142 passed and four optional Playwright tests were skipped. Separate Chrome checks covered responsive layouts, single-device selection, fingerprint feedback, and Copy and Move confirmations with simulated responses. Physical hardware and the next Windows sign-in remain to be verified.
