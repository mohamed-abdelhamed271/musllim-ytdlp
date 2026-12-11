import json
import os
import subprocess

from flask import Flask, jsonify, request

app = Flask(__name__)

VIDEO_EXTS = ("mp4", "webm", "mov", "m4v", "mkv")
AUDIO_EXTS = ("m4a", "mp3", "opus", "ogg", "wav", "flac", "aac")
AUDIO_CODECS = {
    "m4a": "mp4a", "aac": "aac", "mp3": "mp3", "opus": "opus",
    "ogg": "vorbis", "flac": "flac", "wav": "pcm",
}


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
    try:
        proc = subprocess.run(
            ["yt-dlp", "--dump-json", "--no-playlist", "--no-warnings",
             "--user-agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
             "--extractor-args", "youtube:player_client=ios,android",
             url],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "yt-dlp timed out"}), 504
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "yt-dlp failed").strip()
        return jsonify({"error": err[-500:]}), 502
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return jsonify({"error": "could not parse yt-dlp output"}), 502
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
        "formats": formats,
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000))
        )
