
import base64
from binascii import Error as BinasciiError

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import AsyncSessionLocal, get_db_session
from app.db.models import DiaryEntry
from app.schemas.journal import DiaryEntryListResponse, DiaryEntryOut, JournalRecordResponse
from app.services.ai_pipeline import ai_pipeline_service

router = APIRouter()

ALLOWED_AUDIO_TYPES = {"audio/wav", "audio/x-wav", "audio/m4a", "audio/mp4", "audio/webm"}
ALLOWED_TYPE_PREFIXES = ("audio/webm",)
ALLOWED_EXTENSIONS = {".wav", ".m4a", ".webm"}
MAX_WS_AUDIO_BYTES = 20 * 1024 * 1024


def _validate_audio_upload(audio_file: UploadFile) -> None:
    suffix = ""
    if audio_file.filename and "." in audio_file.filename:
        suffix = "." + audio_file.filename.lower().split(".")[-1]

    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only .wav or .m4a files are accepted.")

    if audio_file.content_type and (
        audio_file.content_type not in ALLOWED_AUDIO_TYPES
        and not any(audio_file.content_type.startswith(prefix) for prefix in ALLOWED_TYPE_PREFIXES)
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported audio media type.")


def _validate_audio_meta(filename: str, content_type: str) -> None:
    suffix = ""
    if filename and "." in filename:
        suffix = "." + filename.lower().split(".")[-1]
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError("Only .wav or .m4a files are accepted.")
    if content_type and (content_type not in ALLOWED_AUDIO_TYPES and not any(content_type.startswith(prefix) for prefix in ALLOWED_TYPE_PREFIXES)):
        raise ValueError("Unsupported audio media type.")


@router.post("/record", response_model=JournalRecordResponse, status_code=status.HTTP_200_OK)
async def record_journal_audio(
    user_id: int = Form(...),
    audio_file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db_session),
) -> JournalRecordResponse:
    _validate_audio_upload(audio_file)
    audio_bytes = await audio_file.read()
    if not audio_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded audio file is empty.")

    return await ai_pipeline_service.process_journal_audio(
        session=session,
        user_id=user_id,
        audio_bytes=audio_bytes,
        filename=audio_file.filename or "recording.wav",
        content_type=audio_file.content_type or "audio/wav",
    )


@router.websocket("/record/ws")
async def record_journal_audio_ws(
    websocket: WebSocket,
    user_id: int = Query(...),
) -> None:
    await websocket.accept()
    audio_chunks = bytearray()
    filename = "recording.wav"
    content_type = "audio/wav"

    await websocket.send_json(
        {
            "type": "ready",
            "message": "Send JSON messages: {type:'audio_chunk', data:'<base64>'} and finish with {type:'end', filename, content_type}.",
        }
    )

    try:
        while True:
            message = await websocket.receive_json()
            msg_type = message.get("type")

            if msg_type == "audio_chunk":
                b64_chunk = message.get("data", "")
                if not b64_chunk:
                    await websocket.send_json({"type": "error", "detail": "Missing 'data' in audio_chunk message."})
                    continue
                try:
                    chunk = base64.b64decode(b64_chunk)
                except (BinasciiError, ValueError):
                    await websocket.send_json({"type": "error", "detail": "Invalid base64 in audio_chunk message."})
                    continue
                audio_chunks.extend(chunk)
                if len(audio_chunks) > MAX_WS_AUDIO_BYTES:
                    await websocket.send_json({"type": "error", "detail": "Audio payload too large."})
                    await websocket.close(code=1009)
                    return
                await websocket.send_json({"type": "ack", "bytes_received": len(audio_chunks)})
                continue

            if msg_type == "end":
                filename = message.get("filename", filename)
                content_type = message.get("content_type", content_type)
                try:
                    _validate_audio_meta(filename, content_type)
                except ValueError as exc:
                    await websocket.send_json({"type": "error", "detail": str(exc)})
                    await websocket.close(code=1003)
                    return
                if not audio_chunks:
                    await websocket.send_json({"type": "error", "detail": "No audio chunks received."})
                    await websocket.close(code=1003)
                    return

                await websocket.send_json({"type": "status", "stage": "processing"})
                async with AsyncSessionLocal() as session:
                    result = await ai_pipeline_service.process_journal_audio(
                        session=session,
                        user_id=user_id,
                        audio_bytes=bytes(audio_chunks),
                        filename=filename,
                        content_type=content_type,
                    )
                await websocket.send_json({"type": "result", "data": result.model_dump()})
                await websocket.close(code=1000)
                return

            await websocket.send_json({"type": "error", "detail": f"Unsupported message type: {msg_type}"})
    except WebSocketDisconnect:
        return
    except Exception as exc:
        await websocket.send_json({"type": "error", "detail": str(exc)})
        await websocket.close(code=1011)


@router.get("/entries", response_model=DiaryEntryListResponse, status_code=status.HTTP_200_OK)
async def get_entries(
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> DiaryEntryListResponse:
    result = await session.execute(
        select(DiaryEntry).where(DiaryEntry.user_id == user_id).order_by(DiaryEntry.created_at.desc())
    )
    entries = result.scalars().all()
    return DiaryEntryListResponse(entries=[DiaryEntryOut.model_validate(item) for item in entries])


@router.get("/entries/{entry_id}", response_model=DiaryEntryOut, status_code=status.HTTP_200_OK)
async def get_entry(
    entry_id: int,
    user_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> DiaryEntryOut:
    result = await session.execute(
        select(DiaryEntry).where(DiaryEntry.id == entry_id, DiaryEntry.user_id == user_id)
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Diary entry not found.")
    return DiaryEntryOut.model_validate(entry)
