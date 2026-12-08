"""ElevenLabs Speech-to-Text (scribe_v1) and Flash TTS (eleven_flash_v2_5) integration."""
import os
import ssl
from typing import Any, Dict, Optional

import httpx

ELEVENLABS_BASE_URL = os.getenv("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io").rstrip("/")
ELEVENLABS_STT_MODEL = os.getenv("ELEVENLABS_STT_MODEL", "scribe_v1")
ELEVENLABS_TTS_MODEL = os.getenv("ELEVENLABS_TTS_MODEL", "eleven_flash_v2_5")
DEFAULT_ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")


class VoiceServiceError(Exception):
    """Structured error raised by ElevenLabs voice operations."""

    def __init__(self, detail: str, status_code: int = 502):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def get_elevenlabs_api_key() -> str:
    """Read ELEVENLABS_API_KEY strictly from the environment."""
    return os.getenv("ELEVENLABS_API_KEY", "").strip()


def _require_api_key() -> str:
    key = get_elevenlabs_api_key()
    if not key:
        raise VoiceServiceError(
            "ELEVENLABS_API_KEY is not configured in environment variables.",
            status_code=503,
        )
    return key


async def transcribe_audio_elevenlabs(
    audio_bytes: bytes,
    filename: str = "dictation.webm",
    content_type: str = "audio/webm",
    language_code: Optional[str] = "eng",
    http_client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Send recorded audio bytes to ElevenLabs Speech-to-Text (scribe_v1)."""
    if not audio_bytes:
        raise VoiceServiceError("Audio payload is empty.", status_code=400)
    api_key = _require_api_key()
    url = f"{ELEVENLABS_BASE_URL}/v1/speech-to-text"
    headers = {"xi-api-key": api_key}
    data: Dict[str, str] = {"model_id": ELEVENLABS_STT_MODEL}
    if language_code:
        data["language_code"] = language_code
    files = {"file": (filename or "dictation.webm", audio_bytes, content_type or "audio/webm")}

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=30.0, verify=ssl.create_default_context())
    try:
        resp = await client.post(url, headers=headers, data=data, files=files, timeout=30.0)
    except httpx.HTTPError as exc:
        raise VoiceServiceError(f"ElevenLabs STT request failed: {type(exc).__name__}", status_code=502) from exc
    finally:
        if own_client:
            await client.aclose()

    if resp.status_code >= 400:
        raise VoiceServiceError(
            f"ElevenLabs STT returned HTTP {resp.status_code}.",
            status_code=502 if resp.status_code >= 500 else resp.status_code,
        )

    payload = resp.json()
    text = (payload.get("text") or "").strip() if isinstance(payload, dict) else ""
    return {
        "text": text,
        "language_code": payload.get("language_code", language_code) if isinstance(payload, dict) else language_code,
        "model_id": ELEVENLABS_STT_MODEL,
        "provider": "elevenlabs",
    }


async def synthesize_tts_elevenlabs(
    text: str,
    voice_id: Optional[str] = None,
    output_format: str = "mp3_44100_128",
    http_client: Optional[httpx.AsyncClient] = None,
) -> bytes:
    """Synthesize low-latency speech audio using ElevenLabs Flash v2.5."""
    clean = (text or "").strip()
    if not clean:
        raise VoiceServiceError("Alert or speech text must not be empty.", status_code=400)
    api_key = _require_api_key()
    vid = (voice_id or DEFAULT_ELEVENLABS_VOICE_ID).strip() or DEFAULT_ELEVENLABS_VOICE_ID
    url = f"{ELEVENLABS_BASE_URL}/v1/text-to-speech/{vid}/stream"
    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    body = {
        "text": clean[:1200],
        "model_id": ELEVENLABS_TTS_MODEL,
        "voice_settings": {
            "stability": 0.55,
            "similarity_boost": 0.75,
        },
    }

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0, verify=ssl.create_default_context())
    try:
        resp = await client.post(
            url,
            headers=headers,
            params={"output_format": output_format},
            json=body,
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise VoiceServiceError(f"ElevenLabs TTS request failed: {type(exc).__name__}", status_code=502) from exc
    finally:
        if own_client:
            await client.aclose()

    if resp.status_code >= 400:
        raise VoiceServiceError(
            f"ElevenLabs TTS returned HTTP {resp.status_code}.",
            status_code=502 if resp.status_code >= 500 else resp.status_code,
        )
    if not resp.content:
        raise VoiceServiceError("ElevenLabs TTS returned empty audio.", status_code=502)
    return resp.content
