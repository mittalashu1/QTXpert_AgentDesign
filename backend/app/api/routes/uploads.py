"""Project-scoped Upload Repository APIs shared by QTXpert modules."""
from pathlib import Path
from typing import Annotated, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.auth_deps import get_current_user
from app.config import Settings, get_settings
from app.database.models.user import User
from app.database.models.autopilot_job import AutopilotJob
from app.database.models.uploaded_asset import UploadedAsset
from app.database.repositories.requirement_repository import ProjectRepository
from app.database.session import AsyncSessionLocal, get_db_session
from app.schemas.upload_repository import UploadedAssetOut
from app.services.upload_repository import (
    UploadRepositoryInvalid,
    UploadRepositoryService,
    UploadRepositoryStorageUnavailable,
    UploadRepositoryTooLarge,
)

router = APIRouter(prefix="/uploads", tags=["uploads"])


async def _repair_project_mobile_assets(
    db: AsyncSession,
    owner_id: UUID,
    project_id: UUID,
) -> None:
    """Make legacy Autopilot APK/IPA rows visible in the active repository.

    This is deliberately job-driven: an unscoped upload is promoted only when
    an owned Autopilot job references the same immutable SHA-256.  It avoids
    bulk-claiming a user's unrelated build while fixing the migration gap that
    made existing builds disappear from Test Data after a deployment.
    """

    try:
        jobs = list(
            (
                await db.scalars(
                    select(AutopilotJob).where(
                        AutopilotJob.owner_id == owner_id,
                        AutopilotJob.target_kind.in_(["android", "ios"]),
                        AutopilotJob.status != "superseded",
                        or_(AutopilotJob.project_id == project_id, AutopilotJob.project_id.is_(None)),
                    ).order_by(AutopilotJob.created_at.desc()).limit(200)
                )
            ).all()
        )
        changed = False
        for job in jobs:
            analysis = job.analysis if isinstance(job.analysis, dict) else {}
            sha256 = str(analysis.get("sha256") or "").strip().lower()
            if not sha256 and job.repository_asset_id is None:
                continue
            asset = None
            if job.repository_asset_id is not None:
                asset = await db.scalar(
                    select(UploadedAsset).where(
                        UploadedAsset.id == job.repository_asset_id,
                        UploadedAsset.owner_id == owner_id,
                        UploadedAsset.status == "ready",
                    )
                )
                if asset is not None and asset.project_id not in (None, project_id):
                    asset = None
            if asset is None:
                asset = await UploadRepositoryService.find_owned_mobile_asset(
                    db,
                    owner_id,
                    project_id=project_id,
                    sha256=sha256,
                    filename=job.filename,
                )
            if asset is None:
                continue
            if asset.project_id is None:
                asset.project_id = project_id
                changed = True
            if job.repository_asset_id != asset.id:
                job.repository_asset_id = asset.id
                changed = True
            if job.project_id is None:
                job.project_id = project_id
                changed = True
        if changed:
            await db.commit()
    except Exception:
        await db.rollback()
        # Repository listing remains useful even when a legacy repair races a
        # database restart; the normal query below still returns current rows.


async def _resolve_project(
    db: AsyncSession,
    owner_id: UUID,
    explicit_project_id: Optional[UUID],
    header_project_id: Optional[str],
) -> UUID:
    project_id = explicit_project_id
    if project_id is None and header_project_id:
        try:
            project_id = UUID(header_project_id)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid project context") from exc
    if project_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Select a project before using the Upload Repository")
    if await ProjectRepository(db).get_for_owner(project_id, owner_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return project_id


async def _owned_project_asset(db: AsyncSession, asset_id: UUID, owner_id: UUID, project_id: UUID):
    asset = await UploadRepositoryService.get_owned(db, asset_id, owner_id)
    if asset is None or asset.project_id != project_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found in this project")
    return asset


@router.get("", response_model=list[UploadedAssetOut])
async def list_uploads(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    category: Optional[str] = None,
    extension: Optional[str] = None,
    project_id: Optional[UUID] = None,
    include_autopilot_usage: bool = False,
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    """List reusable files for the active project only."""
    active_project_id = await _resolve_project(db, user.id, project_id, x_qtxpert_project_id)
    await _repair_project_mobile_assets(db, user.id, active_project_id)
    assets = await UploadRepositoryService.list_owned(
        db,
        user.id,
        category=category,
        extension=extension,
        project_id=active_project_id,
    )
    if not include_autopilot_usage or not assets:
        return assets
    references = await db.execute(
        select(AutopilotJob.repository_asset_id, AutopilotJob.document_asset_ids).where(
            AutopilotJob.owner_id == user.id, AutopilotJob.project_id == active_project_id,
        )
    )
    used_asset_ids: set[str] = set()
    for build_id, document_ids in references:
        if build_id:
            used_asset_ids.add(str(build_id))
        used_asset_ids.update(str(asset_id) for asset_id in (document_ids or []))
    return [
        UploadedAssetOut.model_validate(asset).model_copy(update={
            "used_by_autopilot": asset.source_module == "autopilot" or str(asset.id) in used_asset_ids,
        })
        for asset in assets
    ]


@router.post("", response_model=UploadedAssetOut, status_code=status.HTTP_201_CREATED)
async def upload_to_repository(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    file: UploadFile = File(...),
    project_id: Optional[UUID] = Form(default=None),
    source_module: str = Form(default="test_data"),
    category: Optional[str] = Form(default=None),
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    """Store a reusable file in the active project's repository."""
    active_project_id = await _resolve_project(db, user.id, project_id, x_qtxpert_project_id)
    filename = Path(file.filename or "upload").name
    extension = Path(filename).suffix.lower().lstrip(".")
    if extension not in settings.allowed_upload_extensions_list:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported file type")

    is_mobile_binary = extension in {"apk", "ipa"}
    max_mb = settings.AUTOPILOT_MAX_UPLOAD_SIZE_MB if is_mobile_binary else settings.MAX_UPLOAD_SIZE_MB
    normalized_source = (source_module or "test_data").strip()[:80] or "test_data"
    # Preserve the dedicated Test Data boundary even for older clients that
    # omit an explicit category. A document-oriented caller should classify
    # every parser-supported extension as a document, including legacy
    # ambiguous formats such as spreadsheets and YAML.
    effective_category = category or (
        "test_data" if normalized_source == "test_data"
        else "document" if extension in UploadRepositoryService.REUSABLE_DOCUMENT_EXTENSIONS
        else None
    )
    try:
        return await UploadRepositoryService.create_from_upload(
            db,
            file,
            user.id,
            project_id=active_project_id,
            source_module=normalized_source,
            category=effective_category,
            max_bytes=max_mb * 1024 * 1024,
            minimum_bytes=1024 if is_mobile_binary else 1,
            settings=settings,
        )
    except UploadRepositoryTooLarge as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc))
    except UploadRepositoryInvalid as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except UploadRepositoryStorageUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="File storage is temporarily unavailable; check object-storage configuration and retry.",
        ) from exc


@router.get("/{asset_id}/content")
async def download_upload(
    asset_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    active_project_id = await _resolve_project(db, user.id, None, x_qtxpert_project_id)
    asset = await _owned_project_asset(db, asset_id, user.id, active_project_id)
    filename = asset.filename
    content_type = asset.content_type or "application/octet-stream"
    owner_id = user.id

    async def body():
        async with AsyncSessionLocal() as session:
            owned = await UploadRepositoryService.get_owned(session, asset_id, owner_id)
            if owned is None or owned.project_id != active_project_id:
                return
            async for chunk in UploadRepositoryService.iter_content(session, asset_id, settings=settings):
                yield chunk

    safe_filename = filename.replace('"', "")
    return StreamingResponse(
        body(),
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


@router.delete("/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_upload(
    asset_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    x_qtxpert_project_id: Annotated[Optional[str], Header()] = None,
):
    active_project_id = await _resolve_project(db, user.id, None, x_qtxpert_project_id)
    await _owned_project_asset(db, asset_id, user.id, active_project_id)
    try:
        deleted = await UploadRepositoryService.delete_owned(db, asset_id, user.id, settings=settings)
    except UploadRepositoryStorageUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="File storage is temporarily unavailable; retry the delete after storage recovers.",
        ) from exc
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
