"""Validate and import the workbook for the server-resolved Department tree selection."""
from collections import Counter
from io import BytesIO
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.files.uploadhandler import MemoryFileUploadHandler
from django.db import OperationalError, transaction
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET, require_POST

from . import roles
from .branch_assignments import reconcile
from .fingerprint_device import DeviceBusy, exclusive_device
from .fingerprint_service import pin_key
from .management_views import management_access
from .models import Branch, CMSImportBaseline, Department, DeviceEnrollment, Employee, TerminalProfile
from .role_access import scoped_employees
from .terminal_provisioning import open_credentials, seal

HEADERS = ("User ID", "Employee Name", "User Role", "Verification Mode", "Card Number", "Password")
IMPORT_ROLES = tuple((value, label) for value, label in roles.Role.choices
                     if value in (roles.Role.USER, roles.Role.SUPERVISOR))
SALT = "attendance.department-employee-excel"
MAX_ROWS = 10000
MAX_UPLOAD = 5 * 1024 * 1024
access = management_access("view_department", "view_employee", "add_employee")


def destination(request, department_pk, branch_pk):
    department = get_object_or_404(Department, pk=department_pk)
    branch = get_object_or_404(Branch, pk=branch_pk)
    if department.branch_id not in (None, branch.pk):
        raise PermissionDenied
    unit = getattr(request, "terminal_unit", None)
    if unit and (unit.branch_id, unit.department_id) != (branch.pk, department.pk):
        raise PermissionDenied
    return department, branch


def build_instructions(workbook):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.page import PageMargins
    from openpyxl.worksheet.properties import PageSetupProperties

    guide = workbook.create_sheet("راهنما")
    guide.sheet_view.rightToLeft = True
    guide.sheet_view.showGridLines = False
    for column, width in zip("ABCDEF", (23, 37, 21, 23, 22, 23)):
        guide.column_dimensions[column].width = width
    border = Border(bottom=Side(style="thin", color="CEE0F0"))

    def cell(row, column, value, *, end=None, fill="EDF5FC", color="173654",
             bold=False, size=10, ltr=False):
        if end:
            guide.merge_cells(start_row=row, start_column=column, end_row=row, end_column=end)
        item = guide.cell(row, column, value)
        item.font = Font(name="Tahoma", size=size, bold=bold, color=color)
        item.fill = PatternFill("solid", fgColor=fill)
        item.alignment = Alignment(horizontal="right", vertical="center", wrap_text=True,
                                   readingOrder=1 if ltr else 2, indent=1)
        item.border = border
        return item

    def band(row, title, *, main=False, column=1, end=6):
        cell(row, column, title, end=end, fill="123D6A" if main else "246196", color="FFFFFF",
             bold=True, size=16 if main else 11)
        guide.row_dimensions[row].height = 29 if main else 20

    band(1, "راهنمای وارد کردن معلومات کارمندان", main=True)
    band(2, "۱. راهنمای ستون‌های فایل اکسل")
    cell(3, 1, "نام ستون", fill="3975A7", color="FFFFFF", bold=True)
    cell(3, 2, "توضیحات", end=5, fill="3975A7", color="FFFFFF", bold=True)
    cell(3, 6, "ضروری / اختیاری", fill="3975A7", color="FFFFFF", bold=True)
    descriptions = (
        "شماره شناسایی کارمند در دستگاه حاضری است. این مقدار ضروری بوده و نباید تکراری باشد.",
        "نام کامل کارمند را وارد کنید. این ستون ضروری است.",
        "صلاحیت کارمند را از لیست کشویی انتخاب کنید. User یعنی کارمند عادی. Supervisor یعنی مدیر دستگاه و نیازمند صلاحیت مدیریتی است.",
        "روش موردنظر برای ثبت حاضری را از لیست کشویی انتخاب کنید. Fingerprint یعنی اثر انگشت، Card یعنی کارت حاضری و Password یعنی رمز عبور.",
        "شماره کارت حاضری کارمند را در صورت موجودیت وارد کنید. صفرهای ابتدای شماره کارت باید حفظ شوند.",
        "رمز عبور دستگاه حاضری را در صورت ضرورت وارد کنید. این ستون اختیاری است و مربوط به رمز ورود کارمند در دستگاه حاضری می‌باشد.",
    )
    for row, (name, description) in enumerate(zip(HEADERS, descriptions), 4):
        required = row < 6
        fill = "EDF5FC" if row % 2 == 0 else "F7FBFF"
        cell(row, 1, name, fill=fill, ltr=True)
        cell(row, 2, description, end=5, fill=fill)
        cell(row, 6, "ضروری" if required else "اختیاری", bold=True,
             fill="DDF1E3" if required else "E9EDF2", color="185C35" if required else "465468")
        guide.row_dimensions[row].height = 26 if row in (6, 7, 9) else 19

    band(10, "۲. چگونگی ثبت اثر انگشت")
    cell(11, 1, "اثر انگشت از طریق فایل اکسل قابل ثبت نیست. پس از وارد کردن کارمندان از یکی از روش‌های زیر استفاده کنید.", end=6)
    guide.row_dimensions[11].height = 18
    band(12, "روش اول: ثبت اثر انگشت جدید", end=3)
    band(12, "روش دوم: دریافت اثر انگشت از دستگاه قبلی", column=4)
    enroll = (
        "۱. وارد بخش Employees شوید.",
        "۲. کارمند موردنظر را انتخاب کنید.",
        "۳. روی Edit Employee کلیک کنید.",
        "۴. دستگاه موردنظر را انتخاب کنید.",
        "۵. روی Save and Enroll Fingerprint کلیک کنید.",
        "۶. انگشت موردنظر را انتخاب کنید.",
        "۷. روی Start کلیک کنید.",
        "۸. مطابق دستور دستگاه، انگشت کارمند را روی حسگر قرار دهید.",
    )
    download = (
        "۱. وارد بخش Devices شوید.",
        "۲. روی Download Employees دستگاه موردنظر کلیک کنید.",
        "۳. دیپارتمنت و کارمندان موردنظر را انتخاب کنید.",
        "۴. گزینه Include Fingerprints را فعال کنید.",
        "۵. روی Download کلیک کنید.",
    )
    for row, step in enumerate(enroll, 13):
        fill = "EDF5FC" if row % 2 == 0 else "F7FBFF"
        cell(row, 1, step, end=3, fill=fill)
        if row - 13 < len(download):
            cell(row, 4, download[row - 13], end=6, fill=fill)
        guide.row_dimensions[row].height = 15
    band(21, "روش سوم: انتقال اثر انگشت ذخیره‌شده")
    cell(22, 1, "در صورت موجود بودن اثر انگشت معتبر و سازگار در دیتابیس، از بخش Employee Transfer و گزینه Department to Device استفاده کنید.", end=6)
    guide.row_dimensions[22].height = 20
    band(23, "۳. نکات مهم")
    important = (
        "فقط ستون‌های User ID و Employee Name ضروری هستند.",
        "عنوان و ترتیب ستون‌ها را تغییر ندهید.",
        "معلومات را از ردیف دوم شیت Employees وارد کنید.",
        "شعبه و دیپارتمنت به‌صورت خودکار از سیستم تعیین می‌شوند.",
        "انتخاب روش حاضری به‌تنهایی به معنای ثبت آن روش نیست.",
        "شماره کارت و رمز عبور اختیاری هستند.",
        "رمز عبور واقعی کارمندان را در فایل‌های اشتراکی و غیرمحافظت‌شده نگهداری نکنید.",
        "در صورت امکان از رمزهای موقت استفاده کنید.",
        "فایل حاوی رمزهای عبور را پس از واردکردن موفقانه و مطابق پالیسی امنیتی اداره حذف کنید.",
        "هنگام کاپی معلومات از Paste Values استفاده کنید.",
        "کارمندان پس از Import در دیتابیس محلی ذخیره می‌شوند.",
        "برای ثبت کارمندان روی دستگاه از Department to Device استفاده کنید.",
    )
    for index, instruction in enumerate(important):
        row = 24 + index % 6
        cell(row, 1 if index < 6 else 4, instruction, end=3 if index < 6 else 6,
             fill="EDF5FC" if row % 2 == 0 else "F7FBFF")
        guide.row_dimensions[row].height = 24 if row in (24, 26) else 17
    band(30, "رکوردهای نمونه برای راهنمایی. رمز نمونه موقت و ساختگی است")
    for index, title in enumerate(("شماره کارمند", "نام کارمند", "صلاحیت کارمند", "روش احراز هویت", "شماره کارت", "رمز نمونه"), 1):
        cell(31, index, title, fill="3975A7", color="FFFFFF", bold=True)
    examples = (
        ("00041", "احمد رحیمی", "User", "Fingerprint", "", ""),
        ("00042", "مریم نوری", "User", "Card", "00012345", ""),
        ("00043", "فاطمه احمدی", "User", "Password", "", "0042"),
    )
    for row, example in enumerate(examples, 32):
        for column, value in enumerate(example, 1):
            item = cell(row, column, value, ltr=column != 2)
            if column in (1, 5, 6):
                item.number_format = "@"

    guide.print_area = "A1:F34"
    guide.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    guide.page_setup.paperSize = guide.PAPERSIZE_A4
    guide.page_setup.orientation = guide.ORIENTATION_LANDSCAPE
    guide.page_setup.fitToWidth = guide.page_setup.fitToHeight = 1
    guide.page_margins = PageMargins(left=.25, right=.25, top=.25, bottom=.25, header=0, footer=0)


def build_template():
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Employees"
    sheet.append(HEADERS)
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = "A2"
    for index, width in enumerate((19, 35, 20, 23, 21, 22), 1):
        letter = get_column_letter(index)
        sheet.column_dimensions[letter].width = width
        if index in (1, 5, 6):
            sheet.column_dimensions[letter].number_format = "@"
        item = sheet.cell(1, index)
        item.fill = PatternFill("solid", fgColor="123D6A" if index in (1, 2) else "246196")
        item.font = Font(name="Helvetica Neue", size=10, bold=True, color="FFFFFF")
    sheet.row_dimensions[1].height = 21
    for number in range(2, 202):
        for index in range(1, len(HEADERS) + 1):
            cell = sheet.cell(number, index)
            cell.font = Font(name="Helvetica Neue", size=10, color="233B50")
            cell.border = Border(bottom=Side(style="thin", color="DCE7F1"))
            if number % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="EDF5FC")
            if index in (1, 5, 6):
                cell.number_format = "@"
    for column, options in (("C", IMPORT_ROLES), ("D", TerminalProfile.Verification.choices)):
        dropdown = DataValidation(type="list", formula1='"' + ",".join(str(label) for _, label in options) + '"',
                                  allow_blank=True, showDropDown=False, showErrorMessage=True, errorStyle="stop",
                                  errorTitle="Choose a listed value",
                                  error="Select a value from the dropdown or leave it blank.")
        sheet.add_data_validation(dropdown)
        dropdown.add(f"{column}2:{column}{MAX_ROWS + 1}")
    for cell in ("A1", "B1"):
        sheet[cell].comment = Comment("Required for import", "AttendFlow")
    build_instructions(workbook)
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


class WorkbookError(ValueError):
    pass


@sensitive_variables()
def load_rows(content):
    from defusedxml.common import DefusedXmlException
    from openpyxl import load_workbook
    from openpyxl.cell.read_only import EMPTY_CELL
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            if len(members) > 256 or sum(item.file_size for item in members) > 35 * 1024 * 1024:
                raise WorkbookError("The expanded workbook is too large.")
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if "Employees" not in workbook.sheetnames:
                raise WorkbookError("The workbook needs an Employees sheet. Use the Excel template.")
            sheet = workbook["Employees"]
            if (sheet.max_row or 0) > MAX_ROWS + 1 or (sheet.max_column or 0) > 32:
                raise WorkbookError(f"Use at most {MAX_ROWS:,} employee rows and only the template columns.")
            sheet.reset_dimensions()
            rows = sheet.iter_rows(max_col=32)
            header = next(rows, ())
            labels = {index: str(cell.value or "").strip().casefold() for index, cell in enumerate(header)
                      if str(cell.value or "").strip()}
            valid = {heading.casefold() for heading in HEADERS}
            if (set(labels.values()) - valid or not {"user id", "employee name"} <= set(labels.values())
                    or len(labels) != len(set(labels.values()))):
                raise WorkbookError("Include User ID and Employee Name and use only the optional headers in the template.")
            positions = {label: index for index, label in labels.items()}
            template_order = [positions.get(heading.casefold()) for heading in HEADERS]
            result = []
            for number, cells in enumerate(rows, 2):
                if number > MAX_ROWS + 1:
                    raise WorkbookError(f"Use at most {MAX_ROWS:,} employee rows.")
                if not any(cell.value is not None and str(cell.value).strip() for cell in cells):
                    continue
                result.append((number, [cells[index] if index is not None else EMPTY_CELL for index in template_order],
                               any(cell.value is not None for index, cell in enumerate(cells) if index not in labels)))
            if not result:
                raise WorkbookError("The Employees sheet has no records.")
            return result
        finally:
            workbook.close()
    except WorkbookError:
        raise
    except (BadZipFile, InvalidFileException, DefusedXmlException, ParseError, KeyError, TypeError, ValueError, OSError):
        raise WorkbookError("Unable to read this Excel workbook. Save it as .xlsx and try again.") from None


def identifier(cell):
    number = cell.value
    if isinstance(number, str):
        return number.strip()
    if type(number) in (int, float) and 0 <= number < 10**15 and int(number) == number:
        digits = str(int(number))
        fmt = cell.number_format or ""
        return digits.zfill(min(len(fmt), 64)) if fmt and set(fmt) == {"0"} else digits
    return ""


def choices(items):
    return {str(value).casefold(): value for value, _ in items} | {str(label).casefold(): value for value, label in items}


@sensitive_variables()
def validate(rows, user):
    role_options = choices(IMPORT_ROLES)
    mode_options = choices(TerminalProfile.Verification.choices)
    used_pins = {pin_key(pin) for pin in TerminalProfile.objects.values_list("user_id", flat=True) if pin}
    used_pins.update(pin_key(pin) for pin in DeviceEnrollment.all_objects.exclude(user_id=None)
                     .values_list("user_id", flat=True) if pin)
    used_pins.update(str(pk) for pk in CMSImportBaseline.objects.filter(table="employees",
                     record_id__in=Employee.objects.values("pk")).values_list("record_id", flat=True))
    has_cards = any(cells[4].value is not None and str(cells[4].value).strip() for _, cells, _ in rows)
    used_cards = ({str(int(card)) for card in TerminalProfile.objects.exclude(card_number="")
                  .values_list("card_number", flat=True) if card.isascii() and card.isdecimal()} if has_cards else set())
    # Compare the keyed identifiers of downloaded cards without opening archives.
    from .download_credentials import card_identifier
    from .fingerprint_service import EnrollmentProblem, template_key
    from .models import TerminalArchive, TerminalProvisioning
    tokens = (set(TerminalArchive.objects.filter(manifest__card_token__isnull=False)
                  .values_list("manifest__card_token", flat=True)) if has_cards else set())
    if has_cards:
        tokens.update(TerminalProvisioning.objects.exclude(card_token=None).values_list("card_token", flat=True))
    material = None
    if has_cards or any(cells[5].value not in (None, "") for _, cells, _ in rows):
        try:
            material = template_key()
        except EnrollmentProblem:
            pass
    allow_password = user.is_staff and user.has_perm("attendance.change_device")
    pins, cards = set(), set()
    ready, issues = [], []
    for number, cells, extra_columns in rows:
        pin = identifier(cells[0])
        key = pin_key(pin)
        name, role_text, mode_text = (str(cell.value).strip() if cell.value is not None else "" for cell in cells[1:4])
        card = identifier(cells[4])
        password = identifier(cells[5])
        has_password = cells[5].value not in (None, "")
        role = role_options.get(role_text.casefold()) if role_text else roles.Role.USER
        mode = mode_options.get(mode_text.casefold()) if mode_text else ""
        error = ""
        duplicate = False
        if extra_columns or any(cell.data_type in ("f", "e") for cell in cells):
            error = "Use values only and the six template columns."
        elif not pin or not pin.isascii() or not pin.isprintable() or any(char.isspace() for char in pin) or len(pin) > 24:
            error = "Enter a valid User ID up to 24 characters. Use text for long identifiers."
        elif key in used_pins or key in pins:
            error, duplicate = "User ID already exists or is repeated in this workbook.", True
        elif not isinstance(cells[1].value, str) or not name or any(len(part) > 100 for part in name.split(maxsplit=1)):
            error = "Enter an employee name. Each name field allows up to 100 characters."
        elif role is None:
            error = "Choose User or Supervisor for User Role."
        elif not roles.can_change(user, roles.Role.USER, role):
            error = "You do not have permission to assign the Supervisor role."
        elif mode is None:
            error = "Choose a supported Verification Mode."
        elif has_password and not allow_password:
            error = "You do not have permission to import a terminal password."
        elif has_password and (not password.isascii() or not password.isdecimal() or not 1 <= len(password) <= 8):
            error = "A terminal password must contain 1 to 8 digits."
        elif (card or has_password) and not material:
            error = "Secure credential storage is unavailable. No credential was imported."
        elif cells[4].value is not None and str(cells[4].value).strip() and (
                not card or not card.isascii() or not card.isdecimal() or len(card) > 64 or not 0 < int(card) < 2**32):
            error = "Enter a supported numeric Card Number."
        elif card:
            number_key = str(int(card))
            if number_key in used_cards or number_key in cards:
                error = "Card Number is already assigned or repeated in this workbook."
            elif card_identifier(material[1], int(card)) in tokens:
                error = "Card Number is already assigned."
        if error:
            issues.append({"row": number, "message": error, "kind": "duplicate" if duplicate else "failed"})
            continue
        pins.add(key)
        if card:
            cards.add(str(int(card)))
        parts = name.split(maxsplit=1)
        ready.append(dict(first=parts[0], last=parts[1] if len(parts) > 1 else "",
                          role=role, mode=mode, card=card, password=password, pin=pin))
    tally = Counter(row["kind"] for row in issues)
    return ready, material, dict(total=len(rows), ready=len(ready), duplicates=tally["duplicate"],
                       failed=tally["failed"], issues=issues)


@sensitive_variables()
def create(ready, branch, department, material):
    from .models import TerminalProvisioning
    now = timezone.now()
    employees = Employee.objects.bulk_create([
        Employee(first_name=row["first"], last_name=row["last"],
                 branch=branch, department=department, created_at=now, updated_at=now)
        for row in ready
    ])
    profiles = TerminalProfile.objects.bulk_create([
        TerminalProfile(employee=employee, user_id=row["pin"], role=row["role"],
                        verification_mode=row["mode"])
        for employee, row in zip(employees, ready)
    ])
    credentials = [seal(profile, row["card"], row["password"], material)
                   for profile, row in zip(profiles, ready) if row["card"] or row["password"]]
    TerminalProvisioning.objects.bulk_create(credentials)
    expected = {profile.pk: [row["card"], row["password"]]
                for profile, row in zip(profiles, ready) if row["card"] or row["password"]}
    for credential in TerminalProvisioning.objects.filter(profile_id__in=expected).select_related("profile"):
        if open_credentials(credential, credential.profile, material) != expected.pop(credential.profile_id):
            raise RuntimeError("Terminal credential readback failed.")
    if expected:
        raise RuntimeError("Terminal credential readback incomplete.")
    if employees:
        reconcile(employee_ids=[employee.pk for employee in employees])
    return len(employees)


@access
@require_GET
def template(request, department_pk, branch_pk):
    destination(request, department_pk, branch_pk)
    return FileResponse(build_template(), as_attachment=True, filename="Employee_Import_Template.xlsx")


class WorkbookUploadHandler(MemoryFileUploadHandler):
    def handle_raw_input(self, input_data, META, content_length, boundary, encoding=None):
        self.activated = True


@csrf_exempt
@access
@require_POST
def import_employees(request, department_pk, branch_pk):
    # Configure the per-view handler before CSRF parses the multipart body.
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if not 0 < length <= MAX_UPLOAD + 65536:
        return JsonResponse({"error": "Choose an .xlsx workbook of up to 5 MB."}, status=400)
    request.upload_handlers = [WorkbookUploadHandler(request)]
    return protected_import(request, department_pk, branch_pk)


@csrf_protect
@sensitive_variables()
def protected_import(request, department_pk, branch_pk):
    department, branch = destination(request, department_pk, branch_pk)
    upload = request.FILES.get("workbook")
    action = request.POST.get("action")
    if not upload or not upload.name.lower().endswith(".xlsx") or upload.size > MAX_UPLOAD:
        return JsonResponse({"error": "Choose an .xlsx workbook of up to 5 MB."}, status=400)
    if action not in ("preview", "import"):
        return JsonResponse({"error": "Invalid import action."}, status=400)
    content = upload.read()
    stamp = [request.user.pk, department.pk, branch.pk, department.branch_id,
             salted_hmac(SALT, content, algorithm="sha256").hexdigest()]
    try:
        rows = load_rows(content)
        if action == "preview":
            ready, _, summary = validate(rows, request.user)
            sample = [{"pin": row["pin"], "name": " ".join(filter(None, (row["first"], row["last"])))}
                      for row in ready[:12]]
            return JsonResponse(dict(summary, sample=sample, token=signing.dumps(stamp, salt=SALT)))
        if signing.loads(request.POST.get("token", ""), salt=SALT, max_age=1800) != stamp:
            raise signing.BadSignature
        with exclusive_device("employee-excel-import"), transaction.atomic():
            department, branch = destination(request, department_pk, branch_pk)
            if stamp[3] != department.branch_id:
                raise signing.BadSignature
            ready, material, summary = validate(rows, request.user)
            imported = create(ready, branch, department, material)
    except WorkbookError as error:
        return JsonResponse({"error": str(error)}, status=400)
    except signing.BadSignature:
        return JsonResponse({"error": "Preview the selected file again before importing."}, status=409)
    except (DeviceBusy, OperationalError):
        return JsonResponse({"error": "The database is busy. Try the import again."}, status=409)
    except Exception:
        return JsonResponse({"error": "The workbook could not be imported safely."}, status=500)
    finally:
        upload.close()
    people = list(scoped_employees(request.user, Employee.objects.filter(branch=branch, department=department))
                  .only("first_name", "last_name").order_by("first_name", "last_name", "pk"))
    return JsonResponse(dict(summary, imported=imported, department=str(department), count=len(people),
                             employees=render_to_string("management/tree_employees.html", {"people": people})))
