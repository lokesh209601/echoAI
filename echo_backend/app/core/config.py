from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False)

    app_name: str = "Echo - AI Conversational Mental Wellness Diary"
    app_version: str = "1.0.0"
    debug: bool = False

    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/echo_db",
        alias="DATABASE_URL",
    )

    hume_api_key: str = Field(default="", alias="HUME_API_KEY")
    hume_base_url: str = Field(default="https://api.hume.ai/v0", alias="HUME_BASE_URL")
    hume_poll_interval_seconds: float = Field(default=1.5, alias="HUME_POLL_INTERVAL_SECONDS")
    hume_max_poll_attempts: int = Field(default=20, alias="HUME_MAX_POLL_ATTEMPTS")

    sarvam_api_key: str = Field(default="", alias="SARVAM_API_KEY")
    sarvam_base_url: str = Field(default="https://api.sarvam.ai", alias="SARVAM_BASE_URL")
    sarvam_asr_model: str = Field(default="saaras:v3", alias="SARVAM_ASR_MODEL")
    sarvam_asr_mode: str = Field(default="transcribe", alias="SARVAM_ASR_MODE")
    sarvam_asr_language_code: str | None = Field(default=None, alias="SARVAM_ASR_LANGUAGE_CODE")
    sarvam_tts_model: str = Field(default="bulbul:v3", alias="SARVAM_TTS_MODEL")
    sarvam_tts_voice: str = Field(default="anushka", alias="SARVAM_TTS_VOICE")

    asr_provider: str = Field(default="sarvam", alias="ASR_PROVIDER")
    asr_timeout_seconds: float = Field(default=12.0, alias="ASR_TIMEOUT_SECONDS")
    groq_api_key: str = Field(default="", alias="GROQ_API_KEY")
    groq_asr_model: str = Field(default="whisper-large-v3-turbo", alias="GROQ_ASR_MODEL")

    llm_provider: str = Field(default="gemini", alias="LLM_PROVIDER")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    gemini_model: str = Field(default="gemini-1.5-pro-latest", alias="GEMINI_MODEL")
    claude_model: str = Field(default="claude-3-5-sonnet-20241022", alias="CLAUDE_MODEL")
    llm_temperature: float = Field(default=0.85, alias="LLM_TEMPERATURE")
    allow_local_rewrite_fallback: bool = Field(default=True, alias="ALLOW_LOCAL_REWRITE_FALLBACK")
    ultra_fast_mode: bool = Field(default=False, alias="ULTRA_FAST_MODE")
    generate_tts_in_ultra_fast_mode: bool = Field(default=False, alias="GENERATE_TTS_IN_ULTRA_FAST_MODE")

    # Local static serving path where generated TTS files are persisted.
    media_dir: str = Field(default="media", alias="MEDIA_DIR")
    media_url_prefix: str = Field(default="/media", alias="MEDIA_URL_PREFIX")

    http_timeout_seconds: float = Field(default=60.0, alias="HTTP_TIMEOUT_SECONDS")

    @field_validator("debug", mode="before")
    @classmethod
    def parse_debug_value(cls, value: object) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False

        normalized = str(value).strip().lower()
        if normalized in {"1", "true", "yes", "on", "debug", "dev", "development"}:
            return True
        if normalized in {"0", "false", "no", "off", "release", "prod", "production", ""}:
            return False
        return False


settings = Settings()
