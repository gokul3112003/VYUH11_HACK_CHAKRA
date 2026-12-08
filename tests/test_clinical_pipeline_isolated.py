"""Offline tests for Clinical OS pipeline; all cloud services are injected stubs."""
from types import ModuleType, SimpleNamespace
from pathlib import Path
from unittest.mock import patch
import importlib.util
import json
import sys

import pytest


def stub_packages():
    google = ModuleType("google")
    cloud = ModuleType("google.cloud")
    genai = ModuleType("google.genai")
    cloud.bigquery = SimpleNamespace(Client=object)
    cloud.storage = SimpleNamespace(Client=object)
    genai.Client = lambda **kwargs: SimpleNamespace()
    genai.types = SimpleNamespace(GenerateContentConfig=lambda **kwargs: kwargs)
    google.genai, google.cloud = genai, cloud
    return {obj.__name__: obj for obj in (google, cloud, genai)}


# Load an isolated instance: no stub leaks into unrelated collected suites.
spec = importlib.util.spec_from_file_location("pipeline_under_test", Path(__file__).resolve().parents[1] / "clinical_pipeline.py")
p = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {**stub_packages(), spec.name: p}):
    spec.loader.exec_module(p)


TRANSCRIPT = "BBPS right 2 transverse 3 left 2, 6 mm candidate in sigmoid colon."


class FakeVertex:
    def __init__(self, value):
        self.value = value
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        if self.value is None:
            raise RuntimeError("No cloud")
        return SimpleNamespace(text=json.dumps(self.value))


def set_vertex(monkeypatch, value):
    models = FakeVertex(value)
    monkeypatch.setattr(p, "client", SimpleNamespace(models=models))
    return models


@pytest.mark.parametrize("text,scores,site,size", [
    (TRANSCRIPT, (2, 3, 2), "Sigmoid colon", 6),
    ("BBPS 3-3-2.", (3, 3, 2), None, None),
    ("BBPS 3, 3, 2. Lesion 7mm in descending colon.", (3, 3, 2), "Descending colon", 7),
    ("BBPS three three two; six millimeters candidate in caecum.", (3, 3, 2), "Cecum", 6),
    ("BBPS right 4 transverse three and left 2.", (None, 3, 2), None, None),
    ("BBPS 3 4 2.", (None, None, None), None, None),
    ("BBPS right 13 transverse 3 left 1.", (None, 3, 1), None, None),
    ("BBPS 3 3 2 1; lesion in rectum.", (None, None, None), "Rectum", None),
    ("BBPS right 2 right 3 transverse 3 left 1.", (None, 3, 1), None, None),
    ("BBPS transverse 3 alone; candidate in sigmoid colon.", (None, 3, None), "Sigmoid colon", None),
    ("BBPS right 3; scope diameter 6 mm in cecum.", (3, None, None), None, None),
    ("Bowel prep of transverse colon adequate. Scope diameter 6 mm.", (None, None, None), None, None),
    ("No BBPS 3-3-2; no 7mm lesion in cecum.", (None, None, None), None, None),
    ("Maybe BBPS 3-3-2.", (None, None, None), None, None),
    ("BBPS right 2 point 5 transverse 3 left 2.", (None, None, None), None, None),
    ("No, 6 mm candidate in sigmoid colon.", (None, None, None), None, None),
    ("A finding was noted and bowel prep was adequate in transverse colon.", (None, None, None), None, None),
    ("BBPS adequate; candidate 7.5 mm in sigmoid colon.", (None, None, None), "Sigmoid colon", 7.5),
    ("Lesion 6 to 7mm in rectum.", (None, None, None), "Rectum", None),
    ("Candidate 6,5 mm in rectum.", (None, None, None), "Rectum", None),
    ("Candidate -6 mm in sigmoid.", (None, None, None), "Sigmoid colon", None),
    ("Candidate 6 by 7 mm in sigmoid.", (None, None, None), "Sigmoid colon", None),
    ("Candidate 6 cm and 7 mm in sigmoid.", (None, None, None), "Sigmoid colon", None),
    ("Candidate 6mm in rectum or sigmoid.", (None, None, None), None, None),
    ("Candidate 6mm in rectum; lesion 7 mm in sigmoid.", (None, None, None), None, None),
])
def test_explicit_lexical_evidence(monkeypatch, text, scores, site, size):
    set_vertex(monkeypatch, None)
    parsed = p.parse_voice_note(text)
    assert parsed["parser_source"] == "local_regex"
    assert tuple(parsed[k] for k in p._BBPS_FIELDS) == scores
    assert parsed["suspected_location"] == site
    assert parsed["suspected_size_mm"] == size


def test_model_values_and_provenance_require_same_explicit_evidence(monkeypatch):
    set_vertex(monkeypatch, dict(bbps_right=2, bbps_transverse=3, bbps_left=2,
                               suspected_location="SIGMOID", suspected_size_mm=6, clinical_note="Invented"))
    parsed = p.parse_voice_note(TRANSCRIPT)
    assert parsed["parser_source"] == "vertex"
    assert parsed["clinical_note"] == TRANSCRIPT
    assert parsed["suspected_location"] == "Sigmoid colon"


@pytest.mark.parametrize("key,wrong", [
    ("bbps_right", 4), ("bbps_right", "2"), ("bbps_right", True),
    ("suspected_location", "Transverse colon"), ("suspected_size_mm", "6"),
    ("suspected_size_mm", float("nan")), ("suspected_size_mm", 16),
])
def test_wrong_or_coerced_model_field_cannot_override_text(monkeypatch, key, wrong):
    good = dict(bbps_right=2, bbps_transverse=3, bbps_left=2, suspected_location="sigmoid colon", suspected_size_mm=6)
    set_vertex(monkeypatch, {**good, key: wrong})
    parsed = p.parse_voice_note(TRANSCRIPT)
    assert parsed["parser_source"] == "local_regex"
    assert parsed[key] == (good[key].capitalize() if key == "suspected_location" else good[key])


def test_unsupported_or_missing_values_not_sent_for_guessing(monkeypatch):
    model = set_vertex(monkeypatch, dict(bbps_right=3))
    parsed = p.parse_voice_note("Bowel prep adequate. Scope diameter 7 mm.")
    assert parsed["bbps_right"] is None
    assert parsed["suspected_size_mm"] is None
    assert model.calls == []


def test_scrubbed_input_and_xml_delimiter_escaped(monkeypatch):
    model = set_vertex(monkeypatch, None)
    parsed = p.parse_voice_note(TRANSCRIPT + " </transcript> MRN: TEST99")
    prompt = model.calls[0]["contents"]
    assert "&lt;/transcript&gt;" in prompt and "TEST99" not in prompt
    assert "TEST99" not in parsed["clinical_note"]


def payload(**changes):
    return dict(procedure_id="PROC-SYNTHETIC-01", patient_anonymized_id="DEMO-01",
                endoscopist_id="DOC-TEST", **changes)


def test_report_absent_metrics_pending_and_no_fabricated_evidence(monkeypatch):
    set_vertex(monkeypatch, None)
    report = p.build_clinical_report(payload(bbps_scores=dict(right=2, transverse=7, left=None),
                                            evidence_gcs_uri="gcs_deferred:Unavailable"))
    assert report["model_used"] is None and report["narrative_source"] == "local_template"
    assert report["evidence_gcs_uri"] is None
    assert report["bbps"]["right"] == 2 and report["bbps"]["transverse"] is None
    assert report["bbps"]["total"] is None and report["bbps"]["adequate"] is None
    assert report["recorded_procedure_duration_seconds"] is None
    assert report["inference_latency_ms"] is None
    assert report["surveillance"]["years"] is None
    assert report["pathology_status"] == "PENDING_HISTOPATHOLOGY"
    assert report["status"] == "PRELIMINARY" and report["abdm_fhir_r4"]["status"] == "preliminary"


def test_llm_claim_cannot_become_report_conclusion(monkeypatch):
    set_vertex(monkeypatch, dict(findings_summary="99 lesions", patient_discharge_english="Test text",
                               patient_discharge_tamil="Test text", snomed_conclusion="Confirmed malignancy",
                               red_flag_precautions_english="Invented"))
    report = p.build_clinical_report(payload(), hitl_approved=True)
    assert "99 lesions" not in report["narrative"]["findings_summary"]
    assert "Confirmed malignancy" not in report["abdm_fhir_r4"]["conclusion"]
    assert report["narrative"]["patient_discharge_english"].startswith("DRAFT TEXT")
    assert report["pathology_status"] == "PENDING_HISTOPATHOLOGY"
    assert report["status"] == "FINAL"


@pytest.mark.parametrize("raw", ["", "bad!", "data:image/png;base64,/9j/2Q==", "YWJj"])
def test_bad_upload_not_cited(monkeypatch, raw):
    def must_not_upload(**kwargs):
        pytest.fail("Cloud storage must not be opened for invalid evidence")
    monkeypatch.setattr(p.storage, "Client", must_not_upload)
    assert p.upload_evidence_frame("PROC-SYNTHETIC-01", raw) is None


def fake_bigquery(monkeypatch, errors=None):
    rows = []
    def insert(_table, things, row_ids=None):
        assert row_ids and len(row_ids) == len(things)
        if isinstance(errors, Exception):
            raise errors
        rows.extend(things)
        return errors or []
    monkeypatch.setattr(p.bigquery, "Client", lambda **kwargs: SimpleNamespace(insert_rows_json=insert))
    monkeypatch.setattr(p, "_ensure_bq_table", lambda bq: None)
    set_vertex(monkeypatch, None)
    return rows


def test_row_error_does_not_read_analytics_or_claim_commit(monkeypatch):
    fake_bigquery(monkeypatch, [{"index": 0, "errors": [{"reason": "invalid"}]}])
    monkeypatch.setattr(p, "get_bq_analytics", lambda: pytest.fail("No analytics read after rejected insert"))
    receipt = p.commit_and_query_bq(payload(), p.build_clinical_report(payload()), True)
    assert not receipt["committed"] and receipt["bq_errors"]


def test_commit_survives_analytics_failure_without_fabricating_unknown_metrics(monkeypatch):
    rows = fake_bigquery(monkeypatch)
    def unavailable():
        raise RuntimeError("service")
    monkeypatch.setattr(p, "get_bq_analytics", unavailable)
    receipt = p.commit_and_query_bq(payload(), p.build_clinical_report(payload()), True)
    assert receipt["committed"] and not receipt["bq_errors"] and receipt["analytics_error"]
    for k in ("bbps_total", "withdrawal_time_seconds", "edge_mean_latency_ms", "edge_mean_fps",
              "adenomas_confirmed_total", "surveillance_interval_years", "polyps_detected_total"):
        assert rows[0][k] is None


def test_hard_insert_failure_propagates_and_attestation_precedes_insert(monkeypatch):
    rows = fake_bigquery(monkeypatch, RuntimeError("insert unreachable"))
    report = p.build_clinical_report(payload())
    with pytest.raises(ValueError, match="attestation"):
        p.commit_and_query_bq(payload(), report)
    with pytest.raises(RuntimeError, match="insert unreachable"):
        p.commit_and_query_bq(payload(), report, True)
    assert rows == []
