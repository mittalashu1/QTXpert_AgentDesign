from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from openpyxl import Workbook

from app.api.routes.autopilot import _matches_mobile_archive, _validate_requested_target
from app.services.autopilot_repository_selection import file_initial_inputs


@pytest.mark.parametrize(("entry", "platform"), [
    ("AndroidManifest.xml", "android"),
    ("Payload/Fixture.app/Info.plist", "ios"),
])
def test_build_selection_validates_the_archive_and_the_selected_platform(entry, platform):
    content = BytesIO()
    with ZipFile(content, "w") as archive:
        archive.writestr(entry, "test manifest")
    other_platform = "ios" if platform == "android" else "android"
    assert _matches_mobile_archive(content, platform)
    assert not _matches_mobile_archive(content, other_platform)
    _validate_requested_target(platform, platform)
    with pytest.raises(HTTPException) as exc:
        _validate_requested_target(platform, other_platform)
    assert exc.value.status_code == 400
    assert ("APK" if platform == "android" else "IPA") in exc.value.detail


def test_selected_csv_keeps_reference_values_as_text_and_rejects_credentials():
    fields = file_initial_inputs(b"Field,Value\nBill reference,00012345\n", "csv")
    assert [(field.label, field.value) for field in fields] == [("Bill reference", "00012345")]
    with pytest.raises(ValueError, match="saved sign-in"):
        file_initial_inputs(b"Field,Value\nPassword,synthetic-only\n", "csv")


def test_selected_excel_rejects_worksheet_formulas():
    book = Workbook()
    book.active.append(["Field", "Value"])
    book.active.append(["Amount", "=10+1"])
    content = BytesIO()
    book.save(content)
    with pytest.raises(ValueError, match="plain values"):
        file_initial_inputs(content.getvalue(), "xlsx")
