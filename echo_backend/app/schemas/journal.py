from datetime import datetime

from pydantic import BaseModel, Field


class EmotionAnalysis(BaseModel):
    dominant_emotion: str | None = None
    stress_score: float | None = None
    raw: dict | None = None


class RewrittenDiary(BaseModel):
    title: str = Field(..., max_length=255)
    diary_body: str
    spoken_reply: str
    is_emergency: bool = False
    emergency_reason: str | None = None


class JournalRecordResponse(BaseModel):
    is_emergency: bool
    emergency_message: str | None = None
    entry_id: int | None = None
    title: str | None = None
    diary_body: str | None = None
    spoken_reply: str | None = None
    dominant_emotion: str | None = None
    stress_score: float | None = None
    response_audio_url: str | None = None


class DiaryEntryOut(BaseModel):
    id: int
    user_id: int
    title: str
    formatted_body: str
    ai_insight: str
    dominant_emotion: str | None
    stress_score: float | None
    created_at: datetime

    model_config = {"from_attributes": True}


class DiaryEntryListResponse(BaseModel):
    entries: list[DiaryEntryOut]
