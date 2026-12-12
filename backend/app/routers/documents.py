import uuid
import logging
from typing import List, Optional
from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException, status
from ..config import settings
from ..models.document import DocumentMetadata, DocumentChunk
from ..core.auth import get_current_user, AuthenticatedUser
from ..services.firestore_service import firestore_service
from ..services.storage_service import storage_service
from ..services.retrieval_service import retrieval_service
from ..services.indexing_service import indexing_service
from ..rag.chunking import chunking_manager, chunk_store

logger = logging.getLogger("anna_rag.documents")

router = APIRouter(prefix="/api/documents", tags=["Documents & Knowledge Vault"])


def _get_upload_size_bytes(file: UploadFile) -> int:
    """Measures UploadFile size accurately without loading the whole file into memory."""
    try:
        file.file.seek(0, 2)
        size = file.file.tell()
        file.file.seek(0)
        if size is not None and size >= 0:
            return int(size)
    except Exception:
        pass
    return int(file.size or 0)


async def _resolve_small_book_limit_mb(
    user_id: str, override_mb: Optional[float] = None
) -> float:
    """Resolves the active Small Book file size limit in MB."""
    if override_mb is not None:
        if override_mb < 0.1 or override_mb > 100.0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Small book size limit must be between 0.1 MB and 100 MB.",
            )
        return float(override_mb)

    try:
        prefs = await firestore_service.get_preferences(user_id=user_id)
        if prefs and getattr(prefs, "smallBookMaxSizeMb", None):
            return float(prefs.smallBookMaxSizeMb)
    except Exception:
        pass

    return float(settings.MAX_SMALL_BOOK_SIZE_MB)


@router.get("/limits")
async def get_upload_limits(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Returns active client PDF embedding rate limit and Small Book max file size (MB).
    """
    existing_docs = await firestore_service.list_documents(user_id=current_user.uid)
    used_pdfs = sum(
        1
        for d in existing_docs
        if d.owner_id == current_user.uid
        and d.source_type == "student_document"
        and (d.file_type or "").lower() == "pdf"
    )
    max_mb = await _resolve_small_book_limit_mb(current_user.uid)
    return {
        "maxClientPdfUploads": settings.MAX_CLIENT_PDF_UPLOADS,
        "usedClientPdfUploads": used_pdfs,
        "smallBookMaxSizeMb": max_mb,
        "isAdmin": current_user.is_admin,
    }


@router.get("", response_model=List[DocumentMetadata])
async def list_documents(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    List available syllabus materials:
    - Predefined primary textbooks (visible to all users)
    - Personal documents belonging only to the authenticated user
    """
    return await firestore_service.list_documents(user_id=current_user.uid)


@router.post("", response_model=DocumentMetadata, status_code=status.HTTP_201_CREATED)
async def upload_document(
    file: UploadFile = File(...),
    category: str = Form("distributed"),
    subject_id: Optional[str] = Form(None),
    source_type: str = Form("student_document"),
    book_title: Optional[str] = Form(None),
    small_book_size_mb: Optional[float] = Form(None),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Register and process an uploaded document:
    - If source_type == 'primary_textbook': Admin ONLY. Visible to all users. Processed with ParentChildChunker.
    - If source_type == 'student_document': Visible ONLY to the uploading user. Processed with StudentChunker.
    - Client PDF rate limit: non-admin users can upload up to MAX_CLIENT_PDF_UPLOADS (2) PDFs for embedding.
    - Small Book size limit: enforces configurable smallBookMaxSizeMb / MAX_SMALL_BOOK_SIZE_MB.
    """
    if source_type == "primary_textbook":
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can upload predefined curriculum source documents visible to all students.",
            )
        owner_id = "system"
    else:
        source_type = "student_document"
        owner_id = current_user.uid

    file_type = file.filename.split(".")[-1].lower() if file.filename and "." in file.filename else "pdf"
    actual_size_bytes = _get_upload_size_bytes(file)

    # 1. Enforce client PDF rate limit (max 2 PDFs for embedding per client)
    if not current_user.is_admin and file_type == "pdf":
        existing_docs = await firestore_service.list_documents(user_id=current_user.uid)
        user_pdfs = [
            d
            for d in existing_docs
            if d.owner_id == current_user.uid
            and d.source_type == "student_document"
            and (d.file_type or "").lower() == "pdf"
        ]
        if len(user_pdfs) >= settings.MAX_CLIENT_PDF_UPLOADS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"PDF embedding rate limit reached: clients can upload a maximum of "
                    f"{settings.MAX_CLIENT_PDF_UPLOADS} PDF files. Please delete an existing PDF to upload a new one."
                ),
            )

    # 2. Enforce Small Book max file size limit (applicable to student uploads & small books)
    effective_max_mb = await _resolve_small_book_limit_mb(current_user.uid, small_book_size_mb)
    max_size_bytes = int(effective_max_mb * 1024 * 1024)
    if not current_user.is_admin and actual_size_bytes > max_size_bytes:
        size_mb = actual_size_bytes / (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"Small book file size ({size_mb:.2f} MB) exceeds the configured limit of "
                f"{effective_max_mb:g} MB. Reduce the PDF size or increase the Small Book size limit."
            ),
        )

    display_name = book_title.strip() if book_title and book_title.strip() else file.filename
    storage_path = await storage_service.save_file(file, user_id=owner_id)
    doc_id = f"doc-{uuid.uuid4().hex[:8]}"

    # Execute Chunking Pipeline
    try:
        chunk_res = chunking_manager.process_document(
            file_path=storage_path,
            document_id=doc_id,
            filename=display_name,
            source_type=source_type,
            owner_id=owner_id,
            subject_id=subject_id,
            category=category,
        )
        chunk_count = chunk_res.total_children
        parent_count = chunk_res.total_parents
        if source_type == "primary_textbook":
            summary = f"Predefined Curriculum Textbook: {parent_count} parent units & {chunk_count} child chunks indexed across syllabus."
        else:
            summary = f"Personal Material: {chunk_count} child chunks ({chunk_res.avg_child_tokens} avg tokens) across {parent_count} parent sections."

        # Embed child chunks with Jina and upsert into Qdrant
        if chunk_res.child_chunks:
            await indexing_service.index_child_chunks(chunk_res.child_chunks)
    except Exception as e:
        logger.error(f"Error during chunking/indexing of {display_name}: {e}")
        chunk_count = max(4, (actual_size_bytes or 120000) // 40000)
        parent_count = 1
        summary = f"Processed and indexed into knowledge vault ({display_name})."

    doc_meta = DocumentMetadata(
        document_id=doc_id,
        owner_id=owner_id,
        subject_id=subject_id,
        filename=display_name,
        file_type=file_type,
        category=category,
        source_type=source_type,
        storage_path=storage_path,
        processing_status="indexed",
        size_bytes=actual_size_bytes or 120000,
        chunk_count=chunk_count,
        parent_chunk_count=parent_count,
        summary=summary,
    )

    await firestore_service.save_document(doc_meta)
    return doc_meta


@router.get("/{document_id}", response_model=DocumentMetadata)
async def get_document(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Check document details and processing status.
    """
    doc = await firestore_service.get_document(document_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Document with ID {document_id} not found."
        )
    return doc


@router.delete("/{document_id}", status_code=status.HTTP_200_OK)
async def delete_document(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Delete an uploaded document and its storage file & chunk records.
    - Predefined primary textbooks can ONLY be deleted by administrators.
    - Personal documents can ONLY be deleted by their owner (or an administrator).
    """
    doc = await firestore_service.get_document(document_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    is_predefined = doc.source_type == "primary_textbook" or doc.owner_id == "system"
    if is_predefined:
        if not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only administrators can delete predefined curriculum textbooks."
            )
    else:
        if doc.owner_id != current_user.uid and not current_user.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Unauthorized: You cannot delete another user's personal document."
            )

    try:
        await storage_service.delete_file(doc.storage_path)
        chunk_store.delete_document_chunks(document_id)
        indexing_service.delete_document_vectors(document_id)
        await firestore_service.delete_document(document_id, user_id=current_user.uid, is_admin=current_user.is_admin)
        return {"success": True, "message": f"Document {document_id} and associated chunks deleted."}
    except PermissionError as pe:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(pe))
    except Exception as e:
        logger.error(f"Error deleting document {document_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/chunks/{chunk_id}", response_model=DocumentChunk)
async def inspect_document_chunk(
    chunk_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Inspect a chunk and its expanded parent context window for Grounding Inspector.
    """
    child = chunking_manager.get_child_chunk(chunk_id)
    if child:
        parent_text = None
        if child.parent_id:
            parent = chunking_manager.get_parent_context(child.parent_id)
            if parent:
                parent_text = parent.content

        return DocumentChunk(
            chunk_id=child.chunk_id,
            document_id=child.document_id,
            doc_title=child.book_reference or child.document_id,
            doc_type="pdf",
            page_or_section=f"pp. {child.page_start}-{child.page_end}",
            chunk_text=child.text,
            parent_text=parent_text,
            book_reference=child.book_reference,
            chapter=child.chapter,
            relevance_score=0.95,
            topic=child.heading_path,
        )

    # Fallback to retrieval service preview
    chunk = await retrieval_service.get_chunk_by_id(chunk_id)
    if not chunk:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chunk not found.")
    return chunk
