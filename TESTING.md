# CHAKRA Testing & Usability Verification

## 1. Automated Test Results

**Test Command (Python Backend & Contracts):**

```powershell
$env:PYTHONPATH = ".;tests"
$env:CHAKRA_VOICE_DEMO_ENABLED = "1"
$env:ENV = "development"
.\.venv\Scripts\python.exe -m pytest -v tests/test_voice_and_clinical.py tests/test_guest_reviewer.py tests/test_clinical_pipeline_isolated.py tests/test_v2_reliability_local.py
```

**Test Command (JavaScript Voice Controller):**

```powershell
node --test tests/voice-control.test.cjs
```

### Observed Summary (Latest Run)

| Suite | Passed | Failed | Skipped | Scope Verified |
|---|---:|---:|---:|---|
| `tests/test_voice_and_clinical.py` | 10 | 0 | 0 | `/health`, `/api/demo/analyze` payload format, mocked ElevenLabs `scribe_v1` STT (`/api/voice/transcribe`), mocked ElevenLabs `eleven_flash_v2_5` TTS (`/api/voice/alert`), post-procedure `/api/voice/qa`, Gemini structured JSON schema & fallback, zero red color tokens in HUD, **and live ElevenLabs Flash v2.5 TTS smoke test (`test_live_elevenlabs_flash_tts_smoke`)** |
| `tests/test_guest_reviewer.py` | 4 | 0 | 0 | Session auth, loopback/origin gates, private rooms & WebSockets, session expiry, unsigned preliminary reports |
| `tests/test_clinical_pipeline_isolated.py` | 44 | 0 | 0 | Explicit lexical & BBPS safety rules, PHI scrubbing, XML delimiter escaping, BigQuery attestation gates |
| `tests/test_v2_reliability_local.py` | 8 | 0 | 0 | Consent/role gates, preview vs inference boundaries, idempotent sign-off |
| `tests/voice-control.test.cjs` | 3 | 0 | 0 | Wake-word command matching, confirmation window, non-recursive note staging |

**Total Verified:** **66/66 Python tests passed** (in 6.76s with live `ELEVENLABS_API_KEY` set) + **3/3 JavaScript tests passed**.

> Note: `tests/test_v2_ui_fixture.py` and `tests/check_guest_browser.py` require `playwright` + Chromium when executed in a browser CI runner.

---

## 2. Live ElevenLabs Smoke Test (Optional)

To run the live ElevenLabs Flash TTS smoke test alongside the mocked suite:

```powershell
$env:ELEVENLABS_API_KEY = "<your-key>"
$env:PYTHONPATH = ".;tests"
$env:CHAKRA_VOICE_DEMO_ENABLED = "1"
$env:ENV = "development"
.\.venv\Scripts\python.exe -m pytest -v tests/test_voice_and_clinical.py
```

---

## 3. Real-User Usability Test Log Template

Log 3–5 end-to-end usability test runs with clinicians or testers using **One-Click Judge Demo**, **Hold to Dictate / Voice Command**, and **Audio Alerts: ON**:

| Run # | Tester Role / Environment | Task Tested | End-to-End Latency (ms) | Transcription Accuracy (1–5) | Structured Fields Populated Correctly? | Audio Alert Clarity (1–5) | Feedback & Action Items |
|---:|---|---|---:|---:|---|---|---|
| 1 | _e.g., Clinician / Chrome Desktop_ | _Judge Demo + Hold to Dictate + Alert_ | _TBD_ | _TBD_ | _Yes / Partial / No_ | _TBD_ | _TBD_ |
| 2 | _e.g., Judge / Edge Laptop_ | _Voice Dictation + Report Q&A_ | _TBD_ | _TBD_ | _Yes / Partial / No_ | _TBD_ | _TBD_ |
| 3 | _e.g., Tester / Mobile Browser_ | _One-Click Demo + Audio Alerts ON/OFF_ | _TBD_ | _TBD_ | _Yes / Partial / No_ | _TBD_ | _TBD_ |
| 4 | _Optional Run 4_ | _TBD_ | _TBD_ | _TBD_ | _TBD_ | _TBD_ | _TBD_ |
| 5 | _Optional Run 5_ | _TBD_ | _TBD_ | _TBD_ | _TBD_ | _TBD_ | _TBD_ |
