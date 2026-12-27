from pathlib import Path
from typing import Annotated, List
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.auth_deps import get_current_user, require_roles
from app.config import Settings, get_settings
from app.database.models.requirement import Requirement, RequirementSource
from app.database.models.user import User, UserRole
from app.database.models.uploaded_asset import UploadedAsset
from app.database.repositories.requirement_repository import (
    ProjectRepository,
    RequirementRepository,
)
from app.database.session import get_db_session
from app.schemas.requirement import (
    DirectPromptRequest,
    LinkedRequirementRequest,
    ProjectCreate,
    ProjectOut,
    ProjectUpdate,
    ReuseRequirementRequest,
    RequirementOut,
)
from app.services.document_processor import UnsupportedDocumentTypeError, extract_text
from app.services.linked_page import LinkedPageError, read_linked_page
from app.services.upload_repository import (
    UploadRepositoryInvalid,
    UploadRepositoryService,
    UploadRepositoryStorageUnavailable,
    UploadRepositoryTooLarge,
)

router = APIRouter(tags=["requirements"])


async def _require_owned_project(db: AsyncSession, project_id: UUID, user_id: UUID) -> None:
    project = await ProjectRepository(db).get_for_owner(project_id, user_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")


def _unread_file_text(filename: str, extension: str) -> str:
    """Stand in for an app or a video, whose contents are stored but not read."""
    return (
        f"Product file attached: {filename}.\n"
        f"File type: {extension or 'unknown'}\n"
        "The contents of this file were not read. Take product behaviour only from the "
        "accompanying user guidance and documents, and do not infer screens, features "
        "or rules from the file name."
    )


@router.post("/projects", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
async def create_project(
    payload: ProjectCreate,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
):
    repo = ProjectRepository(db)
    return await repo.create(payload.name, payload.description, user.id)


@router.get("/projects", response_model=List[ProjectOut])
async def list_projects(
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
):
    repo = ProjectRepository(db)
    return await repo.list_for_owner(user.id)


@router.patch("/projects/{project_id}", response_model=ProjectOut)
async def update_project(
    project_id: UUID,
    payload: ProjectUpdate,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(require_roles(UserRole.ADMIN))],
):
    """Rename/update a project. Project metadata changes are admin-only."""
    repo = ProjectRepository(db)
    project = await repo.get_for_owner(project_id, user.id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Project name cannot be empty")
    return await repo.update(project, name=name, description=payload.description)


@router.get("/requirements", response_model=List[RequirementOut])
async def list_requirements(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
):
    await _require_owned_project(db, project_id, user.id)
    repo = RequirementRepository(db)
    return await repo.list_for_project(project_id)


@router.post("/upload", response_model=RequirementOut, status_code=status.HTTP_201_CREATED)
async def upload_requirement(
    project_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    file: UploadFile = File(...),
):
    """Upload a readable requirement or a mobile build and retain it for reuse.

    Readable documents use the normal document limit; APK/IPA product inputs
    use the larger Autopilot limit and are streamed into the shared repository.
    """
    await _require_owned_project(db, project_id, user.id)
    extension = Path(file.filename or "").suffix.lower().lstrip(".")
    if extension not in settings.allowed_upload_extensions_list:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported file type")

    filename = Path(file.filename or "upload").name
    is_mobile_binary = extension in {"apk", "ipa"}
    max_mb = settings.AUTOPILOT_MAX_UPLOAD_SIZE_MB if is_mobile_binary else settings.MAX_UPLOAD_SIZE_MB
    max_bytes = max_mb * 1024 * 1024
    asset_category = extension if is_mobile_binary else "document"

    if is_mobile_binary:
        # APK/IPA files are binary products, not readable requirements. Stream
        # them directly into the repository so a 200+ MB package never has to
        # be duplicated in the API process memory.
        text = _unread_file_text(filename, extension)
        try:
            asset = await UploadRepositoryService.create_from_upload(
                db,
                file,
                user.id,
                project_id=project_id,
                source_module="design",
                category=asset_category,
                max_bytes=max_bytes,
                minimum_bytes=1024,
                settings=settings,
            )
        except UploadRepositoryTooLarge as exc:
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc
        except UploadRepositoryInvalid as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except UploadRepositoryStorageUnavailable as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="File storage is temporarily unavailable; check object-storage configuration and retry.",
            ) from exc
    else:
        chunks: list[bytes] = []
        total_bytes = 0
        while chunk := await file.read(1024 * 1024):
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"File exceeds {max_mb}MB limit",
                )
            chunks.append(chunk)
        data = b"".join(chunks)
        try:
            text = extract_text(filename, data)
        except UnsupportedDocumentTypeError:
            text = _unread_file_text(filename, extension)
        if not text.strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The uploaded file contains no readable text")
        if len(text) > settings.MAX_REQUIREMENT_TEXT_CHARS:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Extracted requirement text is too large for a single generation run",
            )
        try:
            asset = await UploadRepositoryService.create_from_bytes(
                db,
                data,
                user.id,
                filename=filename,
                content_type=file.content_type,
                project_id=project_id,
                source_module="design",
                category=asset_category,
                max_bytes=max_bytes,
                settings=settings,
            )
        except UploadRepositoryTooLarge as exc:
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)) from exc
        except UploadRepositoryInvalid as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except UploadRepositoryStorageUnavailable as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="File storage is temporarily unavailable; check object-storage configuration and retry.",
            ) from exc

    source = (
        RequirementSource.JIRA_EXPORT
        if filename.lower().endswith((".json", ".csv"))
        else RequirementSource.BRD_UPLOAD
    )

    repo = RequirementRepository(db)
    return await repo.create(
        project_id=project_id,
        title=filename,
        source=source,
        raw_content=text,
        source_file_path=f"upload:{asset.id}",
    )


@router.post("/requirements/from-upload", response_model=RequirementOut, status_code=status.HTTP_201_CREATED)
async def reuse_uploaded_requirement(
    payload: ReuseRequirementRequest,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Use a repository document as a generation input without uploading it again.

    The Upload Repository owns the original bytes. This endpoint only creates
    the normalized requirement record that Test Design needs, and returns the
    existing record when the same document was already used in this project.
    """
    await _require_owned_project(db, payload.project_id, user.id)
    asset = await db.scalar(
        select(UploadedAsset).where(
            UploadedAsset.id == payload.upload_id,
            UploadedAsset.owner_id == user.id,
            UploadedAsset.project_id == payload.project_id,
            UploadedAsset.status == "ready",
        )
    )
    if asset is None or not UploadRepositoryService.is_reusable_document(asset):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Repository document not found in this project")

    source_path = f"upload:{asset.id}"
    existing = await db.scalar(
        select(Requirement).where(
            Requirement.project_id == payload.project_id,
            Requirement.source_file_path == source_path,
        ).order_by(Requirement.created_at.desc())
    )
    if existing is not None:
        return existing

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    chunks: list[bytes] = []
    total_bytes = 0
    try:
        async for chunk in UploadRepositoryService.iter_content(db, asset.id, settings=settings):
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"Document exceeds {settings.MAX_UPLOAD_SIZE_MB}MB limit",
                )
            chunks.append(chunk)
    except UploadRepositoryStorageUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="File storage is temporarily unavailable; retry reusing this document after storage recovers.",
        ) from exc

    try:
        text = extract_text(asset.filename, b"".join(chunks))
    except UnsupportedDocumentTypeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This repository asset is not a readable document and cannot be used as Test Design input.",
        ) from exc
    if not text.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The repository document contains no readable text")
    if len(text) > settings.MAX_REQUIREMENT_TEXT_CHARS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Extracted requirement text is too large for a single generation run",
        )

    source = RequirementSource.JIRA_EXPORT if asset.extension.lower() in {"json", "csv"} else RequirementSource.BRD_UPLOAD
    return await RequirementRepository(db).create(
        project_id=payload.project_id,
        title=asset.filename,
        source=source,
        raw_content=text,
        source_file_path=source_path,
    )


_LINK_SOURCES = {
    "jira": RequirementSource.JIRA_LIVE,
    "confluence": RequirementSource.CONFLUENCE,
    "website": RequirementSource.DIRECT_PROMPT,
}


@router.post("/requirements/from-link", response_model=RequirementOut, status_code=status.HTTP_201_CREATED)
async def read_linked_requirement(
    payload: LinkedRequirementRequest,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Read a public Jira, Confluence or website page as a generation input."""
    await _require_owned_project(db, payload.project_id, user.id)
    try:
        page = await read_linked_page(payload.url, payload.kind)
    except LinkedPageError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    content = f"Source: {page.url}\n\n{page.text}"
    if len(content) > settings.MAX_REQUIREMENT_TEXT_CHARS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="This page has too much text for one test design. Upload the part you need as a document.",
        )
    return await RequirementRepository(db).create(
        project_id=payload.project_id,
        title=page.title[:500],
        source=_LINK_SOURCES[payload.kind],
        raw_content=content,
    )


@router.post("/requirements/direct-prompt", response_model=RequirementOut, status_code=status.HTTP_201_CREATED)
async def submit_direct_prompt(
    payload: DirectPromptRequest,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Method 5 (direct user prompt with a large text editor)."""
    await _require_owned_project(db, payload.project_id, user.id)
    if len(payload.content) > settings.MAX_REQUIREMENT_TEXT_CHARS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Requirement text is too large for a single generation run",
        )
    repo = RequirementRepository(db)
    return await repo.create(
        project_id=payload.project_id,
        title=payload.title,
        source=RequirementSource.DIRECT_PROMPT,
        raw_content=payload.content,
    )
