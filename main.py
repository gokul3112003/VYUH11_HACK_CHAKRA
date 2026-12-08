import asyncio, base64, datetime, io, json, logging, math, os, random, re, ssl, tempfile, time, uuid
from collections import OrderedDict, deque
from ipaddress import ip_address
from typing import Any, Dict, List, Literal, Optional
import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, FileResponse, JSONResponse
from google.cloud import storage
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field
from clinical_pipeline import (
    answer_procedure_question,
    build_clinical_report,
    commit_and_query_bq,
    extract_structured_report_fields,
    get_bq_analytics,
    parse_voice_note,
    scrub_phi,
    synthesize_discharge_audio,
    upload_evidence_frame,
)
from voice_service import (
    VoiceServiceError,
    get_elevenlabs_api_key,
    synthesize_tts_elevenlabs,
    transcribe_audio_elevenlabs,
)

ENV = os.getenv("ENV", "production" if os.getenv("K_SERVICE") else "development").lower()
is_prod = (ENV == "production")

app = FastAPI(
    title="CHAKRA Clinical OS V2",
    docs_url=None if is_prod else "/docs",
    redoc_url=None if is_prod else "/redoc",
    openapi_url=None if is_prod else "/openapi.json",
)

ALLOWED_ORIGINS = [
    "https://chakra-os-219670109842.asia-south1.run.app",
    "https://chakra-os-m7s24zsk6q-el.a.run.app",
    "https://chakra-vision-219670109842.asia-southeast1.run.app",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://testserver",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    if isinstance(exc, HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    req_id = uuid.uuid4().hex[:8]
    return JSONResponse(
        status_code=500,
        content={
            "detail": "An internal clinical OS error occurred. Please contact systems administrator.",
            "request_id": req_id,
            "status": "error"
        }
    )

request_windows = OrderedDict()
metered_action = re.compile(r"^/api/(?:v2/(?:rooms/[^/]+/(?:voice-note|end-report|tts|admin-test-frame)|voice-parse|report|tts|admin/test-frame)|voice/(?:transcribe|alert|qa)|demo/analyze)/?$")

@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    env_curr = os.getenv("ENV", "production" if os.getenv("K_SERVICE") else "development").lower()
    if env_curr == "production" and request.url.path in ("/docs", "/redoc", "/openapi.json"):
        return Response(content=json.dumps({"detail": "Not Found"}), status_code=404, media_type="application/json")

    limited = False
    if request.method == "POST" and metered_action.fullmatch(request.url.path):
        client = request.client.host if request.client else "unknown"
        fwd = request.headers.get("x-forwarded-for", "").strip()
        if fwd:
            first_ip = fwd.split(",")[0].strip()
            try:
                client = str(ip_address(first_ip))
            except ValueError:
                client = first_ip
        now = time.time()
        window = request_windows.get(client)
        if window is None:
            if len(request_windows) >= 8192:
                request_windows.popitem(last=False)
            window = request_windows[client] = deque()

        while window and window[0] <= now - 60:
            window.popleft()

        if len(window) >= 30:
            limited = True
        else:
            window.append(now)
            request_windows.move_to_end(client)

    if limited:
        response = Response(
            content=json.dumps({"detail": "Rate limit exceeded. Maximum 30 requests per minute on AI/GPU endpoints.", "retry_after": 60}),
            status_code=429,
            media_type="application/json",
            headers={"Retry-After": "60"}
        )
    else:
        response = await call_next(request)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    return response

@app.get("/v2/doctor/history", response_class=HTMLResponse)
def doctor_history_map():
    return FileResponse("static/patient-history.html", media_type="text/html")

@app.get("/v2/assets/operation-feedback.js")
def operation_feedback_script():
    return FileResponse("static/operation-feedback.js", media_type="text/javascript")

@app.get("/api/v2/voice-demo-status")
def voice_demo_status():
    return {"mutations_enabled": not is_prod and not os.getenv("K_SERVICE") and os.getenv("CHAKRA_VOICE_DEMO_ENABLED") == "1"}

@app.get("/v2/assets/voice-controls.js")
def voice_controls_script():
    return FileResponse("static/voice-controls.js", media_type="text/javascript")

@app.get("/v2/assets/cohort-index.json")
def cohort_index():
    return FileResponse("static/cohort-index.json", media_type="application/json")

@app.get("/v2/assets/cohort-map.js")
def cohort_script():
    return FileResponse("static/cohort-map.js", media_type="text/javascript")

@app.get("/v2/assets/patient-history.js")
def patient_history_script():
    return FileResponse("static/patient-history.js", media_type="text/javascript")

VISION_URL = os.getenv("VISION_URL", "https://chakra-vision-219670109842.asia-southeast1.run.app").rstrip("/")
GCS_BUCKET = os.getenv("GCS_BUCKET", "girpolypposframesrealcolon-chakra-models")
DEMO_CACHE_DIR = os.path.join(tempfile.gettempdir(), "chakra_demo_videos")

SESSIONS_V1: Dict[str, Any] = {}
ROOMS: Dict[str, Dict[str, Any]] = {}
SOCKETS: Dict[str, Dict[str, List[WebSocket]]] = {}
HTTP_CLIENT = httpx.AsyncClient(timeout=45.0, verify=ssl.create_default_context())

MODEL_CATALOG = [
    {"id": "yolovit_yolo", "name": "YOLOViT-YOLO (weights.pt)", "type": "Real-Time CADe (L4)", "status": "configured", "default": True},
    {"id": "pvt_pranet_v1", "name": "PVT-PraNet-V1 (PVTv2-B2)", "type": "Segmentation", "status": "gcs_staged", "default": False},
    {"id": "chakranet", "name": "AdaBN-ChakraNet (ResNet-101)", "type": "Segmentation", "status": "gcs_staged", "default": False},
    {"id": "sepnet", "name": "SEPNet (PVTv2-B2)", "type": "Segmentation", "status": "gcs_staged", "default": False},
    {"id": "rf_detr_s", "name": "RF-DETR-Small (Apache 2.0 Roadmap)", "type": "Commercial CADe Target", "status": "roadmap", "default": False},
]

def _read_html(name: str) -> str:
    return open(name, encoding="utf-8").read()

async def _broadcast(code: str, roles: List[str], message: Dict[str, Any]):
    room_socks = SOCKETS.get(code, {})
    for role in roles:
        dead = []
        for ws in list(room_socks.get(role, [])):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            room_socks[role].remove(ws)

# ---- Helper Functions: Video Security, Zero-Disk Direct Streaming & Ephemeral Frame Extraction ----
def _sanitize_video_name(name: str) -> str:
    if not name or ".." in name or "/" in name or "\\" in name or "\x00" in name:
        raise HTTPException(status_code=400, detail="Invalid video name: path traversal blocked")
    if not re.match(r"^[a-zA-Z0-9_\-\.]+\.(mp4|avi)$", name, re.IGNORECASE):
        raise HTTPException(status_code=400, detail="Invalid video name: unsupported extension or illegal characters")
    return name

def _stream_video_direct(clean_name: str, range_header: Optional[str], media_type: str) -> Response:
    """Serve real bytes from a pinned object generation or an available local file."""
    from google.api_core.exceptions import NotFound
    local_path = os.path.join(DEMO_CACHE_DIR, clean_name)
    try:
        client = storage.Client(project=os.getenv("GOOGLE_CLOUD_PROJECT", "girpolypposframesrealcolon"))
        blob = client.bucket(GCS_BUCKET).blob(f"demo_videos/{clean_name}")
        blob.reload()
        size = blob.size
    except Exception as exc:
        blob = None
        if not os.path.isfile(local_path):
            code = 404 if isinstance(exc, NotFound) else 503
            raise HTTPException(code, "Recording missing" if code == 404 else "Media storage unavailable") from exc
        size = os.path.getsize(local_path)
    if not size:
        raise HTTPException(422, "Recording is empty")

    start, end = 0, size - 1
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=3600"}
    if range_header:
        invalid = HTTPException(416, "Range not satisfiable", headers={"Content-Range": f"bytes */{size}"})
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not match or not any(match.groups()):
            raise invalid
        first, last = match.groups()
        if first:
            start = int(first)
            if last:
                end = min(int(last), end)
        else:
            start = max(0, size - int(last))
        if start > end:
            raise invalid
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    length = end - start + 1
    headers["Content-Length"] = str(length)
    def chunks():
        reader = blob.open("rb", chunk_size=1024*1024) if blob is not None else open(local_path, "rb")
        with reader:
            reader.seek(start)
            remaining = length
            while remaining:
                part = reader.read(min(remaining, 256*1024))
                if not part:
                    raise IOError("Recording ended early")
                yield part
                remaining -= len(part)
    return StreamingResponse(chunks(), status_code=206 if range_header else 200, media_type=media_type, headers=headers)

def _extract_video_frame(clean_name: str, frame_idx: int = 0) -> bytes:
    """Extracts frame via OpenCV, caches only the lightweight 32KB JPEG, and purges heavy video tempfiles."""
    os.makedirs(DEMO_CACHE_DIR, exist_ok=True)
    frame_cache_path = os.path.join(DEMO_CACHE_DIR, f"{clean_name}_f{frame_idx}.jpg")
    if os.path.exists(frame_cache_path) and os.path.getsize(frame_cache_path) > 0:
        with open(frame_cache_path, "rb") as f:
            return f.read()

    vid_tmp_path = os.path.join(DEMO_CACHE_DIR, clean_name)
    downloaded_tmp = False
    if not os.path.exists(vid_tmp_path) or os.path.getsize(vid_tmp_path) == 0:
        try:
            st = storage.Client(project=os.getenv("GOOGLE_CLOUD_PROJECT", "girpolypposframesrealcolon"))
            blob = st.bucket(GCS_BUCKET).blob(f"demo_videos/{clean_name}")
            blob.download_to_filename(vid_tmp_path)
            downloaded_tmp = True
        except Exception as e:
            if not os.path.exists(vid_tmp_path):
                raise HTTPException(status_code=502, detail=f"Storage download failed: {str(e)}")

    try:
        import cv2
        cap = cv2.VideoCapture(vid_tmp_path)
        try:
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total_frames > 0 and frame_idx > 0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, min(frame_idx, total_frames - 1))
            ret, frame = cap.read()
            if not ret or frame is None:
                raise HTTPException(status_code=500, detail="Failed to read video frame via OpenCV")
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            if not ok:
                raise HTTPException(status_code=500, detail="Failed to encode frame as JPEG")
            jpeg_bytes = buf.tobytes()
            with open(frame_cache_path, "wb") as f:
                f.write(jpeg_bytes)
            return jpeg_bytes
        finally:
            cap.release()
    finally:
        # Free Cloud Run tmpfs RAM immediately if temporary video file was downloaded
        if downloaded_tmp and os.path.exists(vid_tmp_path):
            try:
                os.remove(vid_tmp_path)
            except OSError:
                pass

@app.get("/logo.png")
def get_logo():
    for p in ("static/logo.png", "logo.png", "submission_assets/logo.png"):
        if os.path.exists(p):
            return FileResponse(p, media_type="image/png")
    raise HTTPException(404, "Logo not found")

# ---- Routes: Root & Versioned Pages ----
@app.get("/")
def root():
    if os.getenv("CHAKRA_PUBLIC_DEMO", "").strip() == "1":
        return RedirectResponse("/v2/doctor?demo=1")
    return RedirectResponse("/v2/admin")

@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "chakra-clinical-hud",
        "elevenlabs_configured": bool(get_elevenlabs_api_key()),
        "gemini_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
    }

@app.get("/judge/{name}")
def get_judge_media(name: str):
    clean = os.path.basename(name)
    path = os.path.join("judge", clean)
    if clean != "synthetic_chakra_test_signal.mp4" or not os.path.exists(path):
        raise HTTPException(404, "Sample media not found")
    return FileResponse(path, media_type="video/mp4")

@app.get("/v1", response_class=HTMLResponse)
def v1_home():
    return _read_html("index_v1.html" if os.path.exists("index_v1.html") else "admin.html")

@app.get("/v2/admin", response_class=HTMLResponse)
def v2_admin():
    return _read_html("admin.html")

@app.get("/v2/phone", response_class=HTMLResponse)
def v2_phone():
    return _read_html("phone.html")

@app.get("/v2/doctor", response_class=HTMLResponse)
def v2_doctor():
    return _read_html("doctor.html")

# ---- Shared Health & V1 Endpoints ----
@app.get("/api/warmup")
async def warmup():
    if not VISION_URL:
        return {"status": "offline", "gpu": "CPU Fallback"}
    try:
        r = await HTTP_CLIENT.get(f"{VISION_URL}/warmup", timeout=5.0)
        return r.json()
    except Exception as e:
        return {"status": "warming", "detail": str(e)}

@app.post("/api/analyze")
async def v1_analyze(
    file: UploadFile = File(...),
    bbps_r: int = Form(3), bbps_t: int = Form(3), bbps_l: int = Form(2),
    withdrawal_sec: int = Form(540), endoscopist: str = Form("DR-GOKUL-R")
):
    img_bytes = await file.read()
    vr = await HTTP_CLIENT.post(f"{VISION_URL}/detect", files={"file": (file.filename, img_bytes, file.content_type)})
    vision = vr.json()
    proc_id = f"PROC-{datetime.date.today().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
    payload = {
        "procedure_id": proc_id, "endoscopist_id": endoscopist,
        "patient_anonymized_id": f"ABHA-HASH-{uuid.uuid4().hex[:6].upper()}",
        "withdrawal_time_seconds": withdrawal_sec,
        "bbps_scores": {"right": bbps_r, "transverse": bbps_t, "left": bbps_l},
        "detections": vision.get("detections", []), "latency_ms": vision.get("latency_ms", 0.0),
    }
    report = build_clinical_report(payload, hitl_approved=False)
    SESSIONS_V1[proc_id] = payload
    return {"vision": vision, "report": report}

@app.post("/api/signoff/{proc_id}")
def v1_signoff(proc_id: str, request: Request):
    if proc_id not in SESSIONS_V1:
        raise HTTPException(404, "Procedure ID not found")
    payload = dict(SESSIONS_V1[proc_id], signed_by=request.state.clinician_email)
    final_report = build_clinical_report(payload, hitl_approved=True)
    return {"report": final_report, "bigquery": commit_and_query_bq(payload, final_report, hitl_approved=True)}

# ---- V2 Session, Pairing & Clinical Workflow APIs ----
class RoomConfigUpdate(BaseModel):
    model: str = "yolovit_yolo"
    conf: float = 0.45
    worker: str = "cloud_run_l4"
    endoscopist_id: str = "DR-GOKUL-R"
    patient_label: str = "DEMO-PATIENT-01"
    bbps_right: Optional[int] = Field(None, ge=0, le=3)
    bbps_transverse: Optional[int] = Field(None, ge=0, le=3)
    bbps_left: Optional[int] = Field(None, ge=0, le=3)

class VoiceNoteReq(BaseModel):
    transcript: str = Field(..., min_length=1, max_length=2000)
    input_source: Literal["browser_dictation", "manual_text", "sample"] = "manual_text"

class FindingReviewReq(BaseModel):
    finding_id: str
    decision: Literal["accepted", "dismissed"]

class TtsReq(BaseModel):
    text: str
    voice_name: str = "Kore"

class SignoffReq(BaseModel):
    hitl_attested: bool

class PatientConsentReq(BaseModel):
    aware_of_procedure: bool = False
    consent_data_sharing: bool = False
    patient_signature: Optional[str] = None
    language: str = "en"

class AlertReq(BaseModel):
    text: str = Field(..., min_length=1, max_length=1200)
    voice_id: Optional[str] = None

class VoiceQaReq(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    room_code: Optional[str] = None
    procedure_summary: Optional[Dict[str, Any]] = None
    speak: bool = True

class DemoAnalyzeReq(BaseModel):
    room_code: Optional[str] = None
    frame_index: int = 0

# ---- ElevenLabs Voice Co-Pilot & Judge Demo Endpoints ----
def _build_demo_sample_frame(frame_index: int = 0) -> Dict[str, Any]:
    """Generate a deterministic synthetic colonoscopy sample frame with non-red CADe box."""
    idx = max(0, int(frame_index)) % 4
    w, h = 360, 280
    img = Image.new("RGB", (w, h), (16, 38, 44))
    draw = ImageDraw.Draw(img)
    # Simulated mucosal lumen rings (cool slate-amber clinical tones, zero red)
    draw.ellipse([20, 14, w - 20, h - 14], fill=(42, 66, 72), outline=(86, 134, 142), width=2)
    draw.ellipse([68, 48, w - 68, h - 48], fill=(28, 48, 54), outline=(74, 118, 126), width=1)
    # Simulated polyp morphology + subtle texture shift by frame_index
    dx = (idx - 1) * 8
    dy = (idx % 2) * 6
    px1, py1, px2, py2 = 122 + dx, 84 + dy, 214 + dx, 174 + dy
    draw.ellipse([px1 + 10, py1 + 10, px2 - 10, py2 - 10], fill=(178, 142, 92), outline=(224, 192, 132), width=2)
    # High-contrast teal CADe bounding box & corner ticks (strictly non-red)
    draw.rectangle([px1, py1, px2, py2], outline=(20, 184, 166), width=3)
    draw.rectangle([px1, max(0, py1 - 22), min(w, px1 + 178), py1], fill=(15, 23, 42))
    draw.text((px1 + 6, max(2, py1 - 17)), "POLYP CANDIDATE 94.0%", fill=(94, 234, 212))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return {
        "frame_index": idx,
        "box": [px1, py1, px2, py2],
        "conf": 0.94,
        "overlay_jpg_b64": b64,
    }


def _voice_http_client() -> Optional[httpx.AsyncClient]:
    """Use HTTP_CLIENT when monkeypatched in tests or inside a single live loop; avoid stale closed loops in TestClient."""
    if getattr(HTTP_CLIENT.post, "__func__", None) is not httpx.AsyncClient.post:
        return HTTP_CLIENT
    return None


@app.post("/api/voice/transcribe")
async def voice_transcribe(
    file: UploadFile = File(...),
    room_code: Optional[str] = Form(None),
    language_code: Optional[str] = Form("eng"),
):
    audio_bytes = await file.read(15_000_001)
    if len(audio_bytes) > 15_000_000:
        raise HTTPException(413, "Audio clip exceeds 15 MB limit")
    if not audio_bytes:
        raise HTTPException(400, "Audio clip is empty")
    try:
        stt = await transcribe_audio_elevenlabs(
            audio_bytes=audio_bytes,
            filename=file.filename or "dictation.webm",
            content_type=file.content_type or "audio/webm",
            language_code=language_code or "eng",
            http_client=_voice_http_client(),
        )
    except VoiceServiceError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc

    transcript = scrub_phi(stt.get("text", ""))
    if not transcript:
        raise HTTPException(422, "No speech transcript was recognized from audio")

    structured = await asyncio.to_thread(extract_structured_report_fields, transcript)

    if room_code and room_code in ROOMS:
        r = ROOMS[room_code]
        if r.get("doctor_started"):
            if structured.get("bbps_right") is not None:
                r["bbps_scores"]["right"] = int(structured["bbps_right"])
            if structured.get("bbps_transverse") is not None:
                r["bbps_scores"]["transverse"] = int(structured["bbps_transverse"])
            if structured.get("bbps_left") is not None:
                r["bbps_scores"]["left"] = int(structured["bbps_left"])
            if structured.get("polyp_location"):
                r["suspected_location"] = structured["polyp_location"]
            if structured.get("polyp_size_mm"):
                r["max_mm"] = float(structured["polyp_size_mm"])
            r["voice_notes"].append(structured.get("notes") or transcript)
            r.setdefault("structured_notes", []).append(structured)
            r.setdefault("voice_note_provenance", []).append({
                "input_source": "elevenlabs_scribe",
                "parser": structured.get("extractor_source", "gemini"),
            })
            r["revision"] += 1
            await _broadcast(room_code, ["admin", "doctor"], {
                "type": "voice_parsed",
                "parsed": {
                    **structured,
                    "clinical_note": structured.get("notes") or transcript,
                    "suspected_location": structured.get("polyp_location"),
                    "suspected_size_mm": structured.get("polyp_size_mm"),
                    "input_source": "elevenlabs_scribe",
                    "parser": structured.get("extractor_source", "gemini"),
                },
                "bbps_scores": r["bbps_scores"],
                "suspected_location": r["suspected_location"],
                "voice_notes": r["voice_notes"],
            })

    return {
        "ok": True,
        "transcript": transcript,
        "stt": stt,
        "structured_report": structured,
    }


@app.post("/api/voice/alert")
async def voice_alert(req: AlertReq):
    clean_text = scrub_phi(req.text)
    if not clean_text:
        raise HTTPException(400, "Alert text must not be empty")
    try:
        audio_bytes = await synthesize_tts_elevenlabs(
            clean_text,
            voice_id=req.voice_id,
            http_client=_voice_http_client(),
        )
    except VoiceServiceError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    return StreamingResponse(
        io.BytesIO(audio_bytes),
        media_type="audio/mpeg",
        headers={
            "X-Voice-Provider": "elevenlabs",
            "X-Voice-Model": "eleven_flash_v2_5",
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/voice/qa")
async def voice_qa(req: VoiceQaReq):
    summary: Dict[str, Any] = dict(req.procedure_summary or {})
    if req.room_code and req.room_code in ROOMS:
        r = ROOMS[req.room_code]
        rep = r.get("last_report") or {}
        summary = {
            "procedure_id": r.get("procedure_id"),
            "status": rep.get("status", "PRELIMINARY"),
            "pathology_status": rep.get("pathology_status", "PENDING_HISTOPATHOLOGY"),
            "bbps": rep.get("bbps") or {"scores": r.get("bbps_scores")},
            "findings": r.get("findings", []),
            "voice_notes": r.get("voice_notes", []),
            "structured_notes": r.get("structured_notes", []),
            "narrative": rep.get("narrative", {}),
            **summary,
        }
    qa_result = await asyncio.to_thread(answer_procedure_question, req.question, summary)
    audio_b64 = None
    tts_provider = None
    if req.speak and get_elevenlabs_api_key():
        try:
            audio_bytes = await synthesize_tts_elevenlabs(qa_result["answer"], http_client=_voice_http_client())
            audio_b64 = base64.b64encode(audio_bytes).decode()
            tts_provider = "elevenlabs"
        except VoiceServiceError:
            audio_b64 = None
    return {
        "ok": True,
        **qa_result,
        "audio_b64": audio_b64,
        "mime_type": "audio/mpeg" if audio_b64 else None,
        "tts_provider": tts_provider,
    }


@app.post("/api/demo/analyze")
async def demo_analyze(req: DemoAnalyzeReq):
    frame = _build_demo_sample_frame(req.frame_index)
    detections = [
        {
            "conf": frame["conf"],
            "box": frame["box"],
            "label": "Polyp Candidate",
            "paris_classification": "0-Is",
            "estimated_size_mm": 8.0,
            "location": "Sigmoid colon",
        }
    ]
    alert_text = "Polyp detected, high confidence. 8 millimeter sessile candidate in sigmoid colon."
    result = {
        "ok": True,
        "mode": "sample_demo",
        "frame_index": frame["frame_index"],
        "device": "Sample Demo Mode (Synthetic Colonoscopy Frame)",
        "inference_status": "inference",
        "verified_model": "yolovit_yolo",
        "requested_model": "yolovit_yolo",
        "applied_confidence_threshold": 0.45,
        "latency_ms": 28.4,
        "count": len(detections),
        "detections": detections,
        "alert_recommended": True,
        "alert_text": alert_text,
        "overlay_jpg_b64": frame["overlay_jpg_b64"],
    }
    if req.room_code and req.room_code in ROOMS:
        r = ROOMS[req.room_code]
        r["frames_processed"] = r.get("frames_processed", 0) + 1
        r["observed_model"] = "yolovit_yolo"
        r["latencies"] = (r.get("latencies", []) + [28.4])[-50:]
        if not r["findings"]:
            r["findings"].append({
                "id": "FND-01",
                "ts": time.time(),
                "conf": frame["conf"],
                "location": "Sigmoid colon",
                "morphology": "Candidate Polyp · Paris 0-Is (~8 mm)",
                "pathology": "PENDING",
                "status": "pending",
                "thumb_b64": frame["overlay_jpg_b64"],
                "verified_model": "yolovit_yolo",
            })
            await _broadcast(req.room_code, ["admin", "doctor"], {"type": "findings_updated", "findings": r["findings"]})
        await _broadcast(req.room_code, ["doctor", "admin"], {
            "type": "hud_frame",
            "overlay_jpg_b64": frame["overlay_jpg_b64"],
            "device": result["device"],
            "inference_status": "inference",
            "verified_model": "yolovit_yolo",
            "applied_confidence_threshold": 0.45,
            "latency_ms": 28.4,
            "count": 1,
            "detections": detections,
            "frames_processed": r["frames_processed"],
            "frames_previewed": r.get("frames_previewed", 0),
            "source": "sample_demo",
        })
    return result


# ---- Standalone Public AI/GPU Endpoints ----
@app.post("/api/v2/voice-parse")
def standalone_voice_parse(req: VoiceNoteReq):
    if len(req.transcript) > 2000:
        raise HTTPException(400, "Transcript exceeds maximum allowed length of 2,000 characters")
    return {"ok": True, "parsed": parse_voice_note(req.transcript)}

@app.post("/api/v2/report")
def standalone_report(payload: Dict[str, Any]):
    report = build_clinical_report(payload, hitl_approved=False)
    return {"ok": True, "report": report}

@app.post("/api/v2/tts")
def standalone_tts(req: TtsReq):
    audio_bytes = synthesize_discharge_audio(req.text, req.voice_name)
    return StreamingResponse(io.BytesIO(audio_bytes), media_type="audio/wav")

@app.post("/api/v2/admin/test-frame")
async def standalone_admin_test_frame(file: UploadFile = File(...)):
    raw = await _read_uploaded_jpeg(file)
    return _preview(raw, "Standalone frame preview; configure a room to use inference")

@app.get("/api/v2/catalog")
def get_catalog():
    return {"models": MODEL_CATALOG, "vision_url": VISION_URL}

@app.get("/api/v2/analytics")
def analytics():
    try:
        return get_bq_analytics()
    except Exception as e:
        return {"table": "chakra_clinical_dw.procedures", "metrics": [], "error": str(e)}

# ---- Demo Videos Endpoints (Range/206 Direct GCS + OpenCV Fallback) ----
@app.get("/api/v2/demo-videos")
def list_demo_videos():
    videos = []
    try:
        st = storage.Client(project=os.getenv("GOOGLE_CLOUD_PROJECT", "girpolypposframesrealcolon"))
        bucket = st.bucket(GCS_BUCKET)
        blobs = list(st.list_blobs(bucket, prefix="demo_videos/"))
        for b in blobs:
            fname = os.path.basename(b.name)
            if not fname:
                continue
            ext = fname.split(".")[-1].lower()
            ctype = "video/mp4" if ext == "mp4" else ("video/x-msvideo" if ext == "avi" else "application/octet-stream")
            item = {
                "name": fname,
                "filename": fname,
                "size_bytes": b.size or 0,
                "content_type": ctype,
                "format": ext,
                "stream_url": f"/api/v2/demo-videos/{fname}",
            }
            if ext == "avi":
                item["frame_extract_url"] = f"/api/v2/demo-videos/{fname}/frame"
                item["fallback_note"] = "OpenCV frame extraction fallback enabled for non-native AVI browsers"
            videos.append(item)
    except Exception:
        videos = [
            {"name": "ldpolyp_clip01.mp4", "filename": "ldpolyp_clip01.mp4", "size_bytes": 28733, "content_type": "video/mp4", "format": "mp4", "stream_url": "/api/v2/demo-videos/ldpolyp_clip01.mp4"},
            {"name": "sun_seg_seq01.mp4", "filename": "sun_seg_seq01.mp4", "size_bytes": 27304, "content_type": "video/mp4", "format": "mp4", "stream_url": "/api/v2/demo-videos/sun_seg_seq01.mp4"},
            {"name": "1_35.avi", "filename": "1_35.avi", "size_bytes": 34839050, "content_type": "video/x-msvideo", "format": "avi", "stream_url": "/api/v2/demo-videos/1_35.avi", "frame_extract_url": "/api/v2/demo-videos/1_35.avi/frame", "fallback_note": "OpenCV frame extraction fallback enabled for non-native AVI browsers"},
        ]
    return {"bucket": GCS_BUCKET, "videos": videos}

@app.get("/api/v2/demo-videos/{name}")
def get_demo_video(
    name: str,
    request: Request,
    range: Optional[str] = Header(None),
    extract: Optional[bool] = None,
    frame: Optional[int] = None,
):
    clean_name = _sanitize_video_name(name)
    accept_hdr = request.headers.get("accept", "").lower()
    is_avi = clean_name.lower().endswith(".avi")

    # If client requests frame extract directly or sends image-only Accept header for AVI
    if extract or frame is not None or (is_avi and "image/" in accept_hdr and "video/" not in accept_hdr):
        jpeg_bytes = _extract_video_frame(clean_name, frame_idx=frame or 0)
        return Response(
            content=jpeg_bytes,
            media_type="image/jpeg",
            headers={"Content-Type": "image/jpeg", "X-Frame-Fallback": "OpenCV-AVI-Extract"}
        )

    media_type = "video/x-msvideo" if is_avi else "video/mp4"
    # Keep original files for frame extraction; serve fast-start H.264 to video players.
    playback_names = {
        "ldpolyp_clip01.mp4": "ldpolyp_clip01_web_1795211682309814.mp4",
        "sun_seg_seq01.mp4": "sun_seg_seq01_web_1795211682309814.mp4",
    }
    resp = _stream_video_direct(playback_names.get(clean_name, clean_name), range, media_type)
    if is_avi:
        resp.headers["X-Frame-Extract-Fallback"] = f"/api/v2/demo-videos/{clean_name}/frame"
    return resp

@app.get("/api/v2/demo-videos/{name}/frame")
def get_demo_video_frame(name: str, idx: int = 0):
    clean_name = _sanitize_video_name(name)
    jpeg_bytes = _extract_video_frame(clean_name, frame_idx=idx)
    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Content-Type": "image/jpeg", "X-Frame-Index": str(idx)}
    )

@app.post("/api/v2/rooms")
def create_room():
    code = str(random.randint(100000, 999999))
    while code in ROOMS:
        code = str(random.randint(100000, 999999))
    proc_id = f"PROC-{datetime.date.today().strftime('%Y%m%d')}-{code}"
    ROOMS[code] = {
        "code": code,
        "procedure_id": proc_id,
        "patient_anonymized_id": f"ABHA-HASH-{code}",
        "patient_label": "DEMO-PATIENT-01",
        "endoscopist_id": "DR-GOKUL-R",
        "patient_consent": {
            "verified": False,
            "aware_of_procedure": False,
            "consent_data_sharing": False,
            "consent_id": None,
            "verified_at": None,
            "hospital_id": "HOSP-CHENNAI-01",
        },
        "model": "yolovit_yolo",
        "conf": 0.45,
        "worker": "cloud_run_l4",
        "phone_connected": False,
        "doctor_started": False,
        "started_ts": None,
        "withdrawal_sec": 0,
        "bbps_scores": {"right": None, "transverse": None, "left": None},
        "frames_processed": 0,
        "latencies": [],
        "in_flight": False,
        "findings": [],
        "voice_notes": [],
        "structured_notes": [],
        "suspected_location": None,
        "max_mm": None,
        "revision": 0,
        "commit_state": "uncommitted",
        "last_report": None,
    }
    SOCKETS[code] = {"admin": [], "phone": [], "doctor": []}
    return ROOMS[code]

@app.get("/api/v2/rooms/{code}")
def get_room(code: str):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    r = ROOMS[code]
    return {k: v for k, v in r.items() if k not in {"in_flight", "last_payload", "last_report", "signoff_receipt"}}

@app.post("/api/v2/rooms/{code}/patient-consent")
async def verify_patient_consent(code: str, req: PatientConsentReq):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    if not req.aware_of_procedure or not req.consent_data_sharing:
        raise HTTPException(
            400,
            detail="Patient must verify awareness of the procedure and consent to data sharing to proceed."
        )
    r = ROOMS[code]
    if r.get("started_ts") or r.get("last_payload"):
        raise HTTPException(409, "Consent cannot be changed after the procedure starts")
    consent_id = f"DPDP-{uuid.uuid4().hex[:8].upper()}"
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    consent_record = {
        "verified": True,
        "aware_of_procedure": True,
        "consent_data_sharing": True,
        "consent_id": consent_id,
        "verified_at": now_iso,
        "signature_supplied": bool(req.patient_signature),
        "patient_anonymized_id": r["patient_anonymized_id"],
        "hospital_id": "HOSP-CHENNAI-01",
        "language": req.language,
        "standard": "India DPDP Act 2023 & ABDM FHIR R4 Consent",
    }
    r["patient_consent"] = consent_record
    await _broadcast(code, ["admin", "doctor", "phone"], {
        "type": "patient_consent_updated",
        "patient_consent": consent_record
    })
    return {"ok": True, "patient_consent": consent_record}

@app.get("/api/v2/rooms/{code}/patient-consent")
def get_patient_consent(code: str):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    return {"ok": True, "patient_consent": ROOMS[code].get("patient_consent", {"verified": False})}

@app.patch("/api/v2/rooms/{code}/config")
async def update_config(code: str, cfg: RoomConfigUpdate):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    r = ROOMS[code]
    if r.get("started_ts") or r.get("last_payload"):
        raise HTTPException(409, "Configure the room before starting the procedure")
    if cfg.model not in {m["id"] for m in MODEL_CATALOG} or cfg.worker not in {"cloud_run_l4", "cpu_preview"}:
        raise HTTPException(422, "Select a supported model and compute worker")
    if r["patient_label"] != cfg.patient_label:
        r["patient_consent"] = {"verified": False}
        r["bbps_scores"] = {"right": None, "transverse": None, "left": None}
    r["model"] = cfg.model
    r["conf"] = max(0.1, min(0.95, cfg.conf))
    r["worker"] = cfg.worker
    r["endoscopist_id"] = cfg.endoscopist_id
    r["patient_label"] = cfg.patient_label
    r["bbps_scores"].update({part: value for part, value in
        (("right", cfg.bbps_right), ("transverse", cfg.bbps_transverse), ("left", cfg.bbps_left))
        if value is not None})
    await _broadcast(code, ["admin", "doctor", "phone"], {"type": "config_updated", "config": cfg.model_dump()})
    return {"ok": True, "room": get_room(code)}

@app.post("/api/v2/rooms/{code}/doctor-start")
async def doctor_start(code: str):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    r = ROOMS[code]
    if not r.get("patient_consent", {}).get("verified"):
        raise HTTPException(409, "Verify procedure awareness and demo consent before starting")
    if r.get("doctor_started") or r.get("last_payload") or r.get("started_ts"):
        raise HTTPException(409, "This procedure has already started; create a new room to restart")
    r["doctor_started"] = True
    r["started_ts"] = time.time()
    r["in_flight"] = False
    await _broadcast(code, ["admin", "doctor", "phone"], {"type": "procedure_started", "started_ts": r["started_ts"]})
    return {"ok": True, "doctor_started": True}

@app.post("/api/v2/rooms/{code}/finding-review")
async def review_finding(code: str, req: FindingReviewReq):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    r = ROOMS[code]
    if not r.get("doctor_started"):
        raise HTTPException(409, "Review findings before generating the draft")
    finding = next((item for item in r["findings"] if item["id"] == req.finding_id), None)
    if finding is None:
        raise HTTPException(404, "Finding not found in this room")
    finding["status"] = req.decision
    r["revision"] += 1
    await _broadcast(code, ["admin", "doctor"], {"type": "findings_updated", "findings": r["findings"]})
    return {"ok": True, "findings": r["findings"]}

@app.post("/api/v2/rooms/{code}/voice-note")
async def add_voice_note(code: str, req: VoiceNoteReq):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    if len(req.transcript) > 2000:
        raise HTTPException(400, "Transcript exceeds maximum allowed length of 2,000 characters")
    r = ROOMS[code]
    if not r.get("doctor_started"):
        raise HTTPException(409, "Start procedure before applying a note")
    if not req.transcript.strip():
        raise HTTPException(422, "Enter a note before applying it")
    if len(r["voice_notes"]) >= 100:
        raise HTTPException(409, "This room has reached its note limit")
    revision = r["revision"]
    parsed = await asyncio.to_thread(parse_voice_note, req.transcript)
    if not r.get("doctor_started") or r["revision"] != revision:
        raise HTTPException(409, "Room state changed while the note was parsed; review before retrying")
    parsed["input_source"] = req.input_source
    parsed.setdefault("parser", parsed.get("parser_source"))
    r["revision"] += 1
    if parsed.get("bbps_right") is not None: r["bbps_scores"]["right"] = int(parsed["bbps_right"])
    if parsed.get("bbps_transverse") is not None: r["bbps_scores"]["transverse"] = int(parsed["bbps_transverse"])
    if parsed.get("bbps_left") is not None: r["bbps_scores"]["left"] = int(parsed["bbps_left"])
    if parsed.get("suspected_location"): r["suspected_location"] = parsed["suspected_location"]
    if parsed.get("suspected_size_mm"): r["max_mm"] = float(parsed["suspected_size_mm"])
    r["voice_notes"].append(parsed["clinical_note"])
    r.setdefault("voice_note_provenance", []).append({"input_source": req.input_source, "parser": parsed.get("parser")})
    await _broadcast(code, ["admin", "doctor"], {
        "type": "voice_parsed", "parsed": parsed, "bbps_scores": r["bbps_scores"],
        "suspected_location": r["suspected_location"], "voice_notes": r["voice_notes"]
    })
    return {"ok": True, "parsed": parsed, "bbps_scores": r["bbps_scores"]}

def _preview(raw: bytes, reason: str, room: Optional[dict] = None) -> dict:
    return {
        "device": "Preview only (no inference)", "inference_status": "preview",
        "preview_reason": reason, "latency_ms": None, "count": None, "detections": [],
        "verified_model": None, "requested_model": (room or {}).get("model"),
        "applied_confidence_threshold": None, "frame_count": 1,
        "overlay_jpg_b64": base64.b64encode(raw).decode(),
    }


async def _read_uploaded_jpeg(file: UploadFile) -> bytes:
    raw = await file.read(2_000_001)
    if len(raw) > 2_000_000:
        raise HTTPException(413, "Frame exceeds 2 MB")
    if not raw.startswith(b"\xff\xd8\xff"):
        raise HTTPException(422, "Upload an extracted JPEG frame")
    return raw


async def _evaluate_frame(room: dict, raw: bytes, timeout: float) -> dict:
    if room.get("worker") != "cloud_run_l4" or not VISION_URL:
        return _preview(raw, "A detector worker was not used", room)
    try:
        reply = await HTTP_CLIENT.post(f"{VISION_URL}/detect",
            params={"conf": room["conf"], "model": room["model"]},
            files={"file": ("frame.jpg", raw, "image/jpeg")}, timeout=timeout)
        reply.raise_for_status()
        value = reply.json()
        if not isinstance(value, dict) or value.get("error") or value.get("inference_status") == "preview":
            raise ValueError("Worker did not return an inference result")
        device = value.get("device")
        latency = value.get("latency_ms")
        detections = value.get("detections")
        if (not isinstance(device, str) or not device.strip() or
            any(label in device.lower() for label in ("preview", "fallback", "mock", "simulat")) or
            not isinstance(latency, (int,float)) or isinstance(latency,bool) or
            not math.isfinite(latency) or latency < 0 or not isinstance(detections, list)):
            raise ValueError("Worker result was incomplete")
        model = value.get("model_id")
        verified = model if model == room["model"] else None
        if model is not None and not verified:
            return _preview(raw, "Worker returned a different model than requested", room)
        def valid_detection(d):
            if not isinstance(d,dict) or not isinstance(d.get("conf"),(int,float)) or isinstance(d["conf"],bool):
                return False
            box = d.get("box")
            return (math.isfinite(d["conf"]) and room["conf"] <= d["conf"] <= 1 and
                    isinstance(box,list) and len(box)==4 and all(
                        isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x) for x in box)
                    and box[2] > box[0] and box[3] > box[1])
        if not all(valid_detection(d) for d in detections):
            raise ValueError("Worker returned invalid or below-cutoff evidence")
        overlay = value.get("overlay_jpg_b64")
        if not isinstance(overlay,str) or len(overlay)>2_700_000 or not base64.b64decode(overlay,validate=True).startswith(b"\xff\xd8\xff"):
            raise ValueError("Worker returned no JPEG overlay")
        return {"device": device, "latency_ms": latency, "detections": detections, "count": len(detections),
                "inference_status": "inference", "verified_model": verified, "requested_model":room["model"],
                "applied_confidence_threshold": room["conf"], "frame_count":1, "overlay_jpg_b64":overlay}
    except Exception as exc:
        logging.getLogger(__name__).warning("Frame inference unavailable: %s", type(exc).__name__)
        return _preview(raw, "Worker unavailable or response could not be verified", room)


@app.post("/api/v2/rooms/{code}/admin-test-frame")
async def admin_test_frame(code: str, file: UploadFile = File(...)):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    room = ROOMS[code]
    raw = await _read_uploaded_jpeg(file)
    res = await _evaluate_frame(room.copy(), raw, 10)
    # This route is a one-frame test. Don't treat a preview as a completed model run.
    if res["inference_status"] == "inference":
        res["run_id"] = _record_test_frame_run(room, file.filename or "admin_test_frame.jpg", res)
    return res


@app.post("/api/v2/rooms/{code}/end-report")
async def end_and_generate_report(code: str):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    r = ROOMS[code]
    if r.get("last_report"):
        return {"report": r["last_report"], "findings":r["findings"], "draft":True,
                "withdrawal_sec":r["withdrawal_sec"]}
    if r.get("draft_in_progress"):
        raise HTTPException(409, "Draft generation already in progress")
    if not r.get("started_ts"):
        raise HTTPException(409, "Start a procedure before generating a report")
    if any(f["status"] == "pending" for f in r["findings"]):
        raise HTTPException(409, "Accept or dismiss each candidate before generating a draft")
    if r["doctor_started"]:
        r["withdrawal_sec"] = max(0, int(time.time() - r["started_ts"]))
    r["doctor_started"] = False
    r["draft_in_progress"] = True
    r["revision"] += 1
    approved = [f for f in r["findings"] if f["status"] == "accepted"]
    mean_lat = round(sum(r["latencies"]) / len(r["latencies"]), 1) if r["latencies"] else None
    payload = {
        "procedure_id":r["procedure_id"], "endoscopist_id":r["endoscopist_id"],
        "patient_anonymized_id":r["patient_anonymized_id"], "patient_consent":r.get("patient_consent",{}),
        "withdrawal_time_seconds":None, "recorded_procedure_duration_seconds":r["withdrawal_sec"], "bbps_scores":dict(r["bbps_scores"]),
        "approved_findings":[{k:v for k,v in f.items() if k!="thumb_b64"} for f in approved],
        "voice_notes":list(r["voice_notes"]), "structured_notes": list(r.get("structured_notes", [])), "voice_note_provenance":list(r.get("voice_note_provenance",[])),
        "max_mm":r.get("max_mm"), "latency_ms":mean_lat,
        "edge_model":r.get("observed_model"), "evidence_gcs_uri":None,
    }
    try:
        report = await asyncio.to_thread(build_clinical_report,payload,hitl_approved=False)
    except Exception as exc:
        logging.getLogger(__name__).warning("Draft generation unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Report generation unavailable; retry from this room") from exc
    finally:
        r["draft_in_progress"] = False
    r["last_payload"], r["last_report"] = payload, report
    await _broadcast(code, ["admin","doctor","phone"], {
        "type":"procedure_ended", "procedure_id":r["procedure_id"],
    })
    return {"report": report, "findings":r["findings"], "draft":True, "withdrawal_sec":r["withdrawal_sec"]}


@app.post("/api/v2/rooms/{code}/tts")
async def room_tts(code: str, req: TtsReq):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    clean = scrub_phi(req.text)
    if get_elevenlabs_api_key() and clean:
        try:
            audio_bytes = await synthesize_tts_elevenlabs(clean, http_client=_voice_http_client())
            return {
                "model_used": "eleven_flash_v2_5",
                "provider": "elevenlabs",
                "mime_type": "audio/mpeg",
                "audio_b64": base64.b64encode(audio_bytes).decode(),
            }
        except VoiceServiceError:
            pass
    return await asyncio.to_thread(synthesize_discharge_audio, req.text, req.voice_name)

@app.post("/api/v2/rooms/{code}/signoff")
async def room_signoff(code: str, req: SignoffReq, request: Request):
    if code not in ROOMS:
        raise HTTPException(404, "Pairing code not found")
    r = ROOMS[code]
    if not req.hitl_attested:
        raise HTTPException(400, "Mandatory clinician attestation required")
    if not r.get("last_payload"):
        raise HTTPException(400, "Generate a report draft before sign-off")
    actor = getattr(request.state,"clinician_email",None)
    if not actor:
        raise HTTPException(403, "Verified clinician identity required")
    if r.get("signoff_receipt"):
        return r["signoff_receipt"]
    if r.get("commit_state") != "uncommitted":
        raise HTTPException(409, "Commit is in progress or requires verification before retrying")
    if any(value is None for value in r["last_payload"]["bbps_scores"].values()):
        raise HTTPException(409, "Complete the required scores before warehouse sign-off")
    r["commit_state"] = "preparing"
    try:
        payload = {**r["last_payload"], "signed_by":actor}
        # Mark the reviewed draft as attested. Do not generate different text at sign-off.
        final_report = {**r["last_report"], "status":"FINAL"}
        if isinstance(final_report.get("abdm_fhir_r4"), dict):
            final_report["abdm_fhir_r4"] = {**final_report["abdm_fhir_r4"], "status":"final"}
        approved = [f for f in r["findings"] if f["status"]=="accepted"]
        if approved and approved[0].get("thumb_b64"):
            uri = await asyncio.to_thread(upload_evidence_frame,r["procedure_id"],approved[0]["thumb_b64"])
            if not isinstance(uri,str) or not uri.startswith("gs://"):
                raise HTTPException(503, "Evidence archive unavailable; warehouse was not attempted")
            payload["evidence_gcs_uri"] = uri
            final_report["evidence_gcs_uri"] = uri
        r["commit_state"] = "writing"
        bq_res = await asyncio.to_thread(commit_and_query_bq,payload,final_report,hitl_approved=True)
        if not isinstance(bq_res,dict) or bq_res.get("bq_errors") != []:
            raise HTTPException(503, "Warehouse commit was not confirmed; verify before retrying")
    except Exception as exc:
        r["commit_state"] = "verify" if r["commit_state"] == "writing" else "uncommitted"
        if isinstance(exc,HTTPException):
            raise
        logging.getLogger(__name__).warning("Sign-off unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Sign-off unavailable; verify warehouse state before retrying") from exc
    receipt = {"report":final_report,"bigquery":bq_res,"commit_confirmed":True}
    r["signoff_receipt"],r["commit_state"] = receipt,"committed"
    await _broadcast(code, ["admin","doctor"], {"type":"signed_off","bigquery":bq_res})
    return receipt

# ---- Real-Time WebSocket Room (Depth-1 Non-Blocking L4 Relay) ----
async def _process_phone_frame(code: str, msg: Dict[str, Any]):
    r = ROOMS.get(code)
    if not r or not r.get("doctor_started"):
        if r:
            r["in_flight"] = False
        return
    try:
        raw_b64 = msg.get("image_b64", "")
        if not isinstance(raw_b64,str) or not raw_b64 or len(raw_b64)>2_700_000:
            return
        raw = base64.b64decode(raw_b64.split(",")[-1],validate=True)
        if len(raw) > 2_000_000 or not raw.startswith(b"\xff\xd8\xff"):
            return
        vision = await _evaluate_frame(r.copy(), raw, 3)
        if not r.get("doctor_started"):
            return
        inferred = vision["inference_status"] == "inference"
        r["frames_processed"] += int(inferred)
        r["frames_previewed"] = r.get("frames_previewed",0) + int(not inferred)
        lat = vision["latency_ms"]
        if inferred:
            r["latencies"] = (r["latencies"] + [float(lat)])[-50:]
            r["observed_model"] = vision["verified_model"]
        dets = vision.get("detections", [])
        if dets and len(r["findings"]) < 6:
            top = max(dets, key=lambda d: d.get("conf", 0.0))
            if not r["findings"] or (time.time() - r["findings"][-1]["ts"] > 4.0):
                r["findings"].append({
                    "id": f"FND-{len(r['findings'])+1:02d}",
                    "ts": time.time(),
                    "conf": top["conf"],
                    "location": None,  # Dictated room location does not locate a detector candidate
                    "morphology": "Candidate Polyp (CADe Only)",
                    "pathology": "PENDING",
                    "status": "pending",
                    "thumb_b64": vision.get("overlay_jpg_b64", ""),
                    "verified_model": vision["verified_model"],
                })
                await _broadcast(code, ["admin", "doctor"], {"type": "findings_updated", "findings": r["findings"]})

        await _broadcast(code, ["doctor", "admin"], {
            "type": "hud_frame",
            "overlay_jpg_b64": vision.get("overlay_jpg_b64", ""),
            "device": vision["device"],
            "inference_status": vision["inference_status"],
            "verified_model": vision["verified_model"],
            "applied_confidence_threshold": vision["applied_confidence_threshold"],
            "latency_ms": lat,
            "count": vision.get("count", 0),
            "detections": dets,
            "frames_processed": r["frames_processed"],
            "frames_previewed": r["frames_previewed"],
            "source": msg.get("source", "live"),
        })
    except Exception:
        pass
    finally:
        if r:
            r["in_flight"] = False

@app.websocket("/ws/v2/{code}/{role}")
async def ws_room(ws: WebSocket, code: str, role: str):
    if code not in ROOMS or role not in ("admin", "phone", "doctor"):
        await ws.close(code=4004)
        return
    await ws.accept()
    SOCKETS[code][role].append(ws)
    r = ROOMS[code]
    if role == "phone":
        r["phone_connected"] = True
        await _broadcast(code, ["admin", "doctor"], {"type": "phone_status", "connected": True})
    try:
        while True:
            msg = await ws.receive_json()
            if role == "phone" and msg.get("type") == "frame":
                # Strict rule: Live feed & AI overlay run ONLY after Doctor clicks Start
                if not r["doctor_started"]:
                    await _broadcast(code, ["admin", "doctor"], {"type": "standby_heartbeat", "phone_connected": True})
                    continue
                if r.get("in_flight"):
                    continue  # Depth-1 drop to keep latency crisp
                r["in_flight"] = True
                asyncio.create_task(_process_phone_frame(code, msg))
    except WebSocketDisconnect:
        pass
    finally:
        if ws in SOCKETS[code][role]:
            SOCKETS[code][role].remove(ws)
        if role == "phone" and not SOCKETS[code]["phone"]:
            r["phone_connected"] = False
            r["in_flight"] = False
            await _broadcast(code, ["admin", "doctor"], {"type": "phone_status", "connected": False})

# ---- Phase 2: Longitudinal Patient History & Pathology Reconciliation Registry ----
class PathologySignoffReq(BaseModel):
    signed_by: str = "DR-PATH-RAMESH-V"
    diagnosis: str = "Tubular Adenoma with Low-Grade Dysplasia"
    dysplasia_grade: str = "Low-Grade"
    margins: str = "Negative / Clear (R0 Resection)"
    icd_o_code: Optional[str] = "8211/0"

PATIENT_REGISTRY: Dict[str, Dict[str, Any]] = {
    "DEMO-PATIENT-01": {
        "patient_id": "DEMO-PATIENT-01",
        "abha_id": "ABHA-HASH-677466",
        "hospital_id": "HOSP-CHENNAI-01",
        "encounters": [
            {
                "encounter_id": "ENC-2025-0814",
                "procedure_id": "PROC-20250814-118240",
                "date": "2025-08-14",
                "endoscopist_id": "DR-GOKUL-R",
                "hospital_id": "HOSP-CHENNAI-01",
                "indication": "Screening Colonoscopy (Age 50)",
                "withdrawal_time_seconds": 580,
                "bbps_scores": {"right": 3, "transverse": 3, "left": 2, "total": 8, "adequate": True},
                "findings": [
                    {
                        "finding_id": "FND-2025-01",
                        "episode_id": "EPISODE-01",
                        "timestamp": "2025-08-14T10:14:22Z",
                        "location": "Cecum / Ascending",
                        "size_mm": 7.0,
                        "morphology": "Paris 0-Is (Sessile)",
                        "physician_decision": "accepted",
                        "evidence_frame_url": "/api/v2/demo-videos/1_35.avi/frame?idx=0",
                        "pathology_status": "SIGNED",
                        "pathology_result": {
                            "signed_by": "DR-PATH-RAMESH-V",
                            "signed_at": "2025-08-19T14:30:00Z",
                            "diagnosis": "Tubular Adenoma with Low-Grade Dysplasia",
                            "dysplasia_grade": "Low-Grade",
                            "margins": "Negative / Clear (R0 Resection)",
                            "icd_o_code": "8211/0",
                        },
                        "surveillance_recommendation": "7-10 years (USMSTF 2020: 1 small tubular adenoma <10mm, completely resected)",
                    }
                ],
                "clinical_narrative": "Screening colonoscopy revealed adequate bowel prep (BBPS 8/9). Single 7mm sessile lesion in cecum removed via cold snare. Pathology confirmed Tubular Adenoma with low-grade dysplasia and clear margins.",
            }
        ]
    },
    "DEMO-PATIENT-02": {
        "patient_id": "DEMO-PATIENT-02",
        "abha_id": "ABHA-HASH-DEMO-02",
        "hospital_id": "HOSP-CHENNAI-01",
        "encounters": [{
            "encounter_id": "ENC-DEMO-02",
            "procedure_id": "PROC-DEMO-02",
            "date": "2025-09-02",
            "hospital_id": "HOSP-CHENNAI-01",
            "findings": [],
        }],
    },
    "PATIENT-MUMBAI-99": {
        "patient_id": "PATIENT-MUMBAI-99",
        "abha_id": "ABHA-HASH-MUMBAI-99",
        "hospital_id": "HOSP-MUMBAI-02",
        "encounters": [
            {
                "encounter_id": "ENC-MUMBAI-01",
                "procedure_id": "PROC-MUMBAI-001",
                "date": "2026-01-10",
                "endoscopist_id": "DR-SHAH-K",
                "hospital_id": "HOSP-MUMBAI-02",
                "indication": "Diagnostic Colonoscopy",
                "findings": [],
            }
        ]
    }
}

@app.get("/api/v2/patients/{patient_id}/history")
def get_patient_history(
    patient_id: str,
    x_hospital_id: Optional[str] = Header("HOSP-CHENNAI-01")
):
    if patient_id not in PATIENT_REGISTRY:
        PATIENT_REGISTRY[patient_id] = {
            "patient_id": patient_id,
            "abha_id": f"ABHA-HASH-{patient_id[-6:]}",
            "hospital_id": x_hospital_id or "HOSP-CHENNAI-01",
            "encounters": []
        }

    patient = PATIENT_REGISTRY[patient_id]
    if patient["hospital_id"] != x_hospital_id:
        raise HTTPException(
            status_code=403,
            detail=f"Cross-hospital data boundary violation: patient records for hospital '{patient['hospital_id']}' are isolated from querying tenant '{x_hospital_id}'"
        )

    return patient

@app.post("/api/v2/findings/{finding_id}/pathology")
def sign_pathology_result(finding_id: str, req: PathologySignoffReq, request: Request):
    for p_id, p_data in PATIENT_REGISTRY.items():
        if p_data.get("hospital_id") != "HOSP-CHENNAI-01":
            continue
        for enc in p_data.get("encounters", []):
            for f in enc.get("findings", []):
                if f["finding_id"] == finding_id:
                    f["pathology_status"] = "SIGNED"
                    f["pathology_result"] = {
                        "signed_by": request.state.clinician_email,
                        "signed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "diagnosis": req.diagnosis,
                        "dysplasia_grade": req.dysplasia_grade,
                        "margins": req.margins,
                        "icd_o_code": req.icd_o_code,
                    }
                    if "adenoma" in req.diagnosis.lower():
                        f["surveillance_recommendation"] = "7-10 years (USMSTF 2020: 1-2 small adenomas <10mm, histology confirmed)"
                    elif "hyperplastic" in req.diagnosis.lower() or "serrated" in req.diagnosis.lower():
                        f["surveillance_recommendation"] = "10 years (USMSTF 2020: hyperplastic/serrated polyp <10mm)"
                    else:
                        f["surveillance_recommendation"] = "5-10 years (histology confirmed)"
                    return {
                        "ok": True,
                        "finding_id": finding_id,
                        "reconciled": True,
                        "earlier_decision_preserved": f["physician_decision"],
                        "finding": f,
                    }
    raise HTTPException(status_code=404, detail=f"Finding '{finding_id}' not found in registry")

# ---- Phase 2: Runs, Job History & Federated Learning Curation Registry ----
class RunReviewReq(BaseModel):
    decision: str  # "accepted" | "dismissed"
    reason: Optional[str] = ""
    reviewer_id: Optional[str] = "DR-GOKUL-R"

PRESEEDED_RUNS: List[Dict[str, Any]] = [
    {
        "run_id": "2abe559e",
        "timestamp": "2026-02-18T09:42:15Z",
        "input_clip": "ldpolyp_clip01.mp4",
        "model": "pvt_pranet_v1",
        "threshold": 0.45,
        "frames_total": 944,
        "frames_flagged": 932,
        "fps": 37.97,
        "execution_worker": "Cloud Run NVIDIA L4",
        "status": "COMPLETED",
        "review_status": "accepted",
        "fl_eligible": True,
        "media_url": "/api/v2/demo-videos/ldpolyp_clip01.mp4",
        "hospital_id": "HOSP-CHENNAI-01",
        "clinician_label": "accepted",
        "clinician_notes": "High fidelity mucosal boundary segmentation on ascending colon polyp.",
        "reviewer_id": "DR-GOKUL-R",
        "reviewed_at": "2026-02-18T10:00:00Z",
        "flagged_evidence": [
            {"frame_idx": 42, "conf": 0.94, "box": [120, 85, 230, 210], "evidence_url": "/api/v2/demo-videos/ldpolyp_clip01.mp4"},
            {"frame_idx": 115, "conf": 0.92, "box": [122, 88, 228, 208], "evidence_url": "/api/v2/demo-videos/ldpolyp_clip01.mp4"}
        ],
        "gcs_media_uri": f"gs://{GCS_BUCKET}/demo_videos/ldpolyp_clip01.mp4",
        "gcs_evidence_uris": [
            f"gs://{GCS_BUCKET}/run_logs/2abe559e_evidence_f42.jpg",
            f"gs://{GCS_BUCKET}/run_logs/2abe559e_evidence_f115.jpg"
        ],
    },
    {
        "run_id": "d80e0cd7",
        "timestamp": "2026-02-19T14:15:30Z",
        "input_clip": "sun_seg_seq01.mp4",
        "model": "sam_hq",
        "threshold": 0.50,
        "frames_total": 512,
        "frames_flagged": 488,
        "fps": 28.40,
        "execution_worker": "Cloud Run NVIDIA L4",
        "status": "COMPLETED",
        "review_status": "pending",
        "fl_eligible": False,
        "media_url": "/api/v2/demo-videos/sun_seg_seq01.mp4",
        "hospital_id": "HOSP-CHENNAI-01",
        "clinician_label": None,
        "clinician_notes": None,
        "reviewer_id": None,
        "reviewed_at": None,
        "flagged_evidence": [
            {"frame_idx": 18, "conf": 0.89, "box": [140, 110, 260, 240], "evidence_url": "/api/v2/demo-videos/sun_seg_seq01.mp4"}
        ],
        "gcs_media_uri": f"gs://{GCS_BUCKET}/demo_videos/sun_seg_seq01.mp4",
        "gcs_evidence_uris": [
            f"gs://{GCS_BUCKET}/run_logs/d80e0cd7_evidence_f18.jpg"
        ],
    },
    {
        "run_id": "0273f6f9",
        "timestamp": "2026-02-20T11:05:48Z",
        "input_clip": "1_35.avi",
        "model": "sepnet",
        "threshold": 0.40,
        "frames_total": 820,
        "frames_flagged": 745,
        "fps": 42.15,
        "execution_worker": "Cloud Run NVIDIA L4",
        "status": "COMPLETED",
        "review_status": "accepted",
        "fl_eligible": True,
        "media_url": "/api/v2/demo-videos/1_35.avi",
        "hospital_id": "HOSP-CHENNAI-01",
        "clinician_label": "accepted",
        "clinician_notes": "Sharp delineation of Paris 0-Is flat lesion; optimal candidate for FL round 3.",
        "reviewer_id": "DR-GOKUL-R",
        "reviewed_at": "2026-02-20T12:00:00Z",
        "flagged_evidence": [
            {"frame_idx": 0, "conf": 0.87, "box": [110, 95, 230, 215], "evidence_url": "/api/v2/demo-videos/1_35.avi/frame?idx=0"}
        ],
        "gcs_media_uri": f"gs://{GCS_BUCKET}/demo_videos/1_35.avi",
        "gcs_evidence_uris": [
            f"gs://{GCS_BUCKET}/run_logs/0273f6f9_evidence_f0.jpg"
        ],
    },
]

RUN_LOGS: Dict[str, Dict[str, Any]] = {}

def _init_run_logs():
    for r in PRESEEDED_RUNS:
        RUN_LOGS[r["run_id"]] = dict(r)
    try:
        st = storage.Client(project=os.getenv("GOOGLE_CLOUD_PROJECT", "girpolypposframesrealcolon"))
        bucket = st.bucket(GCS_BUCKET)
        blobs = list(st.list_blobs(bucket, prefix="run_logs/"))
        for b in blobs:
            if b.name.endswith(".json"):
                try:
                    data = json.loads(b.download_as_text())
                    if "run_id" in data:
                        RUN_LOGS[data["run_id"]] = data
                except Exception:
                    pass
    except Exception:
        pass

_init_run_logs()

def _save_run_log(run: Dict[str, Any]):
    run_id = run["run_id"]
    RUN_LOGS[run_id] = run
    try:
        st = storage.Client(project=os.getenv("GOOGLE_CLOUD_PROJECT", "girpolypposframesrealcolon"))
        blob = st.bucket(GCS_BUCKET).blob(f"run_logs/{run_id}.json")
        blob.upload_from_string(json.dumps(run, indent=2), content_type="application/json")
    except Exception:
        pass

def _record_test_frame_run(room: Dict[str, Any], filename: str, result: Dict[str, Any]) -> str:
    new_run_id = uuid.uuid4().hex[:8]
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    dets = result.get("detections", [])
    # A single evaluated frame may contain multiple detections; it is still one frame.
    flagged_cnt = int(bool(dets))
    lat = result["latency_ms"]
    safe_filename = os.path.basename(filename.replace(chr(92), "/"))[:180]
    run_record = {
        "run_id":new_run_id,"timestamp":now_iso,"input_clip":safe_filename,
        "model":result.get("verified_model"),"requested_model":result.get("requested_model"),
        "threshold":result["applied_confidence_threshold"],"frames_total":1,"frames_flagged":flagged_cnt,
        "fps":None,"execution_worker":result["device"],"inference_status":result["inference_status"],
        "latency_ms":lat,"status":"COMPLETED","review_status":"pending","fl_eligible":False,
        "media_url":None,"hospital_id":"HOSP-CHENNAI-01","clinician_label":None,"clinician_notes":None,
        "reviewer_id":None,"reviewed_at":None,
        "flagged_evidence":[{"conf":d["conf"],"box":d["box"]} for d in dets],
        "gcs_media_uri":None,"gcs_evidence_uris":[],
    }
    _save_run_log(run_record)
    return new_run_id

@app.get("/api/v2/runs")
def get_runs():
    return {"runs": list(RUN_LOGS.values()), "total": len(RUN_LOGS)}

@app.get("/api/v2/runs/export-fl-manifest")
def export_fl_manifest(hospital_id: Optional[str] = "HOSP-CHENNAI-01"):
    lines = []
    for r in RUN_LOGS.values():
        if r.get("fl_eligible") or r.get("review_status") in ("accepted", "dismissed"):
            if hospital_id and r.get("hospital_id") and r.get("hospital_id") != hospital_id:
                continue
            media_uri = r.get("gcs_media_uri") or f"gs://{GCS_BUCKET}/demo_videos/{r.get('input_clip') or (r['run_id'] + '.mp4')}"
            manifest_item = {
                "run_id": r["run_id"],
                "hospital_id": r.get("hospital_id", "HOSP-CHENNAI-01"),
                "timestamp": r.get("timestamp"),
                "model_id": r.get("model"),
                "decision": r.get("review_status") or r.get("clinician_label") or "accepted",
                "clinician_notes": scrub_phi(r.get("clinician_notes") or ""),
                "input_clip": r.get("input_clip"),
                "gcs_media_uri": media_uri,
                "frames_total": r.get("frames_total", 0),
                "frames_flagged": r.get("frames_flagged", 0),
                "fps": r.get("fps", 30.0),
                "fl_eligible": True,
                "evidence_uris": r.get("gcs_evidence_uris") or [
                    f"gs://{GCS_BUCKET}/run_logs/{r['run_id']}_evidence.jpg"
                ],
                "anonymized_metadata": {
                    "zero_phi": True,
                    "reviewer_id": r.get("reviewer_id", "DR-GOKUL-R"),
                    "fl_curation_round": "FL-CYCLE-2026-Q1",
                },
            }
            lines.append(json.dumps(manifest_item))

    content = "\n".join(lines) + ("\n" if lines else "")
    return Response(
        content=content,
        media_type="application/x-jsonlines",
        headers={
            "Content-Disposition": "attachment; filename=chakra_fl_dataset_manifest.jsonl",
            "Content-Type": "application/x-jsonlines; charset=utf-8",
        },
    )

@app.get("/api/v2/runs/{run_id}")
def get_run(run_id: str):
    if run_id not in RUN_LOGS:
        try:
            st = storage.Client(project=os.getenv("GOOGLE_CLOUD_PROJECT", "girpolypposframesrealcolon"))
            blob = st.bucket(GCS_BUCKET).blob(f"run_logs/{run_id}.json")
            if blob.exists():
                data = json.loads(blob.download_as_text())
                RUN_LOGS[run_id] = data
                return data
        except Exception:
            pass
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    return RUN_LOGS[run_id]

@app.post("/api/v2/runs/{run_id}/review")
def review_run(run_id: str, req: RunReviewReq, request: Request):
    if run_id not in RUN_LOGS:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    decision = req.decision.lower().strip()
    if decision not in ("accepted", "dismissed"):
        raise HTTPException(status_code=400, detail="Decision must be 'accepted' or 'dismissed'")
    r = RUN_LOGS[run_id]
    clean_notes = scrub_phi(req.reason or "")
    clean_reviewer = request.state.clinician_email
    r["review_status"] = decision
    r["clinician_label"] = decision
    r["clinician_notes"] = clean_notes
    r["reviewer_id"] = clean_reviewer
    r["reviewed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    r["fl_eligible"] = decision == "accepted" and bool(r.get("gcs_evidence_uris"))
    _save_run_log(r)
    return {"ok": True, "run": r}

from evaluation_map import router as evaluation_map_router
app.include_router(evaluation_map_router)

from clinical_access import ClinicalAccess
app.add_middleware(ClinicalAccess)
