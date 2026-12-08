"""Synthetic-only loopback harness. No actual identity, inference, cloud client or write.
Do not use this module as a deployment entry point.
"""
import sys, types, httpx
import os
for key in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","http_proxy","https_proxy","all_proxy"):
    os.environ.pop(key,None)
from urllib.parse import urlsplit
from pathlib import Path
from io import BytesIO
import base64
from PIL import Image

def module(name):
    m = types.ModuleType(name)
    sys.modules[name] = m
    if "." in name:
        parent, child = name.rsplit(".", 1)
        setattr(sys.modules.get(parent) or module(parent), child, m)
    return m

class Blocked:
    def __init__(self,*a,**kw):
        raise RuntimeError("Cloud clients disabled in isolated rehearsal")
cloud = module("google.cloud")
cloud.storage = module("google.cloud.storage"); cloud.storage.Client = Blocked
cloud.bigquery = module("google.cloud.bigquery"); cloud.bigquery.Client = Blocked
module("google.api_core.exceptions").NotFound=type("NotFound",(Exception,),{})
module("google.auth.transport.requests").Request=Blocked
module("google.oauth2.id_token").verify_token=Blocked
genai=module("google.genai")
genai.types=module("google.genai.types")
genai.types.GenerateContentConfig=lambda **kw:kw
def offline(*args,**kwargs):
    raise RuntimeError("Vertex disabled in the isolated rehearsal")
genai.Client=lambda **kw:types.SimpleNamespace(models=types.SimpleNamespace(generate_content=offline))

import main
import clinical_access

def simulated_identity(token):
    if token in {"operator","clinician"}:
        return f"{token}@test.invalid",token
    raise ValueError("Invalid isolated identity")
clinical_access.identify = simulated_identity

async def reject_worker(*args,**kwargs):
    raise httpx.ConnectError("External detection disabled in isolated rehearsal")
main.HTTP_CLIENT.post=reject_worker
main.HTTP_CLIENT.get=reject_worker
main.storage.Client=Blocked
main.RUN_LOGS.clear()
media = Path(__file__).resolve().parents[1] / "judge" / "synthetic_chakra_test_signal.mp4"
from starlette.responses import JSONResponse, FileResponse, HTMLResponse

def make_test_frame():
    im=Image.new("RGB",(36,24),(18,76,62))
    buffer=BytesIO()
    im.save(buffer,format="JPEG")
    return buffer.getvalue()

FRAME=make_test_frame()
def in_memory_warehouse(payload,report,hitl_approved=False):
    raise RuntimeError("Warehouse writes disabled in isolated rehearsal")

main.commit_and_query_bq=in_memory_warehouse

class IsolatedLoopback:
    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http","websocket"}:
            return await main.app(scope,receive,send)
        headers=dict(scope["headers"])
        host=headers.get(b"host",b"").decode()
        h=host.split(":")[0]
        if h not in {"127.0.0.1","localhost"}:
            if scope["type"] == "websocket":
                return await send({"type":"websocket.close","code":1008})
            from starlette.responses import PlainTextResponse
            return await PlainTextResponse("Loopback only",403)(scope,receive,send)
        if scope["type"] == "http" and scope.get("method") in {"GET", "HEAD"}:
            path=scope.get("path")
            if path=="/":
                port=host.split(":")[-1] if ":" in host else "8080"
                if not port.isdigit():
                    port="8080"
                index=media.with_name("index.html").read_text().replace("JUDGE_PORT",port)
                return await HTMLResponse(index)(scope,receive,send)
            if path=="/api/v2/demo-videos":
                name=media.name
                return await JSONResponse({"videos":[{"name":name,"stream_url":"/judge/"+name,"format":"mp4","size_bytes":media.stat().st_size}]})(scope,receive,send)
            if path=="/judge/"+media.name:
                return await FileResponse(media,media_type="video/mp4")(scope,receive,send)
        chosen="clinician" if h=="localhost" else "operator"
        # Inject synthetic identity only within this separate loopback harness.
        parts=[(k,v) for k,v in scope["headers"] if k not in {b"x-goog-iap-jwt-assertion",b"origin"}]
        parts.extend([(b"x-goog-iap-jwt-assertion",chosen.encode()),(b"origin",f"https://{host}".encode())])
        async def local_send(message):
            if message["type"]=="http.response.start":
                message.setdefault("headers",[]).extend([
                    (b"content-security-policy", f"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' data: blob:; connect-src 'self' ws://{host}; object-src 'none'; frame-ancestors 'none'".encode()),
                    (b"x-chakra-mode", b"isolated-synthetic"),
                ])
            await send(message)
        return await main.app({**scope,"headers":parts},receive,local_send)

app=IsolatedLoopback()
