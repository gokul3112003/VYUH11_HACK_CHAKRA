import importlib
import os
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

os.environ["CHAKRA_VOICE_DEMO_ENABLED"] = "1"
guest = importlib.import_module("guest_review")
BASE = "http://127.0.0.1"
ORIGIN = {"origin": BASE}


@pytest.fixture
def reviewer():
    return guest.GuestReviewer()


def connect(app):
    return TestClient(app, base_url=BASE)


def login(client, password="chakra-demo", headers=ORIGIN):
    return client.post("/login", headers=headers, data={"guest_id": "guest", "password": password},
                       follow_redirects=False)


def ws_headers(client, **overrides):
    token = client.cookies.get(guest.COOKIE)
    cookie = {"cookie": f"{guest.COOKIE}={token}"} if token else {}
    return {**ORIGIN, **cookie, **overrides}


def create_room(client):
    return client.post("/api/v2/rooms", headers=ORIGIN).json()["code"]


def test_signed_out_wrong_credentials_direct_access_and_cookie(reviewer):
    with connect(reviewer) as c:
        assert c.get("/v2/doctor", follow_redirects=False).headers["location"] == "/login"
        assert c.get("/api/v2/demo-videos").status_code == 401
        assert c.get("/judge/synthetic_chakra_test_signal.mp4").status_code == 401
        assert c.get("/v2/admin", headers={"x-goog-iap-jwt-assertion":"operator"}, follow_redirects=False).status_code == 303
        assert login(c, "wrong").status_code == 401
        assert not c.cookies
        assert login(c, headers={"origin":"https://foreign.invalid"}).status_code == 403
        response = login(c)
        assert response.status_code == 303
        assert "HttpOnly" in response.headers["set-cookie"] and "SameSite=strict" in response.headers["set-cookie"]
        assert c.get("/").status_code == 200 and "Try the guest workflow" in c.get("/").text
        assert c.post("/api/v2/rooms", headers={"origin":"https://foreign.invalid"}).status_code == 403
        assert c.get("/v2/doctor").headers["cache-control"] == "no-store"
    with TestClient(reviewer,base_url="http://network.invalid") as foreign:
        assert foreign.get("/login").status_code == 403


def test_room_and_websocket_private_to_one_guest_session(reviewer):
    with connect(reviewer) as first, connect(reviewer) as second, connect(reviewer) as anonymous:
        assert login(first).status_code == login(second).status_code == 303
        room = create_room(first)
        path = f"/api/v2/rooms/{room}"
        assert first.get(path).status_code == 200
        assert second.get(path).status_code == 404
        assert anonymous.get(path).status_code == 401
        ws_url = f"ws://127.0.0.1/ws/v2/{room}/phone"
        for denied in (second, anonymous):
            with pytest.raises(WebSocketDisconnect), denied.websocket_connect(ws_url,headers=ws_headers(denied)):
                pass
        with pytest.raises(WebSocketDisconnect), first.websocket_connect(ws_url,headers=ws_headers(first,origin="https://foreign.invalid")):
            pass
        with first.websocket_connect(ws_url,headers=ws_headers(first)):
            assert first.get(path).json()["phone_connected"]
            assert first.post("/logout",headers=ORIGIN,follow_redirects=False).status_code == 303
        assert first.get(path).status_code == 401


def test_expiry_revokes_http_and_live_socket(reviewer):
    with connect(reviewer) as c:
        login(c)
        room = create_room(c)
        token = c.cookies[guest.COOKIE]
        with c.websocket_connect(f"ws://127.0.0.1/ws/v2/{room}/doctor",headers=ws_headers(c)) as ws:
            reviewer.sessions[token].expires = time.monotonic() - 1
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1008
        assert c.get(f"/api/v2/rooms/{room}").status_code == 401


def test_report_remains_unsigned_and_warehouse_is_disabled(reviewer):
    with connect(reviewer) as c:
        login(c)
        room = create_room(c)
        path = f"/api/v2/rooms/{room}"
        assert c.post(path+"/patient-consent",headers=ORIGIN,json={"aware_of_procedure":True,"consent_data_sharing":True}).status_code == 200
        assert c.post(path+"/doctor-start",headers=ORIGIN).status_code == 200
        note=c.post(path+"/voice-note",headers=ORIGIN,json={"input_source":"manual_text","transcript":"BBPS right 2 transverse 3 left 2; 8 millimeters observation in sigmoid."}).json()
        assert note["parsed"]["suspected_location"] == "Sigmoid colon" and note["parsed"]["suspected_size_mm"] == 8
        draft=c.post(path+"/end-report",headers=ORIGIN).json()["report"]
        assert draft["status"] == "PRELIMINARY" and draft["pathology_status"] == "PENDING_HISTOPATHOLOGY"
        assert c.post(path+"/signoff",headers=ORIGIN,json={"hitl_attested":True}).status_code == 403
