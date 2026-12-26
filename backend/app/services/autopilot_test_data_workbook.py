"""Bulk editing of missing non-secret fixture and expected-outcome references."""

from io import BytesIO
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException

from app.schemas.autopilot import (
    MAX_AUTOPILOT_INPUT_SUBMISSIONS,
    AutopilotFixtureEntry,
    AutopilotInputRequest,
    AutopilotInputSubmission,
    AutopilotSetupProfile,
)

MAX_WORKBOOK_BYTES = 512 * 1024
WORKSHEET = "Required Test Data"
HEADERS = ("Request key", "Required input", "Affected cases", "What to provide", "Value or reference")
NON_SECRET_CATEGORIES = {"test_data", "acceptance", "integration", "environment"}


def pending_fixture_requests(
    setup: AutopilotSetupProfile,
    test_ids: set[str] | None = None,
) -> dict[str, AutopilotInputRequest]:
    return {
        request.key: request
        for request in [*setup.input_requests, *setup.runtime_input_requests]
        if request.status == "pending"
        and not request.reference_present
        and not request.sensitive
        and not request.credential_bundle
        and request.input_hint not in {"username", "password", "otp"}
        and (request.category in NON_SECRET_CATEGORIES or request.key == "account_role")
        and (test_ids is None or not request.required_for or test_ids.intersection(request.required_for))
    }


def export_workbook(job_id: str, requests: dict[str, AutopilotInputRequest]) -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = WORKSHEET
    sheet.append(["Autopilot job", job_id, "Fill column E with test values or references. Leave other rows blank."])
    sheet.append(HEADERS)
    sheet.freeze_panes = "B3"
    for request in requests.values():
        sheet.append([
            request.key,
            request.field_label or request.label,
            len(request.required_for),
            request.question or request.reason,
            None,
        ])
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"
        sheet.cell(sheet.max_row, 5).number_format = "@"
    for column, width in zip("ABCDE", (36, 40, 18, 70, 42), strict=True):
        sheet.column_dimensions[column].width = width
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def import_workbook(content: bytes, job_id: str) -> list[AutopilotFixtureEntry]:
    if len(content) > MAX_WORKBOOK_BYTES:
        raise ValueError("The Test Data workbook exceeds 512 KB.")
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        with ZipFile(BytesIO(content)) as archive:
            files = archive.infolist()
            if len(files) > 150 or sum(item.file_size for item in files) > 4 * 1024 * 1024:
                raise ValueError("The Test Data workbook is too large.")
        book = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if book.sheetnames != [WORKSHEET]:
                raise ValueError("Use the Required Test Data worksheet downloaded for this run.")
            sheet = book[WORKSHEET]
            if sheet["A1"].value != "Autopilot job" or sheet["B1"].value != job_id:
                raise ValueError("This workbook belongs to a different Autopilot analysis.")
            header = next(sheet.iter_rows(min_row=2, max_row=2, max_col=5, values_only=True), ())
            if header != HEADERS:
                raise ValueError("The Test Data workbook headings have changed. Download a fresh copy.")
            entries = []
            for index, row in enumerate(sheet.iter_rows(min_row=3, max_col=5), start=3):
                if index > MAX_AUTOPILOT_INPUT_SUBMISSIONS + 2:
                    raise ValueError("The Test Data workbook contains too many rows.")
                if row[4].value is None or str(row[4].value).strip() == "":
                    continue
                if row[0].data_type == "f" or row[4].data_type == "f" or not isinstance(row[4].value, (str, int, float)):
                    raise ValueError(f"Enter plain text or numbers in row {index}.")
                key, value = str(row[0].value or ""), str(row[4].value)
                if not 1 <= len(key) <= 120 or len(value) > 4000:
                    raise ValueError(f"Check the request key and value length in row {index}.")
                entries.append(AutopilotFixtureEntry(key=key, value=value))
            return entries
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, DefusedXmlException, KeyError, OSError, TypeError, SyntaxError) as exc:
        raise ValueError("Upload a valid .xlsx workbook downloaded from Autopilot.") from exc


def fixture_submissions(
    entries: list[AutopilotFixtureEntry],
    requests: dict[str, AutopilotInputRequest],
) -> list[AutopilotInputSubmission]:
    submissions = []
    seen: set[str] = set()
    for entry in entries:
        value = entry.value.strip()
        if not value:
            continue
        if entry.key not in requests:
            raise ValueError("One or more filled rows no longer need input. Refresh Test Data.")
        if any(marker in value.casefold() for marker in ("password=", "passwd=", "token=", "secret=", "bearer ", "otp=")):
            raise ValueError("Use a fixture reference or test value. Enter credentials in the sign-in form.")
        if entry.key in seen:
            raise ValueError("Each Test Data request may be filled once per upload.")
        seen.add(entry.key)
        submissions.append(AutopilotInputSubmission(key=entry.key, value=value, save_for_reuse=True))
    if not submissions:
        raise ValueError("Enter at least one required value or reference.")
    return submissions
