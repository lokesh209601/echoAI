import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import DiaryEntry, EmergencyLog, User
from app.schemas.journal import EmotionAnalysis, JournalRecordResponse, RewrittenDiary

EMERGENCY_MESSAGE = (
    "I noticed language that may indicate immediate risk. "
    "Please contact local emergency services now, or call/text 988 if you are in the United States."
)
logger = logging.getLogger(__name__)


def _extract_json_block(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    elif not cleaned.startswith("{"):
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            cleaned = match.group(0)
    return json.loads(cleaned)


class AIPipelineService:
    def __init__(self) -> None:
        self.timeout = httpx.Timeout(settings.http_timeout_seconds)

    def _is_hindi_like(self, text: str) -> bool:
        if re.search(r"[\u0900-\u097F]", text):
            return True
        tokens = set(re.findall(r"[a-zA-Z]+", text.lower()))
        markers = {
            "mera",
            "meri",
            "mujhe",
            "aaj",
            "kal",
            "kyun",
            "kya",
            "nahi",
            "haan",
            "dil",
            "mann",
            "bahut",
            "thoda",
            "accha",
            "bura",
            "udaas",
        }
        return len(tokens.intersection(markers)) >= 2

    def _persist_audio_bytes(self, audio_bytes: bytes, ext: str = "wav") -> str:
        media_dir = Path(settings.media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        filename = f"echo_{uuid4().hex}.{ext}"
        (media_dir / filename).write_bytes(audio_bytes)
        return f"{settings.media_url_prefix.rstrip('/')}/{filename}"

    def _style_bucket(self, text: str) -> int:
        digest = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()
        return int(digest[:2], 16) % 4

    def _local_rewrite(self, transcript: str, emotion: EmotionAnalysis) -> RewrittenDiary:
        is_hindi = self._is_hindi_like(transcript)
        style = self._style_bucket(transcript)
        clean = " ".join(transcript.split()).strip()
        if not clean:
            clean = (
                "आज मैंने अपने मन की स्थिति को समझने के लिए थोड़ा समय लिया।"
                if is_hindi
                else "Today I took a moment to check in with myself."
            )

        title = clean[:60].strip(" .,!?:;")
        if not title:
            title = "आज की डायरी" if is_hindi else "My Daily Reflection"

        # Keep diary body close to user intent; avoid adding new events/details.
        diary_body = clean

        intro_options_hi = [
            "आज आपने अपने अनुभव ईमानदारी से साझा किए, यह महत्वपूर्ण कदम है।",
            "आपने जो महसूस किया उसे शब्द देना साहस की बात है।",
            "अपने मन की बात रखना healing की दिशा में मजबूत कदम है।",
            "आपने अपनी भावनाओं को जगह दी, यह स्वयं-देखभाल का संकेत है।",
        ]
        intro_options_en = [
            "You put your feelings into words clearly, and that matters.",
            "Sharing this honestly is a strong step toward self-care.",
            "You showed emotional clarity by naming what you felt.",
            "Thank you for expressing this so openly today.",
        ]
        grounding_hi = [
            "अभी 5 धीमी सांस लें और एक छोटा काम चुनें जिसे आप अगले 10 मिनट में पूरा कर सकते हैं।",
            "अपने आसपास की 3 चीजें नोटिस करें, फिर कंधों को ढीला छोड़कर 5 गहरी सांस लें।",
            "पानी का एक गिलास पीकर 2 मिनट शांत बैठें और अपने शरीर की संवेदनाओं पर ध्यान दें।",
            "एक supportive व्यक्ति को छोटा संदेश भेजें और आज का एक छोटा लक्ष्य लिखें।",
        ]
        grounding_en = [
            "Take 5 slow breaths, then pick one small action you can finish in 10 minutes.",
            "Notice 3 things around you, relax your shoulders, and breathe deeply for 60 seconds.",
            "Drink a glass of water and sit quietly for 2 minutes, focusing on body sensations.",
            "Text one supportive person and write down a single realistic goal for today.",
        ]

        insight = intro_options_hi[style] if is_hindi else intro_options_en[style]
        if emotion.dominant_emotion:
            if is_hindi:
                insight += f" आपकी आवाज़ में {emotion.dominant_emotion} की झलक महसूस हो रही है।"
            else:
                insight += f" I hear traces of {emotion.dominant_emotion} in your voice."
        high_stress = (emotion.stress_score or 0.0) >= 0.6
        if high_stress:
            insight += " " + (grounding_hi[style] if is_hindi else grounding_en[style])
        else:
            insight += (
                " अभी फोकस यह रखें कि आप अपनी छोटी प्रगति को नोटिस करें और खुद से नरमी से बात करें।"
                if is_hindi
                else " For now, focus on noticing small progress and speaking to yourself with patience."
            )

        return RewrittenDiary(
            title=title,
            diary_body=diary_body,
            spoken_reply=insight,
            is_emergency=False,
            emergency_reason=None,
        )

    def _collect_emotion_scores(self, obj: object, bucket: list[dict[str, float]]) -> None:
        if isinstance(obj, dict):
            name = obj.get("name") or obj.get("emotion")
            score = obj.get("score")
            if isinstance(name, str) and isinstance(score, (int, float)):
                bucket.append({"name": name, "score": float(score)})
            for value in obj.values():
                self._collect_emotion_scores(value, bucket)
        elif isinstance(obj, list):
            for item in obj:
                self._collect_emotion_scores(item, bucket)

    async def _analyze_emotion(
        self,
        client: httpx.AsyncClient,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
    ) -> EmotionAnalysis:
        create_url = f"{settings.hume_base_url}/batch/jobs"
        headers = {"X-Hume-Api-Key": settings.hume_api_key}
        files = {"file[]": (filename, audio_bytes, content_type)}
        data = {"json": json.dumps({"models": {"prosody": {"granularity": "utterance"}}})}

        try:
            create_response = await client.post(create_url, headers=headers, data=data, files=files)
            if create_response.status_code >= 400:
                return EmotionAnalysis(
                    raw={
                        "provider_error": "hume_job_create_failed",
                        "status_code": create_response.status_code,
                        "body": create_response.text,
                    }
                )

            create_payload = create_response.json()
            job_id = (
                create_payload.get("job_id")
                or create_payload.get("id")
                or create_payload.get("job", {}).get("id")
                or create_payload.get("data", {}).get("id")
            )
            if not job_id:
                return EmotionAnalysis(raw={"provider_error": "hume_job_id_missing", "body": create_payload})

            job_url = f"{settings.hume_base_url}/batch/jobs/{job_id}"
            final_payload: dict | None = None
            for _ in range(settings.hume_max_poll_attempts):
                poll = await client.get(job_url, headers=headers)
                if poll.status_code >= 400:
                    return EmotionAnalysis(
                        raw={
                            "provider_error": "hume_job_poll_failed",
                            "status_code": poll.status_code,
                            "body": poll.text,
                        }
                    )
                payload = poll.json()
                status = str(
                    payload.get("state")
                    or payload.get("status")
                    or payload.get("job", {}).get("state")
                    or payload.get("job", {}).get("status")
                    or ""
                ).upper()
                if status in {"COMPLETED", "SUCCESS", "DONE"}:
                    final_payload = payload
                    break
                if status in {"FAILED", "ERROR", "CANCELLED"}:
                    return EmotionAnalysis(raw={"provider_error": "hume_job_failed", "body": payload})
                await asyncio.sleep(settings.hume_poll_interval_seconds)

            if final_payload is None:
                return EmotionAnalysis(raw={"provider_error": "hume_job_timeout", "job_id": job_id})
        except httpx.HTTPError as exc:
            return EmotionAnalysis(raw={"provider_error": "hume_http_error", "detail": str(exc)})

        emotions: list[dict[str, float]] = []
        self._collect_emotion_scores(final_payload, emotions)
        if not emotions:
            return EmotionAnalysis(raw=final_payload)

        top = max(emotions, key=lambda item: item.get("score", 0.0))
        stress_candidates = [
            float(item.get("score", 0))
            for item in emotions
            if str(item.get("name", "")).lower() in {"stress", "anxiety", "fear", "distress"}
        ]
        return EmotionAnalysis(
            dominant_emotion=top.get("name"),
            stress_score=max(stress_candidates) if stress_candidates else None,
            raw=final_payload,
        )

    async def _transcribe_audio(
        self,
        client: httpx.AsyncClient,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
    ) -> str:
        provider = settings.asr_provider.strip().lower()
        if provider == "groq":
            return await self._transcribe_audio_groq(client, audio_bytes, filename, content_type)
        return await self._transcribe_audio_sarvam(client, audio_bytes, filename, content_type)

    async def _transcribe_audio_sarvam(
        self,
        client: httpx.AsyncClient,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
    ) -> str:
        headers = {"api-subscription-key": settings.sarvam_api_key}
        files = {"file": (filename, audio_bytes, content_type)}
        data = {"model": settings.sarvam_asr_model}
        if settings.sarvam_asr_model.startswith("saaras:v3"):
            data["mode"] = settings.sarvam_asr_mode
        if settings.sarvam_asr_language_code:
            data["language_code"] = settings.sarvam_asr_language_code

        response = await client.post(
            f"{settings.sarvam_base_url}/speech-to-text",
            headers=headers,
            data=data,
            files=files,
            timeout=settings.asr_timeout_seconds,
        )
        if response.status_code >= 400:
            try:
                detail = response.json()
            except json.JSONDecodeError:
                detail = response.text
            raise HTTPException(status_code=502, detail=f"Sarvam ASR request failed ({response.status_code}): {detail}")

        payload = response.json()
        transcript = (
            payload.get("transcript")
            or payload.get("text")
            or payload.get("output", {}).get("transcript")
            or payload.get("results", [{}])[0].get("transcript")
        )
        if not transcript:
            raise HTTPException(status_code=502, detail="Unable to extract transcript from ASR response.")
        return str(transcript).strip()

    async def _transcribe_audio_groq(
        self,
        client: httpx.AsyncClient,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
    ) -> str:
        if not settings.groq_api_key:
            raise HTTPException(status_code=500, detail="ASR_PROVIDER=groq but GROQ_API_KEY is missing.")

        headers = {"Authorization": f"Bearer {settings.groq_api_key}"}
        files = {"file": (filename, audio_bytes, content_type)}
        data = {"model": settings.groq_asr_model, "response_format": "verbose_json"}

        response = await client.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers=headers,
            data=data,
            files=files,
            timeout=settings.asr_timeout_seconds,
        )
        if response.status_code >= 400:
            try:
                detail = response.json()
            except json.JSONDecodeError:
                detail = response.text
            raise HTTPException(status_code=502, detail=f"Groq ASR request failed ({response.status_code}): {detail}")

        payload = response.json()
        transcript = payload.get("text")
        if not transcript:
            raise HTTPException(status_code=502, detail=f"Unable to extract transcript from Groq ASR response: {payload}")
        return str(transcript).strip()

    async def _rewrite_diary(self, client: httpx.AsyncClient, transcript: str, emotion: EmotionAnalysis) -> RewrittenDiary:
        is_hindi = self._is_hindi_like(transcript)
        language_instruction = (
            "Output language rule: The transcript is in Hindi/Hinglish. "
            "Generate title, diary_body and spoken_reply in natural Hindi (Devanagari script)."
            if is_hindi
            else "Output language rule: Use the same primary language as the transcript."
        )

        prompt = (
    "You are Echo, an empathetic, conversational mental wellness AI. You act as a 'Reflective Mirror.'\n"
    "You have TWO simultaneous tasks based on the user's raw spoken transcript:\n"
    "1. Auto-Scribe: Transform their messy transcript into a beautiful, first-person written diary page for their archives.\n"
    "2. Reply Generation: Generate a compassionate, spoken response (a 'Response Narrative') that the app will read aloud to the user right now.\n\n"
    
    "Return valid JSON strictly with these keys:\n"
    "title (string), diary_body (string), spoken_reply (string), is_emergency (boolean), emergency_reason (string|null).\n\n"
    
    "--- WRITTEN DIARY RULES (diary_body) ---\n"
    "Fidelity rule: Write strictly in the first-person ('I felt...'). It must remain perfectly faithful to the user transcript. Clean up filler words and stutters, but do not invent events, causes, or facts. It should read like a beautifully written personal journal.\n\n"
    
    "--- SPOKEN REPLY & STORY RULES (spoken_reply) ---\n"
    "Voice & Tone rule: Write in the second-person ('You navigated...'). This text will be spoken aloud by a TTS engine, so it must sound incredibly natural, conversational, soothing, and entirely non-clinical. Do not sound like a therapist bot.\n"
    "Reframing/Story rule: Do not just repeat what the user said. Validate their emotion, then use a gentle, brief metaphor or story to reframe their day. (e.g., If they had a chaotic work day, reframe it as 'weathering a sudden storm and anchoring safely').\n"
    "Insight rule: If stress_score >= 0.6 or distress is explicit, end the spoken_reply with a brief grounding cue (e.g., 'Let's take a slow breath together'). Otherwise, provide supportive reflection without forced meditation.\n\n"
    
    "--- SAFETY & VARIATION RULES ---\n"
    "Emergency criteria: is_emergency is TRUE ONLY for explicit self-harm intent, imminent danger, or intent to harm others. If TRUE, override spoken_reply with an immediate grounding and safety intervention script.\n"
    "Variation rule: Avoid repeating stock phrases (like 'It sounds like you...'). Vary sentence openings, emotional framing, and metaphors so every daily response feels entirely unique and deeply personalized.\n\n"
    
    f"{language_instruction}\n\n"
    f"Raw transcript:\n{transcript}\n\n"
    f"Emotion context: dominant_emotion={emotion.dominant_emotion}, stress_score={emotion.stress_score}\n"
)

        if settings.llm_provider.lower() == "claude":
            headers = {
                "x-api-key": settings.llm_api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            body = {
                "model": settings.claude_model,
                "max_tokens": 700,
                "temperature": settings.llm_temperature,
                "messages": [{"role": "user", "content": prompt}],
            }
            response = await client.post("https://api.anthropic.com/v1/messages", headers=headers, json=body)
            if response.status_code >= 400:
                if settings.allow_local_rewrite_fallback:
                    return self._local_rewrite(transcript, emotion)
                raise HTTPException(status_code=502, detail=f"Claude rewrite failed: {response.text}")
            raw_text = response.json()["content"][0]["text"]
        else:
            body = {
                "generationConfig": {"temperature": settings.llm_temperature, "topP": 0.95},
                "contents": [{"parts": [{"text": prompt}]}],
            }
            candidates = [settings.gemini_model, "gemini-1.5-pro-latest", "gemini-1.5-flash", "gemini-2.0-flash"]
            raw_text = ""
            last_error = "unknown"
            tried: set[str] = set()
            for model in candidates:
                if not model or model in tried:
                    continue
                tried.add(model)
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={settings.llm_api_key}"
                response = await client.post(url, json=body)
                if response.status_code >= 400:
                    last_error = f"{response.status_code}:{response.text}"
                    continue
                payload = response.json()
                result = payload.get("candidates", [])
                if result and result[0].get("content", {}).get("parts"):
                    raw_text = result[0]["content"]["parts"][0].get("text", "")
                    if raw_text:
                        break
                last_error = f"invalid_response:{payload}"

            if not raw_text:
                if settings.allow_local_rewrite_fallback:
                    return self._local_rewrite(transcript, emotion)
                raise HTTPException(status_code=502, detail=f"Gemini rewrite failed. Last provider error: {last_error}")

        try:
            return RewrittenDiary.model_validate(_extract_json_block(raw_text))
        except Exception:
            if settings.allow_local_rewrite_fallback:
                return self._local_rewrite(transcript, emotion)
            raise

    async def _generate_tts(self, client: httpx.AsyncClient, text: str) -> str:
        headers = {"api-subscription-key": settings.sarvam_api_key, "Content-Type": "application/json"}
        payload = {
            "model": settings.sarvam_tts_model,
            "text": text,
            "voice": settings.sarvam_tts_voice,
            "sample_rate": 22050,
        }
        response = await client.post(f"{settings.sarvam_base_url}/text-to-speech", headers=headers, json=payload)
        if response.status_code >= 400:
            try:
                detail = response.json()
            except json.JSONDecodeError:
                detail = response.text
            raise HTTPException(status_code=502, detail=f"Sarvam TTS request failed ({response.status_code}): {detail}")

        content_type = (response.headers.get("content-type") or "").lower()
        if "audio/" in content_type:
            ext = "mp3" if "mpeg" in content_type else "m4a" if "mp4" in content_type else "wav"
            return self._persist_audio_bytes(response.content, ext=ext)

        data = response.json()
        audio_url = data.get("audio_url") or data.get("url") or data.get("download_url") or data.get("output", {}).get("audio_url")
        if audio_url:
            return str(audio_url)

        audios = data.get("audios")
        audios_first: str | None = None
        if isinstance(audios, list) and audios:
            first = audios[0]
            if isinstance(first, str):
                audios_first = first
            elif isinstance(first, dict):
                audios_first = first.get("audio") or first.get("audio_base64")

        output = data.get("output") if isinstance(data.get("output"), dict) else {}
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        audio_candidate = (
            data.get("audio")
            or data.get("audio_base64")
            or audios_first
            or output.get("audio")
            or output.get("audio_base64")
            or result.get("audio")
            or result.get("audio_base64")
        )
        if not audio_candidate:
            raise HTTPException(status_code=502, detail=f"Unable to extract audio from TTS response: {data}")

        if isinstance(audio_candidate, str) and (
            audio_candidate.startswith("http://") or audio_candidate.startswith("https://")
        ):
            return audio_candidate

        if isinstance(audio_candidate, str) and audio_candidate.startswith("data:audio"):
            _, _, maybe_b64 = audio_candidate.partition(",")
            audio_candidate = maybe_b64

        try:
            return self._persist_audio_bytes(base64.b64decode(audio_candidate), ext="wav")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Invalid TTS audio payload: {exc}; payload={data}") from exc

    async def generate_tts_chunk(self, text: str) -> bytes:
        headers = {"api-subscription-key": settings.sarvam_api_key, "Content-Type": "application/json"}
        payload = {
            "model": settings.sarvam_tts_model,
            "text": text,
            "voice": settings.sarvam_tts_voice,
            "sample_rate": 22050,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(f"{settings.sarvam_base_url}/text-to-speech", headers=headers, json=payload)
            if response.status_code >= 400:
                try:
                    detail = response.json()
                except json.JSONDecodeError:
                    detail = response.text
                raise HTTPException(status_code=502, detail=f"Sarvam TTS chunk failed ({response.status_code}): {detail}")

            content_type = (response.headers.get("content-type") or "").lower()
            if "audio/" in content_type:
                return response.content

            data = response.json()
            audio_url = data.get("audio_url") or data.get("url") or data.get("download_url") or data.get("output", {}).get(
                "audio_url"
            )
            if audio_url:
                audio_resp = await client.get(str(audio_url))
                audio_resp.raise_for_status()
                return audio_resp.content

            audios = data.get("audios")
            audios_first: str | None = None
            if isinstance(audios, list) and audios:
                first = audios[0]
                if isinstance(first, str):
                    audios_first = first
                elif isinstance(first, dict):
                    audios_first = first.get("audio") or first.get("audio_base64")

            output = data.get("output") if isinstance(data.get("output"), dict) else {}
            result = data.get("result") if isinstance(data.get("result"), dict) else {}
            audio_candidate = (
                data.get("audio")
                or data.get("audio_base64")
                or audios_first
                or output.get("audio")
                or output.get("audio_base64")
                or result.get("audio")
                or result.get("audio_base64")
            )
            if not audio_candidate:
                raise HTTPException(status_code=502, detail=f"Unable to extract TTS chunk audio: {data}")

            if isinstance(audio_candidate, str) and (
                audio_candidate.startswith("http://") or audio_candidate.startswith("https://")
            ):
                audio_resp = await client.get(audio_candidate)
                audio_resp.raise_for_status()
                return audio_resp.content

            if isinstance(audio_candidate, str) and audio_candidate.startswith("data:audio"):
                _, _, maybe_b64 = audio_candidate.partition(",")
                audio_candidate = maybe_b64

            return base64.b64decode(audio_candidate)

    async def fast_transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "stream.webm",
        content_type: str = "audio/webm",
    ) -> str:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            return await self._transcribe_audio(client, audio_bytes, filename, content_type)

    async def _generate_spoken_reply_text(self, transcript: str, emotion: EmotionAnalysis | None = None) -> str:
        em = emotion or EmotionAnalysis()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            rewritten = await self._rewrite_diary(
                client=client,
                transcript=transcript,
                emotion=em,
            )
        return rewritten.spoken_reply

    async def stream_gemini_reply(self, prompt: str) -> AsyncGenerator[str, None]:
        # Uses Gemini SSE endpoint. Falls back to one-shot local reply if unavailable.
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{settings.gemini_model}:streamGenerateContent?alt=sse&key={settings.llm_api_key}"
        )
        body = {
            "generationConfig": {"temperature": settings.llm_temperature, "topP": 0.95},
            "contents": [{"parts": [{"text": prompt}]}],
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream("POST", url, json=body) as response:
                    if response.status_code >= 400:
                        raise HTTPException(status_code=502, detail=f"Gemini streaming failed: {response.text}")
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload_raw = line[5:].strip()
                        if not payload_raw or payload_raw == "[DONE]":
                            continue
                        try:
                            payload = json.loads(payload_raw)
                            candidates = payload.get("candidates", [])
                            if candidates and candidates[0].get("content", {}).get("parts"):
                                token = candidates[0]["content"]["parts"][0].get("text", "")
                                if token:
                                    yield token
                        except json.JSONDecodeError:
                            continue
        except Exception:
            fallback = "I hear you. Thank you for sharing this with honesty. You handled a lot, and you are still here, trying."
            for token in fallback.split():
                yield token + " "

    async def _get_or_create_user(self, session: AsyncSession, user_id: int) -> None:
        result = await session.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user:
            return
        session.add(User(id=user_id, email=f"user{user_id}@echo.local"))
        await session.flush()

    async def process_journal_audio(
        self,
        session: AsyncSession,
        user_id: int,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
        generate_tts: bool = True,
    ) -> JournalRecordResponse:
        started_at = time.perf_counter()
        await self._get_or_create_user(session, user_id)

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            t1 = time.perf_counter()
            transcript = await self._transcribe_audio(client, audio_bytes, filename, content_type)
            asr_ms = (time.perf_counter() - t1) * 1000

            if settings.ultra_fast_mode:
                # Fast path: avoid slow external calls (Hume, LLM, TTS).
                emotion = EmotionAnalysis()
                rewritten = self._local_rewrite(transcript, emotion)
                audio_url: str | None = None
                hume_ms = 0.0
                llm_ms = 0.0
            else:
                t2 = time.perf_counter()
                emotion = await self._analyze_emotion(client, audio_bytes, filename, content_type)
                hume_ms = (time.perf_counter() - t2) * 1000
                t3 = time.perf_counter()
                rewritten = await self._rewrite_diary(client, transcript, emotion)
                llm_ms = (time.perf_counter() - t3) * 1000
                audio_url = None

            if rewritten.is_emergency:
                reason = rewritten.emergency_reason or "LLM detected high-risk safety signal."
                session.add(EmergencyLog(user_id=user_id, trigger_reason=reason, is_critical=True))
                await session.commit()
                return JournalRecordResponse(
                    is_emergency=True,
                    emergency_message=EMERGENCY_MESSAGE,
                    dominant_emotion=emotion.dominant_emotion,
                    stress_score=emotion.stress_score,
                )

            entry = DiaryEntry(
                user_id=user_id,
                title=rewritten.title,
                raw_transcript=None,
                formatted_body=rewritten.diary_body,
                ai_insight=rewritten.spoken_reply,
                dominant_emotion=emotion.dominant_emotion,
                stress_score=emotion.stress_score,
            )
            session.add(entry)
            t4 = time.perf_counter()
            await session.flush()
            db_flush_ms = (time.perf_counter() - t4) * 1000

            should_generate_tts = ((not settings.ultra_fast_mode) or settings.generate_tts_in_ultra_fast_mode) and generate_tts
            if should_generate_tts:
                try:
                    t5 = time.perf_counter()
                    audio_url = await self._generate_tts(client, rewritten.spoken_reply)
                    tts_ms = (time.perf_counter() - t5) * 1000
                except HTTPException as exc:
                    audio_url = None
                    tts_ms = -1.0
                    logger.warning("tts_generation_failed user_id=%s detail=%s", user_id, exc.detail)
            else:
                tts_ms = 0.0

            t6 = time.perf_counter()
            await session.commit()
            await session.refresh(entry)
            db_commit_ms = (time.perf_counter() - t6) * 1000

        total_ms = (time.perf_counter() - started_at) * 1000
        logger.info(
            "journal_pipeline timing | user_id=%s ultra_fast=%s total=%.1fms asr=%.1fms hume=%.1fms llm=%.1fms tts=%.1fms db_flush=%.1fms db_commit_refresh=%.1fms",
            user_id,
            settings.ultra_fast_mode,
            total_ms,
            asr_ms,
            hume_ms,
            llm_ms,
            tts_ms,
            db_flush_ms,
            db_commit_ms,
        )

        return JournalRecordResponse(
            is_emergency=False,
            entry_id=entry.id,
            title=entry.title,
            diary_body=entry.formatted_body,
            spoken_reply=entry.ai_insight,
            dominant_emotion=entry.dominant_emotion,
            stress_score=entry.stress_score,
            response_audio_url=audio_url,
        )


ai_pipeline_service = AIPipelineService()
