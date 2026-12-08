"""Automated unit and integration tests for CHAKRA ElevenLabs voice, Gemini structuring, and HUD contracts."""
import base64
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import clinical_pipeline as cp
import voice_service as vs
from v2_isolated_app import FRAME, main

ROOT = Path(__file__).resolve().parents[1]
CLIENT = TestClient(main.app)
OPERATOR = {"x-goog-iap-jwt-assertion": "operator"}
CLINICIAN = {"x-goog-iap-jwt-assertion": "clinician"}


def _start_room():
    code = CLIENT.post("/api/v2/rooms", headers=OPERATOR).json()["code"]
    assert CLIENT.post(
        f"/api/v2/rooms/{code}/patient-consent",
        headers=CLINICIAN,
        json={"aware_of_procedure": True, "consent_data_sharing": True},
    ).status_code == 200
    assert CLIENT.post(f"/api/v2/rooms/{code}/doctor-start", headers=CLINICIAN).status_code == 200
    return code


def test_health_endpoint():
    resp = CLIENT.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["service"] == "chakra-clinical-hud"
    assert "elevenlabs_configured" in body
    assert "gemini_configured" in body


def test_demo_analyze_polyp_detection_payload_formatting():
    code = _start_room()
    resp = CLIENT.post(
        "/api/demo/analyze",
        headers=CLINICIAN,
        json={"room_code": code, "frame_index": 0},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["mode"] == "sample_demo"
    assert data["inference_status"] == "inference"
    assert data["count"] == 1
    assert data["alert_recommended"] is True
    assert "Polyp detected" in data["alert_text"]

    det = data["detections"][0]
    assert 0.45 <= det["conf"] <= 1.0
    box = det["box"]
    assert isinstance(box, list) and len(box) == 4
    assert box[2] > box[0] and box[3] > box[1]
    assert det["location"] == "Sigmoid colon"
    assert det["paris_classification"] == "0-Is"
    assert det["estimated_size_mm"] == 8.0

    raw_img = base64.b64decode(data["overlay_jpg_b64"])
    assert raw_img.startswith(b"\xff\xd8\xff")
    assert len(main.ROOMS[code]["findings"]) == 1


def test_voice_transcribe_with_mocked_elevenlabs_and_gemini(monkeypatch):
    code = _start_room()
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-elevenlabs-key")

    captured = {}

    async def fake_post(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs.get("headers")
        captured["data"] = kwargs.get("data")
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "text": "BBPS right 3 transverse 3 left 2, 8 mm Paris 0-Is polyp in sigmoid colon, cold snare polypectomy.",
                "language_code": "eng",
            },
        )

    fake_gemini = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                text=json.dumps({
                    "polyp_location": "Sigmoid colon",
                    "polyp_size_mm": 8.0,
                    "paris_classification": "0-Is",
                    "resection_method": "Cold snare polypectomy",
                    "bbps_right": 3,
                    "bbps_transverse": 3,
                    "bbps_left": 2,
                    "notes": "8 mm Paris 0-Is sigmoid polyp resected via cold snare polypectomy; BBPS 3-3-2.",
                })
            )
        )
    )
    monkeypatch.setattr(main.HTTP_CLIENT, "post", fake_post)
    monkeypatch.setattr(cp, "client", fake_gemini)

    resp = CLIENT.post(
        "/api/voice/transcribe",
        headers=CLINICIAN,
        data={"room_code": code, "language_code": "eng"},
        files={"file": ("dictation.webm", b"WEBM_MOCK_BYTES", "audio/webm")},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert captured["url"].endswith("/v1/speech-to-text")
    assert captured["headers"]["xi-api-key"] == "test-elevenlabs-key"
    assert captured["data"]["model_id"] == "scribe_v1"

    structured = body["structured_report"]
    assert structured["extractor_source"] == "gemini"
    assert structured["polyp_location"] == "Sigmoid colon"
    assert structured["polyp_size_mm"] == 8.0
    assert structured["paris_classification"] == "0-Is"
    assert structured["resection_method"] == "Cold snare polypectomy"
    assert structured["bbps_right"] == 3
    assert structured["bbps_transverse"] == 3
    assert structured["bbps_left"] == 2

    room = main.ROOMS[code]
    assert room["bbps_scores"] == {"right": 3, "transverse": 3, "left": 2}
    assert room["suspected_location"] == "Sigmoid colon"
    assert room["max_mm"] == 8.0
    assert len(room["structured_notes"]) == 1


def test_voice_transcribe_missing_key_returns_503(monkeypatch):
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    resp = CLIENT.post(
        "/api/voice/transcribe",
        headers=CLINICIAN,
        files={"file": ("dictation.webm", b"AUDIO", "audio/webm")},
    )
    assert resp.status_code == 503
    assert "ELEVENLABS_API_KEY" in resp.json()["detail"]


def test_voice_alert_streams_mocked_elevenlabs_flash_tts(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-elevenlabs-key")
    captured = {}

    async def fake_post(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs.get("headers")
        captured["json"] = kwargs.get("json")
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            content=b"ID3MOCKMP3AUDIO",
        )

    monkeypatch.setattr(main.HTTP_CLIENT, "post", fake_post)
    resp = CLIENT.post(
        "/api/voice/alert",
        headers=CLINICIAN,
        json={"text": "Polyp detected, high confidence. Patient: John Doe."},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("audio/mpeg")
    assert resp.headers["x-voice-provider"] == "elevenlabs"
    assert resp.headers["x-voice-model"] == "eleven_flash_v2_5"
    assert resp.content == b"ID3MOCKMP3AUDIO"
    assert captured["json"]["model_id"] == "eleven_flash_v2_5"
    assert "John Doe" not in captured["json"]["text"]


def test_voice_alert_missing_key_returns_503(monkeypatch):
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    resp = CLIENT.post(
        "/api/voice/alert",
        headers=CLINICIAN,
        json={"text": "Polyp detected, high confidence."},
    )
    assert resp.status_code == 503


def test_voice_qa_with_gemini_and_flash_tts(monkeypatch):
    code = _start_room()
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-elevenlabs-key")

    fake_gemini = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                text="Bowel prep is documented; pathology remains pending histopathology."
            )
        )
    )
    monkeypatch.setattr(cp, "client", fake_gemini)

    async def fake_post(url, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), content=b"MP3QA")

    monkeypatch.setattr(main.HTTP_CLIENT, "post", fake_post)
    resp = CLIENT.post(
        "/api/voice/qa",
        headers=CLINICIAN,
        json={"room_code": code, "question": "What is the pathology status?", "speak": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert "pathology" in body["answer"].lower()
    assert body["source"] == "gemini"
    assert body["tts_provider"] == "elevenlabs"
    assert base64.b64decode(body["audio_b64"]) == b"MP3QA"


def test_gemini_structured_json_schema_validation_and_fallback(monkeypatch):
    # Valid schema model check
    parsed_model = cp.StructuredColonoscopyFields(
        polyp_location="Cecum",
        polyp_size_mm=6.5,
        paris_classification="0-IIa",
        resection_method="Cold snare polypectomy",
        bbps_right=3,
        bbps_transverse=3,
        bbps_left=3,
        notes="Flat elevated cecal polyp removed cleanly.",
    )
    assert parsed_model.polyp_size_mm == 6.5

    # Fallback when Gemini is unavailable
    monkeypatch.setattr(cp, "client", None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    offline = cp.extract_structured_report_fields(
        "BBPS right 3 transverse 2 left 2; 9 mm Paris 0-Is lesion in ascending colon, hot snare polypectomy."
    )
    assert offline["extractor_source"] == "local_rules"
    assert offline["polyp_location"] == "Ascending colon"
    assert offline["polyp_size_mm"] == 9.0
    assert offline["paris_classification"] == "0-Is"
    assert offline["resection_method"] == "Hot snare polypectomy"
    assert offline["bbps_right"] == 3 and offline["bbps_transverse"] == 2 and offline["bbps_left"] == 2

    # Resilient fallback when Gemini returns malformed JSON
    bad_gemini = SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **kwargs: SimpleNamespace(text="{not-json"))
    )
    monkeypatch.setattr(cp, "client", bad_gemini)
    recovered = cp.extract_structured_report_fields("7 mm Paris 0-IIa polyp in rectum, EMR.")
    assert recovered["extractor_source"] == "local_rules"
    assert recovered["polyp_location"] == "Rectum"
    assert recovered["polyp_size_mm"] == 7.0
    assert recovered["paris_classification"] == "0-IIa"
    assert recovered["resection_method"] == "Endoscopic mucosal resection (EMR)"


def test_ui_has_no_red_colors_or_legacy_mentions():
    ui_files = [
        "doctor.html",
        "admin.html",
        "phone.html",
        "judge/index.html",
        "judge/login.html",
        "static/operation-feedback.js",
        "GUEST-VERIFICATION.md",
    ]
    forbidden_colors = ("--red", "#dc2626", "#ef4444", "#fee2e2", "#991b1b", "#7f1d1d", "#fecaca", "#8d1d16", "#fcebec", "#ff9a83")
    for rel in ui_files:
        text = (ROOT / rel).read_text(encoding="utf-8").lower()
        assert "external dictation" not in text, f"Legacy dictation reference found in {rel}"
        for col in forbidden_colors:
            assert col not in text, f"Forbidden red color token {col} found in {rel}"


@pytest.mark.skipif(not os.getenv("ELEVENLABS_API_KEY"), reason="ELEVENLABS_API_KEY not set for live smoke test")
def test_live_elevenlabs_flash_tts_smoke():
    import asyncio
    audio = asyncio.run(vs.synthesize_tts_elevenlabs("Polyp detected, high confidence."))
    assert len(audio) > 100
