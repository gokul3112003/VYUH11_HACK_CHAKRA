"""Actual Chromium E2E for the local guest reviewer; no browser API mocks."""
import json
import os
import re
from playwright.sync_api import expect, sync_playwright

BASE = os.environ.get("CHAKRA_GUEST_URL", "http://127.0.0.1:8782")
chromium = os.environ.get("CHAKRA_CHROMIUM")
trace = []

with sync_playwright() as p:
    options = {"args": ["--disable-gpu"]}
    if chromium:
        options["executable_path"] = chromium
    browser = p.chromium.launch(**options)
    context = browser.new_context(viewport={"width":1440,"height":900})
    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(BASE+"/") else route.abort())
    page = context.new_page()
    page.goto(BASE + "/v2/doctor")
    expect(page.get_by_role("heading", name="Guest sign-in")).to_be_visible()
    expect(page.get_by_role("heading", name="Reviewer evidence")).to_have_count(0)
    assert context.request.get(BASE+"/api/v2/demo-videos").status==401
    page.get_by_label("Guest ID", exact=True).fill("guest")
    page.get_by_label("Password", exact=True).fill("incorrect")
    page.get_by_role("button", name="Sign in as guest").click()
    expect(page.get_by_role("alert")).to_have_text("Guest ID or password does not match.")
    page.get_by_label("Guest ID", exact=True).fill("guest")
    page.get_by_label("Password", exact=True).fill("chakra-demo")
    page.get_by_role("button", name="Sign in as guest").click()
    expect(page.get_by_role("heading", name="Try the guest workflow.")).to_be_visible()
    evidence=page.get_by_role("region", name="Reviewer evidence")
    expect(evidence).to_be_visible()
    expect(evidence).to_contain_text("The browser walkthrough used typed input")
    expect(evidence).to_contain_text("a cold Docker Compose run, live microphone")
    expect(evidence).to_contain_text("offline Whisper")
    trace.append("signed-out gate, wrong password, genuine browser form login, and signed-in reviewer evidence")

    page.get_by_role("link", name="Open Backend Console").click()
    expect(page.locator("#codeBox")).to_have_text(re.compile(r"^[0-9]{6}$"))
    code=page.locator("#codeBox").inner_text()
    assert context.request.get(BASE+f"/api/v2/rooms/{code}").status==200
    page.locator("#workerSel").select_option("cpu_preview")
    page.get_by_role("button",name="Apply Live Configuration").click()
    expect(page.locator("#cfgMsg")).to_contain_text("cpu_preview")
    trace.append("same session created and configured a local preview room")

    phone=context.new_page()
    phone.goto(BASE+f"/v2/phone?code={code}")
    expect(phone.locator("#status")).to_contain_text("Paired")
    doctor=context.new_page()
    doctor.goto(BASE+f"/v2/doctor?code={code}")
    if not doctor.locator("#pId").inner_text().startswith("PROC-"):
        connect=doctor.get_by_role("button",name="Pair HUD")
        if connect.is_visible():
            connect.click()
    expect(doctor.locator("#pId")).to_have_text(re.compile(r"PROC-"))
    expect(doctor.get_by_role("button",name="Start Procedure")).to_be_disabled()
    doctor.locator("#demoAware").check()
    doctor.locator("#demoSharing").check()
    doctor.get_by_role("button",name="Record demo acknowledgement").click()
    expect(doctor.locator("#demoAckState")).to_contain_text("Acknowledgement recorded")
    doctor.get_by_role("button",name="Start Procedure").click()
    phone.get_by_role("button",name="Stream Clip").click()
    expect(doctor.locator("#hudStatus")).to_contain_text("PREVIEW ONLY",timeout=16000)
    trace.append("authenticated Phone and Doctor paired by actual WebSockets and streamed the included signal as preview")

    doctor.get_by_role("button",name="Patient history",exact=True).click()
    expect(doctor.get_by_role("heading",name="Patient evidence map")).to_be_visible()
    doctor.get_by_role("button",name="Close history",exact=True).click()
    note=doctor.get_by_role("textbox",name="Review or edit note text")
    note.fill("BBPS right 2 transverse 3 left 2; 8 millimeters observation in sigmoid.")
    doctor.get_by_role("button",name="Confirm & save note").click()
    expect(doctor.locator("#voiceLog")).to_contain_text("typed or pasted text")
    expect(doctor.locator("#tLoc")).to_have_text("Sigmoid colon")
    expect(doctor.locator("#bbpsTxt")).to_contain_text("7/9")
    doctor.get_by_role("button",name="End Procedure & Generate Report").click()
    expect(doctor.locator("#repBody")).to_contain_text("PRELIMINARY")
    expect(doctor.locator("#repBody")).to_contain_text("PENDING_HISTOPATHOLOGY")
    expect(doctor.locator("#signBtn")).to_be_disabled()
    resp=context.request.post(BASE+f"/api/v2/rooms/{code}/signoff",headers={"Origin":BASE},data={"hitl_attested":True})
    assert resp.status==403
    trace.append("fictional history, reviewed typed note and unsigned preliminary report; sign-off refused")

    page.goto(BASE)
    page.get_by_role("button",name="Sign out").click()
    expect(page.get_by_role("heading",name="Guest sign-in")).to_be_visible()
    expect(page.get_by_role("heading", name="Reviewer evidence")).to_have_count(0)
    assert context.request.get(BASE+f"/api/v2/rooms/{code}").status==401
    trace.append("logout revoked the same session")
    context.close()
    browser.close()
print(json.dumps(trace,indent=2))
