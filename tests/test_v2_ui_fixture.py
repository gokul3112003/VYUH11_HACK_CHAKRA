"""Serve the V2 UI at its real URL paths and exercise it against deterministic API fixtures."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
from playwright.sync_api import expect, sync_playwright
import pytest

ROOT = Path(__file__).resolve().parents[1]
ROOM = "123456"
NS = f"/api/v2/rooms/{ROOM}"
ACK = dict(verified=True, consent_id="SYNTHETIC-EXAMPLE")
REPORT = {"status": "PRELIMINARY", "pathology_status": "PENDING_HISTOPATHOLOGY",
          "narrative_source":"local_template", "narrative": {"findings_summary": "Synthetic room report."}, "abdm_fhir_r4": {}}
FEEDBACK = """window.chakraFeedback={emit(){}, async request(_,url,opt){const r=await fetch(url,opt);if(!r.ok)throw Error(r.status);return r;}};"""

@contextmanager
def http():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            page = self.path.split('?', 1)[0].split('/')[-1]
            if page in ("doctor", "admin", "phone"):
                self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
                self.wfile.write((ROOT / f"{page}.html").read_bytes())
            else:
                self.send_error(404)
    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=s.serve_forever,daemon=True).start()
    try:
        yield f"http://127.0.0.1:{s.server_port}"
    finally:
        s.shutdown(); s.server_close()

@pytest.fixture(scope="module")
def ui():
    with http() as url, sync_playwright() as p:
        b = p.chromium.launch()
        yield url, b
        b.close()

def mock(page, base):
    st = dict(actions=[], acknowledged=False, note_status=200, report_status=200, sign_status=503,
              sign_confirmed=False, frame_status="preview", sockets=[])
    def route(r):
        if not r.request.url.startswith(base):
            return r.abort()
        path = r.request.url[len(base):].split('?',1)[0]
        method = r.request.method
        if path.startswith('/v2/assets/'):
            return r.fulfill(status=200, content_type="text/javascript",body=FEEDBACK if path.endswith("operation-feedback.js") else "")
        if not path.startswith("/api/"):
            return r.continue_()
        if method in ("POST", "PATCH"):
            st["actions"].append((path, r.request.post_data_json if method == 'PATCH' or path.endswith(('voice-note','patient-consent','signoff','doctor-start','end-report')) else None))
        if path == "/api/v2/rooms" or path == NS:
            return r.fulfill(json={"code":ROOM, "patient_anonymized_id":"Synthetic case", "procedure_id":"DEMO",
                                    "model":"requested_model", "patient_consent":ACK if st["acknowledged"] else {"verified":False}})
        if path == NS + "/patient-consent":
            if method == "POST":
                st["acknowledged"] = True
            return r.fulfill(json={"ok": True, "patient_consent":ACK if st["acknowledged"] else {"verified":False}})
        if path == NS + "/doctor-start":
            return r.fulfill(json={"ok":True})
        if path == NS + "/voice-note":
            if st["note_status"] != 200:
                return r.fulfill(status=st["note_status"],json={"detail":"Note service unavailable"})
            body=r.request.post_data_json
            return r.fulfill(json={"ok":True,"parsed":{"parser":"local_regex","input_source":body["input_source"],"clinical_note":body["transcript"]}})
        if path == NS + "/end-report":
            return r.fulfill(status=st["report_status"],json={"draft":True,"report":REPORT} if st["report_status"]==200 else {"detail":"Draft service unavailable"})
        if path == NS + "/signoff":
            return r.fulfill(status=st["sign_status"],json={
                "commit_confirmed":st["sign_confirmed"],"report":dict(REPORT,status="FINAL_HITL_APPROVED"),"bigquery":{"bq_errors":[]}
            } if st["sign_status"]==200 else {"detail":"Warehouse unavailable"})
        if path == NS + "/config":
            return r.fulfill(json={"ok":True})
        if path == NS + "/admin-test-frame":
            inferred=st["frame_status"]=="inference"
            return r.fulfill(json={"inference_status":st["frame_status"], "device":"NVIDIA L4" if inferred else "CPU preview",
                                   "verified_model":"ran_model" if inferred else None,"requested_model":"requested_model",
                                   "applied_confidence_threshold":.45 if inferred else None, "frame_count":1,
                                   "count":2 if inferred else 0,"latency_ms":31.2 if inferred else None})
        if path == "/api/v2/catalog":
            return r.fulfill(json={"models":[]})
        if path == "/api/v2/demo-videos":
            return r.fulfill(json={"videos":[]})
        if path == "/api/v2/runs":
            return r.fulfill(json={"runs":[]})
        if path == "/api/warmup":
            return r.fulfill(json={"status":"unverified"})
        return r.fulfill(status=404,json={"detail":"No fixture"})
    page.route("**/*",route)
    page.route_web_socket("**/ws/v2/**", lambda ws:st["sockets"].append(ws))
    return st

def test_doctor_consent_note_provenance_and_signoff(ui):
    base,b=ui;page=b.new_page(viewport={"width":390,"height":844}); errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.add_init_script("""window.SpeechRecognition=class{start(){queueMicrotask(()=>this.onerror());}};""")
    st=mock(page,base)
    page.goto(f"{base}/v2/doctor?code={ROOM}")
    expect(page.locator("#pId")).to_have_text("DEMO")
    start=page.get_by_role("button",name="Start Procedure")
    ack=page.get_by_role("button",name="Record demo acknowledgement")
    expect(start).to_be_disabled()
    expect(ack).to_be_disabled()
    page.get_by_label("I understand that this is a synthetic demo.").check()
    expect(ack).to_be_disabled()
    page.get_by_label("I agree to send the synthetic demo data to this room.").check()
    expect(ack).to_be_enabled()
    ack.click();expect(start).to_be_enabled()
    assert st["actions"][0][1]["aware_of_procedure"] and st["actions"][0][1]["consent_data_sharing"]
    draft=page.get_by_role("textbox", name="Review or edit note text")
    page.get_by_role("button",name="Hold to Dictate / Voice Command").click()
    expect(page.locator("#voiceLog")).to_contain_text("Nothing was submitted")
    expect(draft).to_have_value("")
    page.get_by_role("button",name="Load sample into draft").click()
    expect(page.locator("#noteSource")).to_contain_text("sample text")
    assert not any(path.endswith('/voice-note') for path,_ in st["actions"])
    draft.fill("Reviewed synthetic note")
    save=page.get_by_role("button",name="Confirm & save note")
    expect(save).to_be_disabled()
    start.click();expect(save).to_be_enabled()
    st["note_status"]=503;save.click()
    expect(page.locator("#voiceLog")).to_contain_text("Could not verify note save")
    expect(draft).to_have_value("Reviewed synthetic note")
    st["note_status"]=200;save.click()
    expect(page.locator("#voiceLog")).to_contain_text("typed or pasted text · local rules: Reviewed synthetic note")
    expect(draft).to_have_value("")
    st["sockets"][0].send(json.dumps({
        "type":"hud_frame","inference_status":"preview","device":"CPU preview","requested_model":"requested_model",
        "verified_model":None,"detections":[{"conf":.99}],"latency_ms":None
    }))
    expect(page.locator("#hudStatus")).to_contain_text("PREVIEW ONLY")
    expect(page.locator("#pModel")).to_contain_text("verified: none reported")
    expect(page.locator("#tConf")).to_have_text("--")
    st["sockets"][0].send(json.dumps({"type":"findings_updated","findings":[{"id":"FND-001","status":"pending_review","conf":.9}]}))
    expect(page.locator("#findingsList")).to_contain_text("Pending review")
    expect(page.get_by_role("button",name="Accept FND-001")).to_be_visible()
    end=page.get_by_role("button",name="End Procedure & Generate Report")
    st["report_status"]=503;end.click()
    expect(page.locator("#reportState")).to_contain_text("No report draft verified")
    expect(page.locator("#signBtn")).to_be_disabled()
    page.get_by_role("button",name="Close",exact=True).click()
    st["report_status"]=200;end.click()
    expect(page.locator("#reportState")).to_contain_text("not been signed or committed")
    expect(page.locator("#repBody")).to_contain_text("Narrative source: Local template")
    page.locator("#hitlChk").check()
    page.locator("#signBtn").click()
    expect(page.locator("#reportState")).to_contain_text("warehouse write not verified")
    st["sign_status"]=200;st["sign_confirmed"]=True;page.locator("#signBtn").click()
    expect(page.locator("#reportState")).to_contain_text("server confirmed the BigQuery write")
    expect(page.locator("#signBtn")).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    assert not errors,errors
    page.close()

def test_admin_single_frame_preview_and_inference(ui):
    base,b=ui;page=b.new_page();st=mock(page,base)
    page.goto(f"{base}/v2/admin#setup")
    expect(page.locator("#codeBox")).to_have_text(ROOM)
    page.locator("#testFile").set_input_files({"name":"fixture.jpg","mimeType":"image/jpeg","buffer":b"test fixture"})
    button=page.get_by_role("button",name="Check one uploaded frame")
    button.click()
    expect(page.locator("#testMeta")).to_contain_text("Preview only. No detector ran")
    expect(page.locator("#testMeta")).not_to_contain_text("Candidates: 0")
    st["frame_status"]="inference";button.click()
    expect(page.locator("#testMeta")).to_contain_text("Verified model: ran_model")
    expect(page.locator("#testMeta")).to_contain_text("Requested model: requested_model")
    expect(page.locator("#testMeta")).to_contain_text("31.2 ms for this frame")
    page.close()

def test_phone_does_not_capture_before_acknowledgement(ui):
    base,b=ui;page=b.new_page()
    page.add_init_script("""Object.defineProperty(navigator,'mediaDevices',{value:{enumerateDevices:async()=>[],getUserMedia:async()=>{throw new DOMException('test','NotAllowedError')}}});""")
    st=mock(page,base)
    page.goto(f"{base}/v2/phone?code={ROOM}")
    expect(page.locator("#status")).to_contain_text("Paired")
    page.get_by_role("button",name="Use Live Phone Camera").click()
    expect(page.locator("#txStat")).to_contain_text("record the synthetic demo acknowledgement first")
    expect(page.locator("#chkAware")).not_to_be_checked()
    expect(page.locator("#chkAware")).to_be_disabled()
    assert not st["actions"]
    st["sockets"][-1].send(json.dumps({"type":"patient_consent_updated","patient_consent":ACK}))
    expect(page.locator("#consentMsg")).to_contain_text("acknowledgement recorded")
    page.get_by_role("button",name="Use Live Phone Camera").click()
    expect(page.locator("#txStat")).to_contain_text("permission denied")
    expect(page.locator("#txStat")).to_contain_text("no sample was started")
    page.close()
