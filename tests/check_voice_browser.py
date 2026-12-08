"""Actual local V2 UI and API. Injects browser transcript events; does not test a physical mic."""
import os,re
from playwright.sync_api import sync_playwright,expect

O=os.getenv("CHAKRA_TEST_ORIGIN","http://127.0.0.1:8768")
D=O.replace("127.0.0.1","localhost")
with sync_playwright() as p:
    b=p.chromium.launch()
    c=b.new_context(viewport={"width":1440,"height":900})
    c.route("**/*",lambda r:r.continue_() if r.request.url.startswith((O,D,"blob:")) else r.abort())
    c.add_init_script("""class SyntheticSpeechFixture {
      start(){ window.recFixture=this; }
      abort(){window.recFixture=null;}
    }
    Object.defineProperty(window,'SpeechRecognition',{value:SyntheticSpeechFixture});
    window.fixtureSay=(text,score)=>{
      const r=window.recFixture; if(!r) throw Error('fixture recognizer not armed');
      const result=[{transcript:text,confidence:score}];result.isFinal=true;
      r.onresult({resultIndex:0,results:[result]});
      window.recFixture=null;r.onend();
    };""")
    op=c.new_page();assert op.goto(O+"/v2/admin#setup").ok
    expect(op.locator("#codeBox")).to_have_text(re.compile(r"^\d{6}$"))
    code=op.locator("#codeBox").inner_text()
    def manual(page,phrase):
        page.get_by_label("Reviewed command text").fill("Chakra, "+phrase)
        page.get_by_role("button",name="Run reviewed text").click()
    op.wait_for_timeout(500)
    manual(op,"set confidence to eighty percent")
    expect(op.locator(".chakra-voice-control [role=status]")).to_contain_text("within 12 seconds")
    manual(op,"confirm action");expect(op.locator("#confVal")).to_have_text("0.80")
    manual(op,"select cpu preview")
    manual(op,"apply configuration");manual(op,"confirm action")
    expect(op.locator("#cfgMsg")).to_contain_text("0.80")
    dr=c.new_page();assert dr.goto(D+"/v2/doctor?code="+code).ok
    expect(dr.locator("#startBtn")).to_be_disabled()
    dr.locator("#demoAware").check();dr.locator("#demoSharing").check()
    dr.get_by_role("button",name="Record demo acknowledgement").click()
    expect(dr.locator("#startBtn")).to_be_enabled()
    dr.get_by_role("button",name="Enable voice commands").click()
    def say(phrase,score=.99):
        dr.wait_for_function("() => !!window.recFixture")
        dr.evaluate("([phrase,score])=>fixtureSay(phrase,score)",["Chakra, "+phrase,score])
    say("start demo")
    expect(dr.locator(".chakra-voice-control [role=status]")).to_contain_text("Ready")
    expect(dr.locator("#startBtn")).to_be_enabled()
    say("confirm action");expect(dr.locator("#endBtn")).to_be_enabled()
    say("note BBPS two three one. Eight millimeters observation in sigmoid.")
    expect(dr.locator("#noteDraft")).to_have_value(re.compile("BBPS two three one"))
    expect(dr.locator("#noteSource")).to_contain_text(re.compile('browser',re.I))
    say("save note");expect(dr.locator("#noteDraft")).not_to_be_empty()
    say("confirm action");expect(dr.locator("#noteDraft")).to_have_value("")
    expect(dr.locator("#bbpsTxt")).to_contain_text("2-3-1")
    expect(dr.locator("#tLoc")).to_contain_text(re.compile("sigmoid",re.I))
    say("sign off");expect(dr.locator(".chakra-voice-control [role=status]")).to_contain_text("not recognized")
    say("prepare report");expect(dr.locator(".chakra-voice-control [role=status]")).to_contain_text("Ready")
    say("confirm action")
    expect(dr.locator("#reportState")).to_contain_text("Preliminary report ready")
    expect(dr.locator("#signBtn")).to_be_disabled()
    b.close()
print("PASS: simulated Web Speech final events reached real V2 room, structured-note, and draft endpoints; no sign-off")
