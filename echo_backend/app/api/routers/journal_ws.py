import asyncio
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.db.database import AsyncSessionLocal
from app.services.ai_pipeline import ai_pipeline_service

router = APIRouter()


async def _stream_reply_to_client(
    websocket: WebSocket,
    audio_bytes: bytes,
    filename: str = "stream.webm",
    content_type: str = "audio/webm",
) -> None:
    transcript = await ai_pipeline_service.fast_transcribe(
        audio_bytes=audio_bytes,
        filename=filename,
        content_type=content_type,
    )
    await websocket.send_text(json.dumps({"status": "transcribed", "transcript": transcript}))

    prompt = (
        "Reply contextually and briefly to this journal entry. "
        "Output only spoken reply text, no JSON, no markdown.\n\n"
        f"User transcript:\n{transcript}"
    )
    llm_stream = ai_pipeline_service.stream_gemini_reply(prompt)
    sentence_buffer = ""

    async for token in llm_stream:
        sentence_buffer += token
        if any(punct in token for punct in [".", "?", "!", "\n"]):
            sentence = sentence_buffer.strip()
            sentence_buffer = ""
            if sentence:
                audio_chunk = await ai_pipeline_service.generate_tts_chunk(sentence)
                await websocket.send_bytes(audio_chunk)

    if sentence_buffer.strip():
        audio_chunk = await ai_pipeline_service.generate_tts_chunk(sentence_buffer.strip())
        await websocket.send_bytes(audio_chunk)

    await websocket.send_text(json.dumps({"status": "reply_complete"}))


async def _save_diary_in_background(
    audio_bytes: bytes,
    user_id: int,
    filename: str = "bg_process.webm",
    content_type: str = "audio/webm",
) -> None:
    async with AsyncSessionLocal() as session:
        try:
            await ai_pipeline_service.process_journal_audio(
                session=session,
                user_id=user_id,
                audio_bytes=audio_bytes,
                filename=filename,
                content_type=content_type,
                generate_tts=False,
            )
        except Exception:
            # Background save failures should not break live conversation stream.
            return


@router.websocket("/ws/journal")
async def journal_stream(websocket: WebSocket) -> None:
    await websocket.accept()
    audio_buffer = bytearray()
    user_id = 1
    filename = "stream.webm"
    content_type = "audio/webm"

    try:
        while True:
            message = await websocket.receive()

            if "bytes" in message and message["bytes"] is not None:
                audio_buffer.extend(message["bytes"])
                continue

            if "text" in message and message["text"]:
                data = json.loads(message["text"])
                action = data.get("action")
                user_id = int(data.get("user_id", user_id))
                filename = data.get("filename", filename)
                content_type = data.get("content_type", content_type)

                if action == "stop_speaking":
                    audio_bytes = bytes(audio_buffer)
                    audio_buffer.clear()
                    await _stream_reply_to_client(websocket, audio_bytes, filename, content_type)
                    asyncio.create_task(_save_diary_in_background(audio_bytes, user_id, filename, content_type))
                elif action == "reset":
                    audio_buffer.clear()
                    await websocket.send_text(json.dumps({"status": "reset"}))
                else:
                    await websocket.send_text(json.dumps({"status": "noop", "message": "unknown action"}))
    except WebSocketDisconnect:
        return
