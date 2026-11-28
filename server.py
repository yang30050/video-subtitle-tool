"""影片字幕小程式 - 本機伺服器（只用 Python 內建模組）

負責：
  1. 提供網頁介面 (index.html / worker.js)
  2. 接收影片與時間軸，呼叫 FFmpeg 剪接片段、燒上字幕，輸出到「輸出」資料夾
"""
import json
import os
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


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        pass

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
        length = int(self.headers.get("Content-Length", 0))

        if url.path == "/upload":
            # 影片以原始位元組上傳，回傳一個 id
            ext = os.path.splitext(unquote(parse_qs(url.query).get("name", ["v.mp4"])[0]))[1] or ".mp4"
            vid = uuid.uuid4().hex + ext.lower()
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
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            try:
                job = start_export(data)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"job": job})

        if url.path == "/burn":
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            vid = os.path.basename(data["id"])
            src = os.path.join(WORK, vid)
            if not os.path.isfile(src):
                return self._json(400, {"error": "影片不存在，請重新上傳"})
            # 介面送來 ASS 字幕（含字體大小與位置）；也接受舊的 SRT
            if data.get("ass"):
                sub_name, sub_text = vid + ".ass", data["ass"]
            else:
                sub_name, sub_text = vid + ".srt", data["srt"]
            with open(os.path.join(WORK, sub_name), "w", encoding="utf-8") as f:
                f.write(sub_text)
            base = os.path.splitext(os.path.basename(data.get("name", "影片")))[0]
            out_name = f"{base}_字幕.mp4"
            n = 1
            while os.path.exists(os.path.join(OUT, out_name)):
                n += 1
                out_name = f"{base}_字幕({n}).mp4"
            if sub_name.endswith(".ass"):
                # fontsdir 讓 FFmpeg 也能用 fonts 資料夾裡下載的字體
                vf = f"subtitles={sub_name}:fontsdir=../fonts"
            else:
                style = "FontName=Microsoft JhengHei,FontSize=22,Outline=2,Shadow=0,MarginV=24"
                vf = f"subtitles={sub_name}:charenc=UTF-8:force_style='{style}'"
            cmd = [
                "ffmpeg", "-y", "-i", vid,
                "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-c:a", "copy",
                os.path.join(OUT, out_name),
            ]
            # 在暫存資料夾裡執行，避免 Windows 路徑在 subtitles 濾鏡中出錯
            p = subprocess.run(cmd, cwd=WORK, capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if p.returncode != 0:
                return self._json(500, {"error": p.stderr[-1500:]})
            return self._json(200, {"file": out_name})

        return self._json(404, {"error": "not found"})


# ---------- 匯出：把時間軸上的片段接起來、燒上字幕 ----------
JOBS = {}


def start_export(data):
    """data = {sources:[{id, hasAudio}], clips:[{s, in, out}], ass, width, height, crf, name}"""
    sources = data["sources"]
    clips = data["clips"]
    if not clips:
        raise ValueError("時間軸上沒有影片")
    for s in sources:
        if not os.path.isfile(os.path.join(WORK, os.path.basename(s["id"]))):
            raise ValueError("影片不存在，請重新匯出")
    W, H = int(data["width"]) // 2 * 2, int(data["height"]) // 2 * 2
    crf = int(data.get("crf", 20))
    tag = uuid.uuid4().hex[:8]

    inputs, filters, pads = [], [], []
    for s in sources:
        inputs += ["-i", os.path.basename(s["id"])]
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

    base = os.path.splitext(os.path.basename(data.get("name") or "影片"))[0]
    out_name = f"{base}_剪輯.mp4"
    n = 1
    while os.path.exists(os.path.join(OUT, out_name)):
        n += 1
        out_name = f"{base}_剪輯({n}).mp4"
    cmd = ["ffmpeg", "-y", *inputs, "-/filter_complex", script, "-map", "[vo]", "-map", "[ac]",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", os.path.join(OUT, out_name)]

    job_id = tag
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
    print(f"影片字幕小程式已啟動：{url}")
    print("關閉這個視窗即可結束程式。")
    if "--no-browser" not in sys.argv and not os.environ.get("SUBTITLE_NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
