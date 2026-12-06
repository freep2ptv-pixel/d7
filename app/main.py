import os, uuid, asyncio, signal, shutil
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

DATA = Path(os.getenv("DATA_DIR", "/data"))
LOGOS = DATA / "logos"
OUTPUT = DATA / "output"
LOGS = DATA / "logs"
for p in (LOGOS, OUTPUT, LOGS):
    p.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="7SEEN Restreamer", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.mount("/hls", StaticFiles(directory=str(OUTPUT)), name="hls")

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
processes = {}
state = {"running": False, "pid": None, "message": "جاهز", "log": ""}

def authorize(x_admin_token: Optional[str]):
    if ADMIN_TOKEN and x_admin_token != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="رمز الإدارة غير صحيح")

def safe_url(value: str, label: str):
    value = (value or "").strip()
    allowed = ("http://", "https://", "rtmp://", "rtmps://",
               "rtsp://", "rtsps://", "srt://", "udp://",
               "tcp://", "rtp://")
    if not value.lower().startswith(allowed):
        raise HTTPException(400, f"بروتوكول {label} غير مدعوم")
    if any(c in value for c in ("\n", "\r", "\x00", " ")):
        raise HTTPException(400, f"رابط {label} غير صالح")
    return value

def clean_header(name: str, value: str):
    name, value = name.strip(), value.strip()
    if not name or any(c in name for c in ("\r", "\n", ":")):
        raise HTTPException(400, "اسم HTTP Header غير صالح")
    if any(c in value for c in ("\r", "\n", "\x00")):
        raise HTTPException(400, "قيمة HTTP Header غير صالحة")
    return name, value

def build_headers(user_agent: str, referer: str, origin: str, custom_headers: str):
    pairs = []
    for name, value in (("User-Agent", user_agent), ("Referer", referer), ("Origin", origin)):
        if value.strip():
            pairs.append(clean_header(name, value))
    for line in custom_headers.splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            raise HTTPException(400, "صيغة الهيدر الإضافي يجب أن تكون Name: Value")
        name, value = line.split(":", 1)
        pairs.append(clean_header(name, value))
    if len(pairs) > 40 or sum(len(k) + len(v) for k, v in pairs) > 8192:
        raise HTTPException(400, "عدد أو حجم HTTP Headers أكبر من المسموح")
    return "".join(f"{k}: {v}\r\n" for k, v in pairs)

@app.get("/", response_class=HTMLResponse)
def home():
    return Path("app/static/index.html").read_text(encoding="utf-8")

@app.get("/health")
def health():
    return {"status": "ok", "ffmpeg": shutil.which("ffmpeg") is not None}

@app.get("/api/status")
def status(x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    p = processes.get("main")
    alive = p is not None and p.returncode is None
    state["running"] = alive
    state["pid"] = p.pid if alive else None
    return state

@app.post("/api/logo")
async def upload_logo(file: UploadFile = File(...), x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".webp", ".jpg", ".jpeg"):
        raise HTTPException(400, "ارفع شعار PNG أو WEBP أو JPG")
    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(413, "حجم الشعار يجب ألا يتجاوز 5MB")
    name = f"watermark{ext}"
    dest = LOGOS / name
    dest.write_bytes(content)
    return {"ok": True, "logo": str(dest)}

@app.post("/api/start")
async def start(
    source: str = Form(...),
    destination: str = Form(...),
    position: str = Form("br"),
    width: int = Form(160),
    opacity: float = Form(0.85),
    margin: int = Form(24),
    logo_name: str = Form(""),
    user_agent: str = Form(""),
    referer: str = Form(""),
    origin: str = Form(""),
    custom_headers: str = Form(""),
    x_admin_token: Optional[str] = Header(default=None)
):
    authorize(x_admin_token)
    source = safe_url(source, "المصدر")
    destination = (destination or "").strip()
    if not destination.lower().startswith(("rtmp://", "rtmps://", "http://", "https://", "srt://", "udp://", "tcp://")):
        raise HTTPException(400, "بروتوكول وجهة البث غير مدعوم")
    if any(c in destination for c in ("\n", "\r", "\x00")):
        raise HTTPException(400, "رابط الوجهة غير صالح")
    if position not in {"tl", "tr", "bl", "br", "center"}:
        raise HTTPException(400, "الموقع غير صالح")
    width = max(32, min(int(width), 1000))
    margin = max(0, min(int(margin), 500))
    opacity = max(0.05, min(float(opacity), 1.0))

    existing = processes.get("main")
    if existing and existing.returncode is None:
        raise HTTPException(409, "يوجد بث يعمل حالياً. أوقفه أولاً.")

    logos = list(LOGOS.glob("watermark.*"))
    if not logos:
        raise HTTPException(400, "ارفع الشعار أولاً")
    logo = logos[0]
    log_path = LOGS / "ffmpeg.log"

    if position == "tl":
        x, y = str(margin), str(margin)
    elif position == "tr":
        x, y = f"W-w-{margin}", str(margin)
    elif position == "bl":
        x, y = str(margin), f"H-h-{margin}"
    elif position == "center":
        x, y = "(W-w)/2", "(H-h)/2"
    else:
        x, y = f"W-w-{margin}", f"H-h-{margin}"

    headers_blob = build_headers(user_agent, referer, origin, custom_headers)
    is_http_source = source.lower().startswith(("http://", "https://"))
    if headers_blob and not is_http_source:
        raise HTTPException(400, "حقول User-Agent / Referer / Origin / Headers مخصصة لمصادر HTTP(S)، مثل HLS وDASH")
    filt = (
        f"[1:v]scale={width}:-1,format=rgba,"
        f"colorchannelmixer=aa={opacity}[wm];"
        f"[0:v][wm]overlay={x}:{y}:format=auto[v]"
    )
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-nostdin",
    ]
    # FFmpeg applies these HTTP options to the following input. They support
    # HLS, DASH/MPD and ordinary HTTP(S) media sources.
    if headers_blob:
        cmd += ["-headers", headers_blob]
    if user_agent.strip():
        cmd += ["-user_agent", user_agent.strip()]
    if referer.strip():
        cmd += ["-referer", referer.strip()]
    cmd += [
        "-i", source, "-loop", "1", "-i", str(logo),
        "-filter_complex", filt,
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-tune", "zerolatency", "-pix_fmt", "yuv420p",
        "-g", "50", "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-f", "flv" if destination.startswith(("rtmp://", "rtmps://")) else
             "mpegts" if destination.startswith(("srt://", "udp://", "tcp://")) else "flv",
        destination
    ]
    log_file = open(log_path, "ab", buffering=0)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL,
            stderr=log_file, start_new_session=True
        )
    except Exception as e:
        log_file.close()
        raise HTTPException(500, f"تعذر تشغيل FFmpeg: {e}")
    processes["main"] = proc
    state.update({"running": True, "pid": proc.pid, "message": "بدأ البث", "log": str(log_path)})
    return {"ok": True, "pid": proc.pid, "message": "بدأ البث مع العلامة المائية"}

@app.post("/api/stop")
async def stop(x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    proc = processes.get("main")
    if proc and proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            await asyncio.wait_for(proc.wait(), timeout=8)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    state.update({"running": False, "pid": None, "message": "تم إيقاف البث"})
    return {"ok": True}

@app.get("/api/logs")
def logs(x_admin_token: Optional[str] = Header(default=None)):
    authorize(x_admin_token)
    path = LOGS / "ffmpeg.log"
    if not path.exists():
        return {"log": ""}
    return {"log": path.read_text(errors="replace")[-12000:]}
