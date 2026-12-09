# CHAKRA — AI-Assisted Colonoscopy Clinical Decision Support HUD

**Domain:** Health — Real-time AI colonoscopy polyp detection and sterile-field voice co-pilot.

---

## 1. Live Demo & Test Credentials

- **Live Deployed URL:** https://chakra-hud.onrender.com/
- **One-Click Judge Demo:** Open https://chakra-hud.onrender.com/ (or https://chakra-hud.onrender.com/v2/doctor?demo=1) and click **One-Click Judge Demo** to immediately run synthetic polyp detection, ElevenLabs Flash TTS audio alerts, and ElevenLabs Scribe voice dictation without uploading any medical files.
- **Local Guest Reviewer Credentials (when running `docker-compose.yml`):**
  - **Guest ID:** `guest`
  - **Password:** `chakra-demo`

---

## 2. Project Overview & Health Domain

Endoscopists performing colonoscopies operate in a sterile procedural field where both hands are occupied maneuvering the colonoscope and looking away from the primary monitor to type clinical notes increases fatigue and miss rates.

**CHAKRA** pairs real-time computer-aided polyp detection (CADe) with a **bidirectional hands-free voice co-pilot** and a non-red, high-contrast clinical HUD:
- **Zero-Lookaway Heads-Up Telemetry:** Real-time polyp candidate bounding overlays, confidence scoring, Boston Bowel Preparation Scale (BBPS) tracking, and withdrawal timer.
- **Clinician-in-the-Loop Safety:** All AI findings and draft narratives remain `PRELIMINARY` with `PENDING_HISTOPATHOLOGY` until explicit clinician review and attestation.
- **PHI Scrubbing:** Patient identifiers (names, phone numbers, MRNs, ABHA/ID patterns) are scrubbed before LLM structuring, TTS synthesis, or warehouse serialization.

---

## 3. ElevenLabs Integration (Sterile-Field Voice Co-Pilot)

CHAKRA integrates the official **ElevenLabs API** across the entire sterile-field clinical loop:

1. **Hands-Free Clinical Dictation (`POST /api/voice/transcribe` — ElevenLabs Scribe `scribe_v1`):**
   - Clinicians press and hold **Hold to Dictate / Voice Command** in the HUD to capture audio via `MediaRecorder`.
   - Audio is transcribed by **ElevenLabs Scribe (`scribe_v1`)**, scrubbed for PHI, and structured by **Gemini (`gemini-2.5-flash`)** into JSON report fields:
     - `polyp_location`
     - `polyp_size_mm`
     - `paris_classification` (e.g., `0-Is`, `0-IIa`)
     - `resection_method` (e.g., `Cold snare polypectomy`, `EMR`)
     - `bbps_right`, `bbps_transverse`, `bbps_left`
     - `notes`
   - Extracted fields auto-populate directly in the Doctor HUD without breaking sterile technique.

2. **Low-Latency Heads-Up Audio Alerts (`POST /api/voice/alert` — ElevenLabs Flash `eleven_flash_v2_5`):**
   - When **Audio Alerts: ON** is enabled in the HUD, newly detected polyps trigger a low-latency spoken alert (e.g., *"Polyp detected, high confidence. 8 millimeter sessile candidate in sigmoid colon."*) streamed as `audio/mpeg` from **ElevenLabs `eleven_flash_v2_5`**.
   - Alerts are throttled per detection window so clinicians stay eyes-on-scope without alert fatigue.

3. **Post-Procedure Voice Q&A (`POST /api/voice/qa` — Gemini + ElevenLabs Flash `eleven_flash_v2_5`):**
   - On the Report Review screen, clinicians can ask spoken or typed questions grounded strictly in the current procedure summary and hear spoken answers via ElevenLabs Flash TTS.

---

## 4. Architecture & Tech Stack

| Layer | Technology | Purpose |
|---|---|---|
| **Voice STT & TTS** | ElevenLabs API (`scribe_v1`, `eleven_flash_v2_5`) | Sterile-field speech transcription & ultra-low-latency audio alerts/Q&A (`voice_service.py`) |
| **Clinical Structuring & Q&A** | Google Gemini API (`google-genai`, `gemini-2.5-flash`) | Strict JSON schema extraction (`StructuredColonoscopyFields`), discharge drafting, grounded Q&A (`clinical_pipeline.py`) |
| **Vision Pipeline** | YOLOViT / Cloud Run GPU Worker + Synthetic Demo Mode | Real-time polyp candidate detection, WebSocket frame relay, and pre-loaded sample demo (`POST /api/demo/analyze`) |
| **Backend & API** | FastAPI, Uvicorn, Pydantic v2, HTTPX, Pillow | REST + WebSocket clinical room engine (`main.py`), role-gated access (`clinical_access.py`, `guest_review.py`) |
| **Clinical HUD Frontend** | Vanilla HTML5 / CSS3 / ES6 + Web Audio / MediaRecorder | Accessible non-red high-contrast HUD (`doctor.html`, `admin.html`, `phone.html`) |
| **Standards & Storage** | ABDM FHIR R4 `DiagnosticReport`, Google Cloud Storage, BigQuery | Interoperable report export and post-attestation quality metrics |
| **Deployment** | Docker, Render Blueprint (`render.yaml`), & Google Cloud Run | Stateless container listening on `$PORT` (`8080`) with `/health` probe |

---

## 5. How to Run Locally & Deploy to Cloud Run

### Prerequisites
- Python 3.12+
- Node.js 20+ (for JS unit tests)
- `ELEVENLABS_API_KEY` and `GEMINI_API_KEY` environment variables

### Environment Setup

```bash
cp .env.example .env
# Edit .env with your ELEVENLABS_API_KEY and GEMINI_API_KEY
```

All credentials are read strictly from environment variables (`ELEVENLABS_API_KEY`, `GEMINI_API_KEY`) and are never hardcoded.

### Run Locally (Python)

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt

# Start with Public Judge Demo Mode enabled on http://127.0.0.1:8080
# PowerShell:
$env:CHAKRA_PUBLIC_DEMO="1"
$env:ELEVENLABS_API_KEY="your_elevenlabs_api_key"
$env:GEMINI_API_KEY="your_gemini_api_key"
python -m uvicorn main:app --host 127.0.0.1 --port 8080
```

Open `http://127.0.0.1:8080` and click **One-Click Judge Demo**.

### Run with Docker (Cloud Run Container)

```bash
docker build -t chakra-hud .
docker run -p 8080:8080 \
  -e CHAKRA_PUBLIC_DEMO=1 \
  -e ELEVENLABS_API_KEY=your_elevenlabs_api_key \
  -e GEMINI_API_KEY=your_gemini_api_key \
  chakra-hud
```

### Deploy via Render Blueprint (`render.yaml`)

1. Connect your GitHub repository to [Render](https://render.com/) using **New + → Blueprint** (or deploy directly from [render.yaml](render.yaml)).
2. Set the secret environment variables in the Render dashboard (`ELEVENLABS_API_KEY`, `GEMINI_API_KEY`).
3. Render builds [Dockerfile](Dockerfile), checks `/health`, and serves the live clinical HUD with `CHAKRA_PUBLIC_DEMO=1`.

### Deploy to Google Cloud Run

```bash
gcloud run deploy chakra-hud \
  --source . \
  --region asia-south1 \
  --allow-unauthenticated \
  --set-env-vars CHAKRA_PUBLIC_DEMO=1 \
  --set-secrets ELEVENLABS_API_KEY=ELEVENLABS_API_KEY:latest,GEMINI_API_KEY=GEMINI_API_KEY:latest
```

---

## 6. How to Run Tests

Run the full automated backend and frontend-controller test suite:

```powershell
# Windows PowerShell
$env:PYTHONPATH = ".;tests"
$env:CHAKRA_VOICE_DEMO_ENABLED = "1"
$env:ENV = "development"
.\.venv\Scripts\python.exe -m pytest -v tests/test_voice_and_clinical.py tests/test_guest_reviewer.py tests/test_clinical_pipeline_isolated.py tests/test_v2_reliability_local.py
node --test tests/voice-control.test.cjs
```

```bash
# macOS / Linux
PYTHONPATH=.:tests CHAKRA_VOICE_DEMO_ENABLED=1 ENV=development \
  python -m pytest -v tests/test_voice_and_clinical.py tests/test_guest_reviewer.py tests/test_clinical_pipeline_isolated.py tests/test_v2_reliability_local.py
node --test tests/voice-control.test.cjs
```

See [TESTING.md](TESTING.md) for full automated test coverage and the usability test log template.

---

## 7. Team Members

- **[Team Member 1 Name]** — [LinkedIn URL](https://www.linkedin.com/in/placeholder-1)
- **[Team Member 2 Name]** — [LinkedIn URL](https://www.linkedin.com/in/placeholder-2)
- **[Team Member 3 Name]** — [LinkedIn URL](https://www.linkedin.com/in/placeholder-3)
- **[Team Member 4 Name]** — [LinkedIn URL](https://www.linkedin.com/in/placeholder-4)

---

## 8. AI Tools Used

- **Product AI Models & APIs:**
  - **ElevenLabs Scribe (`scribe_v1`)** — Clinical speech-to-text transcription.
  - **ElevenLabs Flash (`eleven_flash_v2_5`)** — Low-latency heads-up audio alerts and spoken Q&A responses.
  - **Google Gemini (`gemini-2.5-flash`)** — Structured JSON clinical report field extraction, bilingual draft narrative generation, and grounded post-procedure Q&A.
  - **YOLOViT / Segmentation Vision Pipeline** — Colonoscopy polyp candidate detection.
- **Development AI Assistants:**
  - Google Antigravity / Gemini coding assistants used for refactoring, ElevenLabs API integration, automated test authoring, and documentation.
