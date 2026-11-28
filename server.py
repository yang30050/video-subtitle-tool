"""免費影片字幕識別工具 - 本機伺服器（只用 Python 內建模組）

負責：
  1. 提供網頁介面 (index.html / worker.js)
  2. 接收影片與時間軸，呼叫 FFmpeg 剪接片段、燒上字幕，輸出到「輸出」資料夾
"""
import json
import math
import os
import re
import subprocess
import sys
import threading
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

PORT = 8765
ROOT = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(ROOT, "暫存")
OUT = os.path.join(ROOT, "輸出")
FONTS = os.path.join(ROOT, "fonts")
os.makedirs(WORK, exist_ok=True)
os.makedirs(OUT, exist_ok=True)

# 安全性：只接受來自本機網址的請求，防止其他網站透過瀏覽器操作這個伺服器（含 DNS rebinding）
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}


def clean_work_dir():
    """啟動時清掉上次留下的暫存影片，避免佔空間或留下私人影片"""
    for name in os.listdir(WORK):
        try:
            os.remove(os.path.join(WORK, name))
        except OSError:
            pass


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        pass

    def _allowed(self, write):
        """Host 一定要是本機；會改變東西的請求（POST、開資料夾）還要確認來源網頁也是本機"""
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            return False
        if write:
            origin = self.headers.get("Origin")
            if origin is not None and origin not in ALLOWED_ORIGINS:
                return False
            if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                return False
        return True

    def _forbidden(self):
        self._json(403, {"error": "不允許的請求來源"})

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if not self._allowed(write=url.path == "/open-output"):
            return self._forbidden()
        if url.path == "/download":
            name = os.path.basename(unquote(parse_qs(url.query).get("f", [""])[0]))
            path = os.path.join(OUT, name)
            if not name or not os.path.isfile(path):
                return self._json(404, {"error": "找不到檔案"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
            self.send_header("Content-Length", str(os.path.getsize(path)))
            self.end_headers()
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    self.wfile.write(chunk)
            return
        if url.path == "/job":
            job = JOBS.get(parse_qs(url.query).get("id", [""])[0])
            if not job:
                return self._json(404, {"error": "找不到匯出工作"})
            return self._json(200, {k: job[k] for k in ("progress", "done", "file", "error")})
        if url.path == "/open-output":
            os.startfile(OUT)
            return self._json(200, {"ok": True})
        if url.path.startswith("/fonts/"):
            name = os.path.basename(unquote(url.path))
            path = os.path.join(FONTS, name)
            if not name.lower().endswith((".ttf", ".otf")) or not os.path.isfile(path):
                return self._json(404, {"error": "not found"})
            self.send_response(200)
            self.send_header("Content-Type", "font/ttf")
            self.send_header("Content-Length", str(os.path.getsize(path)))
            self.send_header("Cache-Control", "max-age=86400")
            super(SimpleHTTPRequestHandler, self).end_headers()
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    self.wfile.write(chunk)
            return
        if url.path not in ("/", "/index.html", "/worker.js"):
            return self._json(404, {"error": "not found"})
        return super().do_GET()

    def do_POST(self):
        url = urlparse(self.path)
        if not self._allowed(write=True):
            return self._forbidden()
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return self._json(400, {"error": "錯誤的請求"})

        if url.path == "/upload":
            # 影片以原始位元組上傳，回傳一個 id；副檔名只允許英數字，檔名由程式產生
            ext = os.path.splitext(unquote(parse_qs(url.query).get("name", ["v.mp4"])[0]))[1].lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
                ext = ".mp4"
            vid = uuid.uuid4().hex + ext
            with open(os.path.join(WORK, vid), "wb") as f:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            return self._json(200, {"id": vid})

        if url.path == "/export":
            if length > 50 * 1024 * 1024:
                return self._json(413, {"error": "資料太大"})
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                job = start_export(data)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except (KeyError, IndexError, TypeError, AttributeError):
                return self._json(400, {"error": "匯出資料格式錯誤"})
            return self._json(200, {"job": job})

        return self._json(404, {"error": "not found"})


# ---------- 匯出：把時間軸上的片段接起來、燒上字幕 ----------
JOBS = {}


def start_export(data):
    """data = {sources:[{id, hasAudio}], clips:[{s, in, out}], ass, width, height, crf, name}"""
    sources = data["sources"]
    clips = data["clips"]
    if not clips or not sources or len(clips) > 2000:
        raise ValueError("時間軸上沒有影片")
    for s in sources:  # 只能用剛剛上傳、由程式命名的檔案
        if not re.fullmatch(r"[0-9a-f]{32}\.[a-z0-9]{1,5}", str(s["id"])) or not os.path.isfile(os.path.join(WORK, s["id"])):
            raise ValueError("影片不存在，請重新匯出")
    W, H = int(data["width"]) // 2 * 2, int(data["height"]) // 2 * 2
    if not (16 <= W <= 7680 and 16 <= H <= 7680):
        raise ValueError("解析度不正確")
    crf = min(51, max(0, int(data.get("crf", 20))))
    for c in clips:
        a, b, si = float(c["in"]), float(c["out"]), int(c["s"])
        if not (math.isfinite(a) and math.isfinite(b) and 0 <= a < b and 0 <= si < len(sources)):
            raise ValueError("片段時間不正確")
    tag = uuid.uuid4().hex[:8]

    inputs, filters, pads = [], [], []
    for s in sources:
        inputs += ["-i", s["id"]]
    n_in = len(sources)
    total = 0.0
    for k, c in enumerate(clips):
        si, a, b = int(c["s"]), float(c["in"]), float(c["out"])
        dur = b - a
        total += dur
        filters.append(
            f"[{si}:v]trim=start={a:.4f}:end={b:.4f},setpts=PTS-STARTPTS,"
            f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black,"
            f"setsar=1,fps=30,format=yuv420p[v{k}]")
        if sources[si].get("hasAudio"):
            filters.append(f"[{si}:a]atrim=start={a:.4f}:end={b:.4f},asetpts=PTS-STARTPTS,"
                           f"aformat=sample_rates=48000:channel_layouts=stereo[a{k}]")
        else:  # 沒有聲音的影片補上靜音
            inputs += ["-f", "lavfi", "-t", f"{dur:.4f}", "-i", "anullsrc=r=48000:cl=stereo"]
            filters.append(f"[{n_in}:a]asetpts=PTS-STARTPTS,aformat=sample_rates=48000:channel_layouts=stereo[a{k}]")
            n_in += 1
        pads.append(f"[v{k}][a{k}]")
    filters.append("".join(pads) + f"concat=n={len(clips)}:v=1:a=1[vc][ac]")
    if data.get("ass"):
        ass_name = f"export_{tag}.ass"
        with open(os.path.join(WORK, ass_name), "w", encoding="utf-8") as f:
            f.write(data["ass"])
        filters.append(f"[vc]subtitles=filename={ass_name}:fontsdir=../fonts[vo]")
    else:
        filters.append("[vc]null[vo]")
    script = f"export_{tag}.txt"
    with open(os.path.join(WORK, script), "w", encoding="utf-8") as f:
        f.write(";\n".join(filters))

    # 輸出檔名：去掉 Windows 不允許的字元，限制長度
    base = os.path.splitext(os.path.basename(str(data.get("name") or "影片")))[0]
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", base).strip(" .")[:80] or "影片"
    out_name = f"{base}_剪輯.mp4"
    n = 1
    while os.path.exists(os.path.join(OUT, out_name)):
        n += 1
        out_name = f"{base}_剪輯({n}).mp4"
    cmd = ["ffmpeg", "-y", *inputs, "-/filter_complex", script, "-map", "[vo]", "-map", "[ac]",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", os.path.join(OUT, out_name)]

    job_id = tag
    if len(JOBS) > 50:  # 只保留最近的匯出紀錄
        for k in [k for k, j in JOBS.items() if j["done"]][:25]:
            JOBS.pop(k, None)
    job = JOBS[job_id] = {"progress": 0.0, "done": False, "file": None, "error": None}

    def run():
        p = subprocess.Popen(cmd, cwd=WORK, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace")
        err_tail = []
        t = threading.Thread(target=lambda: err_tail.extend(p.stderr.readlines()[-30:]), daemon=True)
        t.start()
        for line in p.stdout:
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    job["progress"] = min(0.99, int(line.split("=")[1]) / 1e6 / max(total, 0.01))
                except ValueError:
                    pass
        p.wait()
        t.join(timeout=5)
        if p.returncode == 0:
            job.update(progress=1.0, file=out_name)
        else:
            job["error"] = "".join(err_tail)[-1500:] or "FFmpeg 發生錯誤"
        job["done"] = True

    threading.Thread(target=run, daemon=True).start()
    return job_id


def main():
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True)
    except Exception:
        print("找不到 FFmpeg：產生字幕仍可使用，但無法把字幕燒進影片。")
    url = f"http://127.0.0.1:{PORT}/"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        # 程式已經在執行（例如上次的視窗還沒關），直接打開網頁
        print("程式已經在執行中，直接開啟網頁。")
        webbrowser.open(url)
        return
    clean_work_dir()
    print(f"免費影片字幕識別工具已啟動：{url}")
    print("關閉這個視窗即可結束程式。")
    if "--no-browser" not in sys.argv and not os.environ.get("SUBTITLE_NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
