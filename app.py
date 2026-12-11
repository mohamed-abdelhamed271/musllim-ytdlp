import json
import subprocess

from flask import Flask, jsonify, request

app = Flask(__name__)


@app.after_request
def add_cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/", methods=["GET"])
def index():
    return jsonify({"ok": True, "service": "musllim-ytdlp"})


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
        direct = f.get("url")
        if not direct:
            continue
        formats.append({
            "url": direct,
            "ext": f.get("ext"),
            "height": f.get("height"),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
            "vcodec": f.get("vcodec"),
            "acodec": f.get("acodec"),
        })
    if not formats and info.get("url"):
        formats.append({
            "url": info.get("url"),
            "ext": info.get("ext"),
            "height": info.get("height"),
            "filesize": info.get("filesize") or info.get("filesize_approx"),
            "vcodec": info.get("vcodec"),
            "acodec": info.get("acodec"),
        })
    if not formats:
        return jsonify({"error": "no direct formats found"}), 502
    return jsonify({
        "title": info.get("title"),
        "thumbnail": info.get("thumbnail"),
        "formats": formats,
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=10000)
