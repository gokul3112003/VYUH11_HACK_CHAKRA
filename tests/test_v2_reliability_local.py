"""Integration checks for real V2 handlers with isolated upstream services."""
from unittest import TestCase, main as run_tests
from unittest.mock import patch
import asyncio, base64
import httpx
from fastapi.testclient import TestClient
from v2_isolated_app import main, FRAME

ctl = TestClient(main.app)
ops={"x-goog-iap-jwt-assertion":"operator"}
dr={"x-goog-iap-jwt-assertion":"clinician"}
payload={"aware_of_procedure":True,"consent_data_sharing":True}
jpg=base64.b64encode(FRAME).decode()

class TestV2(TestCase):
    def setUp(self):
        self.code=ctl.post("/api/v2/rooms",headers=ops).json()["code"]
        self.url=f"/api/v2/rooms/{self.code}"
        self.room=main.ROOMS[self.code]
    def post(self,path,body=None,headers=dr):
        return ctl.post(self.url+path,headers=headers,json=body)
    def get_started(self):
        self.assertEqual(self.post("/patient-consent",payload).status_code,200)
        self.assertEqual(self.post("/doctor-start").status_code,200)
    def voice(self,phrase="BBPS 2 3 1. 8 mm observation in sigmoid."):
        return self.post("/voice-note",{"transcript":phrase,"input_source":"manual_text"})
    def test_consent_and_role_gate(self):
        self.assertEqual(ctl.get("/v2/doctor").status_code,401)
        self.assertEqual(self.post("/doctor-start",headers=ops).status_code,403)
        self.assertEqual(self.post("/patient-consent",{}).status_code,400)
        self.assertEqual(self.post("/doctor-start").status_code,409)
        self.assertEqual(self.voice().status_code,409)
        self.get_started()
        self.assertEqual(self.post("/doctor-start").status_code,409)
        self.assertEqual(self.post("/patient-consent",payload).status_code,409)
    def test_consent_resets_for_changed_patient(self):
        self.assertEqual(self.post("/patient-consent",payload).status_code,200)
        r=ctl.patch(self.url+"/config",headers=ops,json={"patient_label":"DEMO-PATIENT-02"})
        self.assertEqual(r.status_code,200);self.assertFalse(self.room["patient_consent"]["verified"])
        self.assertEqual(self.post("/doctor-start").status_code,409)
    def test_voice_updates_fields_not_findings_and_reports_provenance(self):
        self.get_started()
        r=self.voice();self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["bbps_scores"],{"right":2,"transverse":3,"left":1})
        values=r.json()["parsed"]
        self.assertEqual(values["input_source"],"manual_text")
        self.assertEqual(values["parser"],"local_regex")
        self.assertIn("sigmoid",values["suspected_location"].lower())
        self.assertEqual(values["suspected_size_mm"],8)
        self.assertFalse(self.room["findings"])
    def test_preview_does_not_become_inference(self):
        r=ctl.post(self.url+"/admin-test-frame",headers=ops,files={"file":("a.jpg",FRAME,"image/jpeg")})
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json()["inference_status"],"preview")
        self.assertIsNone(r.json()["latency_ms"])
        self.assertIsNone(r.json()["count"])
        self.assertNotIn("run_id",r.json())
        self.get_started()
        asyncio.run(main._process_phone_frame(self.code,{"image_b64":jpg}))
        self.assertEqual(self.room["frames_processed"],0)
        self.assertEqual(self.room["frames_previewed"],1)
        self.assertFalse(self.room["latencies"])
    def evaluate(self,model="yolovit_yolo",conf=.85):
        async def worker(url,**kwargs):
            self.assertEqual(kwargs["params"],{"conf":.80,"model":"yolovit_yolo"})
            return httpx.Response(200,request=httpx.Request("POST",url),json={
                "device":"Worker test boundary","model_id":model,"latency_ms":19,"detections":[{"conf":conf,"box":[1,1,2,2]}],"overlay_jpg_b64":jpg,
            })
        with patch.object(main.HTTP_CLIENT,"post",worker):
            return asyncio.run(main._evaluate_frame(self.room,FRAME,3))
    def test_cutoff_and_checkpoint_mismatch_do_not_masquerade_as_success(self):
        self.room["conf"]=.80
        self.assertEqual(self.evaluate(model="different")["inference_status"],"preview")
        self.assertEqual(self.evaluate(conf=.79)["inference_status"],"preview")
        result=self.evaluate()
        self.assertEqual(result["verified_model"],"yolovit_yolo")
        self.assertEqual(result["applied_confidence_threshold"],.8)
    def test_draft_no_writes_and_requires_review(self):
        self.get_started();self.voice()
        self.room["findings"]=[{"id":"TEST","status":"pending","thumb_b64":jpg,"pathology":"PENDING"}]
        self.assertEqual(self.post("/end-report").status_code,409)
        self.assertEqual(self.post("/finding-review",{"finding_id":"TEST","decision":"accepted"}).status_code,200)
        with patch.object(main,"upload_evidence_frame",side_effect=AssertionError("draft tried storage")), patch.object(main,"_save_run_log",side_effect=AssertionError("draft tried log")):
            r=self.post("/end-report")
        self.assertEqual(r.status_code,200,r.text); self.assertTrue(r.json()["draft"])
        self.assertIsNone(self.room["last_payload"]["evidence_gcs_uri"])
        self.assertEqual(self.post("/signoff",{"hitl_attested":False}).status_code,400)
    def test_rejection_and_uncertain_write_are_not_a_receipt(self):
        self.get_started();self.voice();self.assertEqual(self.post("/end-report").status_code,200)
        with patch.object(main,"commit_and_query_bq",return_value={"bq_errors":[{"message":"rejected"}]}) as writer:
            bad=self.post("/signoff",{"hitl_attested":True})
            again=self.post("/signoff",{"hitl_attested":True})
        self.assertEqual(bad.status_code,503);self.assertEqual(again.status_code,409)
        self.assertEqual(writer.call_count,1);self.assertNotIn("signoff_receipt",self.room)
    def test_success_requires_receipt_and_is_idempotent_in_room(self):
        self.get_started();self.voice();self.assertEqual(self.post("/end-report").status_code,200)
        with patch.object(main,"commit_and_query_bq",return_value={"bq_errors":[],"committed":True}) as writer:
            a=self.post("/signoff",{"hitl_attested":True}); b=self.post("/signoff",{"hitl_attested":True})
        self.assertEqual(a.status_code,200,a.text);self.assertTrue(a.json()["commit_confirmed"])
        self.assertEqual(a.json(),b.json());self.assertEqual(writer.call_count,1)

if __name__=="__main__":
    run_tests(verbosity=2)
