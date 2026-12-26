"""Read explicitly selected project Test Data before a run starts."""

import asyncio
import csv
from datetime import datetime, timezone
from io import BytesIO, StringIO
import re
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from defusedxml.common import DefusedXmlException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.database.models.autopilot_input import AutopilotInputRecord
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.uploaded_asset import UploadedAsset
from app.schemas.autopilot import AutopilotInitialInput, AutopilotTestDataSelection
from app.services.autopilot_input_store import _stored_value_scope
from app.services.autopilot_instructions import field_identity
from app.services.autopilot_test_data_workbook import HEADERS, MAX_WORKBOOK_BYTES
from app.services.upload_repository import UploadRepositoryService

DATA_EXTENSIONS = {"csv", "xlsx"}
_CREDENTIAL_LABEL = re.compile(r"\b(password|passcode|token|otp|secret|credential)\b", re.I)


def _file_rows(content: bytes, extension: str):
    if extension == "csv":
        rows = csv.reader(StringIO(content.decode("utf-8-sig")))
        header = next(rows, [])
        if [item.strip().casefold() for item in header] != ["field", "value"]:
            raise ValueError("Use Field and Value headings in the Test Data file.")
        for row in rows:
            if row:
                if len(row) != 2:
                    raise ValueError("Keep one field and one value per row in the Test Data file.")
                yield row
        return

    with ZipFile(BytesIO(content)) as archive:
        files = archive.infolist()
        if len(files) > 150 or sum(item.file_size for item in files) > 4 * 1024 * 1024:
            raise ValueError("The Test Data workbook exceeds the worksheet size limit.")
    from openpyxl import load_workbook

    book = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
    try:
        cells = book.active.iter_rows(max_col=5)
        first = tuple(cell.value for cell in next(cells, ()))
        if first and first[0] == "Autopilot job":
            header = tuple(cell.value for cell in next(cells, ()))
            if header != HEADERS:
                raise ValueError("Use the exported Required Test Data worksheet or a Field and Value worksheet.")
            label_index, value_index = 1, 4
        else:
            if [str(item or "").strip().casefold() for item in first[:2]] != ["field", "value"]:
                raise ValueError("Use Field and Value headings in the Test Data file.")
            label_index, value_index = 0, 1
        for row in cells:
            label, value = row[label_index], row[value_index]
            if label.data_type == "f" or value.data_type == "f":
                raise ValueError("Use plain values in the Test Data file.")
            yield label.value, value.value
    finally:
        book.close()


def file_initial_inputs(content: bytes, extension: str) -> list[AutopilotInitialInput]:
    if extension not in DATA_EXTENSIONS or len(content) > MAX_WORKBOOK_BYTES:
        raise ValueError("Choose a CSV or Excel Test Data file up to 512 KB.")
    entries = []
    for index, (label, value) in enumerate(_file_rows(content, extension)):
        if index >= 50:
            raise ValueError("Use at most 50 fields per Test Data file.")
        if value is None or not str(value).strip():
            continue
        label = " ".join(str(label or "").split())
        if not label or len(label) > 120 or len(str(value)) > 4000:
            raise ValueError("Each Test Data row needs a valid field name and value.")
        if field_identity(label) in {"username", "password", "otp"} or _CREDENTIAL_LABEL.search(label):
            raise ValueError("Choose saved sign-in data or enter credentials in Run instructions.")
        entries.append(AutopilotInitialInput(label=label, value=str(value)))
    if not entries:
        raise ValueError("The selected Test Data file has no filled values.")
    return entries


async def load_test_data_selection(
    db: AsyncSession, settings: Settings, job: AutopilotJob, selection: AutopilotTestDataSelection,
) -> tuple[dict[str, AutopilotInputRecord], list[AutopilotInitialInput]]:
    if not selection.record_ids and not selection.file_ids:
        return {}, []
    if job.project_id is None:
        raise HTTPException(status_code=400, detail="Select a project to attach Test Data.")
    saved: dict[str, AutopilotInputRecord] = {}
    if selection.record_ids:
        rows = await db.scalars(select(AutopilotInputRecord).where(
            AutopilotInputRecord.id.in_(selection.record_ids),
            AutopilotInputRecord.owner_id == job.owner_id,
            AutopilotInputRecord.project_id == job.project_id,
            AutopilotInputRecord.save_for_reuse.is_(True),
            AutopilotInputRecord.encrypted_value.is_not(None),
            AutopilotInputRecord.category.in_(("credential", "test_data", "acceptance", "integration", "environment")),
            or_(
                AutopilotInputRecord.category != "credential",
                _stored_value_scope(job.surface_key or job.job_id, job),
            ),
            or_(AutopilotInputRecord.expires_at.is_(None), AutopilotInputRecord.expires_at > datetime.now(timezone.utc)),
        ))
        by_id = {row.id: row for row in rows}
        for record_id in selection.record_ids:
            row = by_id.get(record_id)
            if row is None:
                raise HTTPException(status_code=404, detail="A selected saved value is unavailable for this application. Choose a matching saved value.")
            if row.input_key in saved and saved[row.input_key].id != row.id:
                raise HTTPException(status_code=400, detail="Choose one saved value for each Test Data field.")
            saved[row.input_key] = row

    inputs = []
    for asset_id in dict.fromkeys(selection.file_ids):
        asset = await UploadRepositoryService.get_owned(db, asset_id, job.owner_id)
        if (
            asset is None or asset.project_id != job.project_id or asset.status != "ready"
            or asset.extension not in DATA_EXTENSIONS or UploadRepositoryService.is_reusable_document(asset)
        ):
            raise HTTPException(status_code=404, detail="A selected Test Data file is no longer available in this project.")
        if asset.size_bytes > MAX_WORKBOOK_BYTES:
            raise HTTPException(status_code=400, detail="Choose a CSV or Excel Test Data file up to 512 KB.")
        content = bytearray()
        async for chunk in UploadRepositoryService.iter_content(db, asset_id, settings=settings):
            if len(content) + len(chunk) > MAX_WORKBOOK_BYTES:
                raise HTTPException(status_code=400, detail="Choose a CSV or Excel Test Data file up to 512 KB.")
            content.extend(chunk)
        from openpyxl.utils.exceptions import InvalidFileException

        try:
            inputs.extend(await asyncio.to_thread(file_initial_inputs, bytes(content), asset.extension))
        except (BadZipFile, InvalidFileException, DefusedXmlException, ValueError, KeyError, AttributeError, OSError, SyntaxError) as exc:
            message = str(exc) if type(exc) is ValueError else "Choose a readable CSV or Excel Test Data file."
            raise HTTPException(status_code=400, detail=message) from None
    return saved, inputs
