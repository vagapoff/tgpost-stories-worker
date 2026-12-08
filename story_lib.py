"""Общие функции воркера: Telegram Bot API, перекодирование под истории, postStory.

Используется worker.py (рилс/файл от человека) и ig_sync.py (автодубль сторис Instagram).
"""
import json, os, subprocess
import requests

API = "https://api.telegram.org"
MAX_VIDEO_BYTES = 30 * 1024 * 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_SEC = 59.5


class Fail(Exception):
    pass


def ok_file(path, min_bytes=50_000):
    return os.path.exists(path) and os.path.getsize(path) > min_bytes


class TG:
    def __init__(self, token):
        self.token = token

    def call(self, method, data=None, files=None, timeout=60):
        r = requests.post(f"{API}/bot{self.token}/{method}", data=data, files=files, timeout=timeout)
        try:
            return r.json()
        except Exception:
            return {"ok": False, "description": f"HTTP {r.status_code}"}

    def download_file(self, file_id, dst):
        """Файл, присланный боту. Bot API отдаёт файлы только до 20 МБ."""
        j = self.call("getFile", {"file_id": file_id})
        if not j.get("ok"):
            d = str(j.get("description", ""))
            if "too big" in d.lower():
                raise Fail("файл больше 20 МБ")
            raise Fail("getFile: " + d[:120])
        fp = j["result"]["file_path"]
        r = requests.get(f"{API}/file/bot{self.token}/{fp}", timeout=120)
        with open(dst, "wb") as f:
            f.write(r.content)
        return fp


def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,codec_tag_string,width,height:format=duration,size,format_name",
                        "-of", "json", path], capture_output=True, text=True)
    return json.loads(r.stdout or "{}")


def kind_of(path):
    """'video' или 'photo' по содержимому файла."""
    info = probe(path)
    fmt = (info.get("format") or {}).get("format_name", "")
    streams = info.get("streams") or []
    v = [s for s in streams if s.get("codec_type") == "video"]
    if not v:
        raise Fail("в файле нет ни видео, ни картинки")
    image_fmts = ("image2", "png_pipe", "jpeg_pipe", "webp_pipe", "heif", "gif")
    if any(f in fmt for f in image_fmts) and v[0].get("codec_name") not in ("h264", "hevc", "vp8", "vp9", "av1", "mpeg4"):
        return "photo"
    dur = (info.get("format") or {}).get("duration")
    if "gif" in fmt and (dur is None or float(dur) < 0.2):
        return "photo"
    return "video"


def encode_video(src, dst, maxrate_k):
    vf = ("scale=720:1280:force_original_aspect_ratio=decrease,"
          "pad=720:1280:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps=30,format=yuv420p")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src, "-t", str(MAX_SEC),
           "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf,
           "-c:v", "libx265", "-preset", "fast", "-crf", "26",
           "-maxrate", f"{maxrate_k}k", "-bufsize", f"{maxrate_k * 2}k",
           "-x265-params", "keyint=30:min-keyint=30:scenecut=0:open-gop=0:log-level=error",
           "-force_key_frames", "expr:gte(t,n_forced*1)",
           "-tag:v", "hvc1", "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "44100",
           "-movflags", "+faststart", dst]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=480)
    if r.returncode != 0 or not ok_file(dst):
        raise Fail("ffmpeg: " + (r.stderr or "")[-200:])


def prepare_video(src, dst):
    for rate in (3500, 2200, 1400):
        encode_video(src, dst, rate)
        if os.path.getsize(dst) <= MAX_VIDEO_BYTES:
            break
    else:
        raise Fail("не удалось ужать до 30 МБ")
    info = probe(dst)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    dur = float(info["format"]["duration"])
    n, gap = keyframes_ok(dst)
    size = os.path.getsize(dst)
    if v["codec_name"] != "hevc" or (v["width"], v["height"]) != (720, 1280) or gap > 1.05:
        raise Fail("перекодирование не прошло проверку")
    has_audio = any(s["codec_type"] == "audio" for s in info["streams"])
    return {"kind": "video", "size": size, "duration": dur, "keyframes": n, "gap": gap,
            "codec": f"{v['codec_name']}/{v.get('codec_tag_string')}", "has_audio": has_audio}


def prepare_photo(src, dst):
    """Фото для истории: JPEG 1080x1920, до 10 МБ."""
    vf = ("scale=1080:1920:force_original_aspect_ratio=decrease,"
          "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1")
    for q in (2, 4, 7, 12):
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-frames:v", "1", "-vf", vf,
                            "-q:v", str(q), dst], capture_output=True, text=True, timeout=120)
        if r.returncode != 0 or not ok_file(dst, 1000):
            raise Fail("ffmpeg (фото): " + (r.stderr or "")[-200:])
        if os.path.getsize(dst) <= MAX_PHOTO_BYTES:
            break
    info = probe(dst)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    if (v["width"], v["height"]) != (1080, 1920):
        raise Fail("фото не 1080x1920")
    return {"kind": "photo", "size": os.path.getsize(dst)}


def keyframes_ok(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-skip_frame", "nokey",
                        "-show_entries", "frame=pts_time", "-of", "csv=p=0", path],
                       capture_output=True, text=True)
    ts = [float(x) for x in r.stdout.replace(",", " ").split() if x.strip()]  # ffprobe 6.x пишет «0.000000,»
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    return len(ts), (max(gaps) if gaps else 0)


def post_story(tg, bc, period, path, meta, areas=None):
    if meta["kind"] == "photo":
        content = {"type": "photo", "photo": "attach://story"}
        mime, name = "image/jpeg", "story.jpg"
    else:
        content = {"type": "video", "video": "attach://story", "duration": round(min(meta["duration"], 60), 2)}
        if not meta.get("has_audio"):
            content["is_animation"] = True
        mime, name = "video/mp4", "story.mp4"
    data = {"business_connection_id": bc, "active_period": period, "content": json.dumps(content)}
    if areas:  # кликабельные зоны (StoryArea): ссылка поверх картинки
        data["areas"] = json.dumps(areas)
    with open(path, "rb") as f:
        return tg.call("postStory", data, files={"story": (name, f, mime)}, timeout=180)
