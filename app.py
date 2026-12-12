import json
import os
import subprocess
import threading
import time
import uuid

from flask import Flask, jsonify, request, send_file

app = Flask(__name__)

VIDEO_EXTS = ("mp4", "webm", "mov", "m4v", "mkv")
AUDIO_EXTS = ("m4a", "mp3", "opus", "ogg", "wav", "flac", "aac")
AUDIO_CODECS = {
    "m4a": "mp4a", "aac": "aac", "mp3": "mp3", "opus": "opus",
    "ogg": "vorbis", "flac": "flac", "wav": "pcm",
}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

# YouTube cookies (signed-in session) come from the YTDLP_COOKIES env var
# as raw cookies.txt content, set in the Render/Railway dashboards only —
# NEVER in the repo. Written to /tmp/cookies.txt before each yt-dlp call.
COOKIES_ENV = "YTDLP_COOKIES"
COOKIES_FILE = "/tmp/cookies.txt"


def ensure_cookies():
    content = os.environ.get(COOKIES_ENV)
    if not content:
        return None
    try:
        with open(COOKIES_FILE, "w") as f:
            f.write(content if content.endswith("\n") else content + "\n")
        return COOKIES_FILE
    except OSError:
        return None


def ytdlp_cmd():
    c = ensure_cookies()
    return ["yt-dlp", "--cookies", c] if c else ["yt-dlp"]

# Player-client retry chain: yt-dlp defaults first (tv_samsung/visionos/web
# in current yt-dlp), then the other clients in order. None = defaults.
PLAYER_CLIENTS = [None, "tv_samsung", "visionos", "mweb", "web_safari",
                  "tv", "ios,android", "android_vr", "web"]

# bgutil PO-token provider (HTTP sidecar on 127.0.0.1:4416, started by the
# Docker CMD): generates proof-of-origin tokens so YouTube serves full
# formats and stops 403ing the actual download.
POT_ARGS = ["--extractor-args",
            "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"]


def dump_info(url):
    """Run yt-dlp --dump-json, trying player clients in order until one
    works. Returns (info_dict, client_used) or (None, error_string)."""
    last_err = "yt-dlp failed"
    for client in PLAYER_CLIENTS:
        args = ytdlp_cmd() + POT_ARGS + ["--dump-json", "--no-playlist",
                "--no-warnings", "--user-agent", UA]
        if client:
            args += ["--extractor-args", "youtube:player_client=" + client]
        args.append(url)
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            last_err = "yt-dlp timed out"
            continue
        except Exception as exc:
            last_err = str(exc)
            continue
        if proc.returncode != 0:
            last_err = (proc.stderr or proc.stdout or "yt-dlp failed").strip()
            continue
        try:
            info = json.loads(proc.stdout.strip().splitlines()[-1])
            return info, client or "default"
        except Exception:
            last_err = "could not parse yt-dlp output"
            continue
    return None, last_err

# Merge jobs: files live under /tmp/jobs, shared on disk so polling works
# no matter which gunicorn worker answers.
JOBS_DIR = "/tmp/jobs"
MAX_DURATION = 1200   # 20 minutes max for a merge
MAX_FILE_MB = 700      # merged file size cap
JOB_TTL = 20 * 60      # job files deleted after 20 minutes


@app.after_request
def add_cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/", methods=["GET"])
def index():
    return jsonify({"ok": True, "service": "musllim-ytdlp"})


def format_entry(f, info):
    """One format for /resolve. yt-dlp often leaves vcodec/acodec/height
    empty for sites like Xnxx, but the site's picker classifies formats
    by those fields, so fill them in from the video itself, then from
    the file extension and URL shape (direct file or HLS playlist)."""
    direct = f.get("url")
    ext = (f.get("ext") or "").lower()
    is_audio = ext in AUDIO_EXTS
    is_video = ext in VIDEO_EXTS
    looks_like_media = any(
        s in direct for s in (".mp4", ".webm", ".mov", ".m4v", ".m3u8")
    )

    vcodec = f.get("vcodec") or info.get("vcodec")
    if vcodec in (None, "none"):
        if is_audio:
            vcodec = "none"
        elif is_video and looks_like_media:
            vcodec = "h264"
    acodec = f.get("acodec") or info.get("acodec")
    if acodec in (None, "none"):
        if is_audio:
            acodec = AUDIO_CODECS.get(ext)
        elif is_video and looks_like_media:
            acodec = "aac"

    height = f.get("height")
    if height is None and is_video and looks_like_media:
        height = info.get("height")

    return {
        "url": direct,
        "ext": f.get("ext"),
        "height": height,
        "filesize": f.get("filesize") or f.get("filesize_approx"),
        "vcodec": vcodec,
        "acodec": acodec,
    }


@app.route("/resolve", methods=["POST", "OPTIONS"])
def resolve():
    if request.method == "OPTIONS":
        return ("", 204)

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "missing url"}), 400
    if not (url.startswith("http://") or url.startswith("https://")):
        return jsonify({"error": "invalid url"}), 400

    info, client_or_err = dump_info(url)
    if info is None:
        return jsonify({"error": client_or_err[-500:]}), 502

    formats = []
    for f in info.get("formats") or []:
        if not f.get("url"):
            continue
        formats.append(format_entry(f, info))

    if not formats and info.get("url"):
        formats.append(format_entry(info, info))

    if not formats:
        return jsonify({"error": "no direct formats found"}), 502

    return jsonify({
        "title": info.get("title"),
        "thumbnail": info.get("thumbnail"),
        "player_client": client_or_err,
        "formats": formats,
    })


# ---------------- merge jobs (1080p with audio) ----------------

def jobs_dir():
    os.makedirs(JOBS_DIR, exist_ok=True)
    return JOBS_DIR


def job_path(job_id):
    return os.path.join(JOBS_DIR, job_id + ".json")


def write_job(job_id, data):
    try:
        with open(job_path(job_id), "w") as f:
            json.dump(data, f)
    except OSError:
        pass


def sweep_jobs():
    try:
        now = time.time()
        for name in os.listdir(JOBS_DIR):
            p = os.path.join(JOBS_DIR, name)
            try:
                if now - os.path.getmtime(p) > JOB_TTL:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


def probe_height(path):
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=height",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return int((proc.stdout or "").strip())
    except Exception:
        return None


def run_merge(job_id, url, height, base_url):
    out_tmpl = os.path.join(JOBS_DIR, job_id + ".%(ext)s")
    try:
        # 1) info first: duration guard + title (tries player clients in order)
        info, client_or_err = dump_info(url)
        if info is None:
            write_job(job_id, {"status": "error", "error": client_or_err[-300:]})
            return
        duration = info.get("duration") or 0
        if duration and duration > MAX_DURATION:
            write_job(job_id, {"status": "error", "error": "video too long (max 20 minutes)"})
            return
        title = info.get("title") or "musllim-video"

        # 2) download best video (<= height) + best audio, merge to mp4,
        #    using the player client that worked for the info step
        fmt = "bv*[height<=%d]+ba/b[height<=%d]" % (height, height)
        dl_args = ytdlp_cmd() + POT_ARGS + ["-f", fmt,
                   "--merge-output-format", "mp4", "-o", out_tmpl,
                   "--no-playlist", "--no-warnings", "--user-agent", UA]
        if client_or_err != "default":
            dl_args += ["--extractor-args",
                        "youtube:player_client=" + client_or_err]
        dl_args.append(url)
        proc2 = subprocess.run(dl_args, capture_output=True, text=True,
                               timeout=600)
        if proc2.returncode != 0:
            err = (proc2.stderr or proc2.stdout or "merge failed").strip()
            write_job(job_id, {"status": "error", "error": err[-300:]})
            return

        out_file = os.path.join(JOBS_DIR, job_id + ".mp4")
        if not os.path.exists(out_file):
            write_job(job_id, {"status": "error", "error": "merged file not found"})
            return
        size = os.path.getsize(out_file)
        if size > MAX_FILE_MB * 1024 * 1024:
            try:
                os.remove(out_file)
            except OSError:
                pass
            write_job(job_id, {"status": "error", "error": "merged file too big"})
            return
        actual = probe_height(out_file) or height
        write_job(job_id, {
            "status": "done",
            "url": base_url + "/file/" + job_id + ".mp4",
            "title": title,
            "height": actual,
            "filesize": size,
            "player_client": client_or_err,
        })
    except subprocess.TimeoutExpired:
        write_job(job_id, {"status": "error", "error": "merge timed out"})
    except Exception as exc:
        write_job(job_id, {"status": "error", "error": str(exc)[:300]})


@app.route("/merge", methods=["POST", "OPTIONS"])
def merge():
    if request.method == "OPTIONS":
        return ("", 204)

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "missing url"}), 400
    if not (url.startswith("http://") or url.startswith("https://")):
        return jsonify({"error": "invalid url"}), 400
    try:
        height = int(data.get("height") or 1080)
    except (TypeError, ValueError):
        height = 1080
    height = max(240, min(height, 2160))

    jobs_dir()
    sweep_jobs()
    job_id = uuid.uuid4().hex[:16]
    write_job(job_id, {"status": "working"})
    base_url = request.host_url.rstrip("/")
    t = threading.Thread(target=run_merge, args=(job_id, url, height, base_url), daemon=True)
    t.start()
    return jsonify({"job": job_id, "status": "working"})


@app.route("/job/<job_id>", methods=["GET"])
def job_status(job_id):
    if not job_id.isalnum():
        return jsonify({"error": "bad job id"}), 400
    p = job_path(job_id)
    if not os.path.exists(p):
        return jsonify({"error": "job not found"}), 404
    return send_file(p, mimetype="application/json")


@app.route("/file/<job_id>.mp4", methods=["GET"])
def job_file(job_id):
    if not job_id.isalnum():
        return jsonify({"error": "bad job id"}), 400
    p = os.path.join(JOBS_DIR, job_id + ".mp4")
    if not os.path.exists(p):
        return jsonify({"error": "file not found"}), 404
    return send_file(p, mimetype="video/mp4", as_attachment=True,
                     download_name="musllim-video.mp4")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
