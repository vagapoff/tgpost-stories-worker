#!/usr/bin/env python3
"""Воркер tgpost: рилс -> история Telegram.

Вход: событие repository_dispatch (type=story) с client_payload
  {chat_id, bc, url | file_id, period, dry}
или workflow_dispatch (url) — тест, всегда без публикации.
Значения из payload маскируются в логах: репозиторий публичный.
"""
import json, os, re, subprocess, sys, time, http.cookiejar, urllib.parse, urllib.request

import requests

API = "https://api.telegram.org"
TOKEN = os.environ.get("TG_BOT_TOKEN", "")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
MAX_BYTES = 30 * 1024 * 1024
MAX_SEC = 59.5
PERIODS = {21600, 43200, 86400, 172800}
os.makedirs("out", exist_ok=True)
SRC = "out/src.mp4"
DST = "out/story.mp4"


def mask(v):
    if v not in (None, ""):
        print(f"::add-mask::{v}", flush=True)


def log(msg):
    print(msg, flush=True)


ev = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
if os.environ.get("GITHUB_EVENT_NAME") == "repository_dispatch":
    p = ev.get("client_payload") or {}
else:
    p = {"url": (ev.get("inputs") or {}).get("url"), "dry": True}
for k in ("chat_id", "bc", "file_id", "url"):
    mask(p.get(k))
chat_id = p.get("chat_id")
bc = p.get("bc")
url = (p.get("url") or "").strip()
file_id = p.get("file_id")
period = int(p.get("period") or 172800)
if period not in PERIODS:
    period = 172800
dry = bool(p.get("dry")) or not bc or not TOKEN


def tg(method, data=None, files=None, timeout=60):
    r = requests.post(f"{API}/bot{TOKEN}/{method}", data=data, files=files, timeout=timeout)
    try:
        j = r.json()
    except Exception:
        j = {"ok": False, "description": f"HTTP {r.status_code}"}
    return j


def notify(text):
    if not chat_id or not TOKEN:
        log("notify skipped")
        return
    j = tg("sendMessage", {"chat_id": chat_id, "text": text})
    log(f"notify ok={j.get('ok')}")


class Fail(Exception):
    pass


def ok_file(path):
    return os.path.exists(path) and os.path.getsize(path) > 50_000


def http_get(u, data=None, headers=None, opener=None):
    req = urllib.request.Request(u, data=data, headers={"User-Agent": UA, **(headers or {})})
    with (opener or urllib.request.build_opener()).open(req, timeout=40) as r:
        return r.read()


def save(u):
    b = http_get(u)
    open(SRC, "wb").write(b)
    return ok_file(SRC)


def shortcode(u):
    m = re.search(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", u)
    return m.group(1) if m else None


def via_ytdlp(extra):
    if os.path.exists(SRC):
        os.remove(SRC)
    r = subprocess.run(["yt-dlp", "-q", "--no-warnings", "--no-playlist", *extra,
                        "-f", "b[ext=mp4]/bv*+ba/b", "--merge-output-format", "mp4",
                        "-o", SRC, url], capture_output=True, text=True, timeout=180)
    if not ok_file(SRC):
        raise Fail((r.stderr or "yt-dlp: no file").strip().splitlines()[-1][:200])


def via_graphql():
    sc = shortcode(url)
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    http_get("https://www.instagram.com/", opener=op)
    csrf = next((c.value for c in cj if c.name == "csrftoken"), "")
    body = urllib.parse.urlencode({"doc_id": "8845758582119845",
                                   "variables": json.dumps({"shortcode": sc})}).encode()
    b = http_get("https://www.instagram.com/graphql/query", data=body, opener=op,
                 headers={"X-CSRFToken": csrf, "X-IG-App-ID": "936619743392459",
                          "Content-Type": "application/x-www-form-urlencoded", "Referer": url})
    vu = ((json.loads(b).get("data") or {}).get("xdt_shortcode_media") or {}).get("video_url")
    if not vu or not save(vu):
        raise Fail("graphql: no video_url")


def via_embed():
    sc = shortcode(url)
    s = http_get(f"https://www.instagram.com/reel/{sc}/embed/captioned/").decode("utf-8", "ignore")
    m = re.search(r'video_url\\?"\s*:\s*\\?"(.+?)\\?"', s)
    if not m:
        raise Fail("embed: no video_url")
    vu = m.group(1).replace("\\\\/", "/").replace("\\/", "/").replace("\\u0026", "&")
    if not save(vu):
        raise Fail("embed: download failed")


def download():
    if file_id:
        if not TOKEN:
            raise Fail("нет токена для файла")
        j = tg("getFile", {"file_id": file_id})
        if not j.get("ok"):
            raise Fail("getFile: " + str(j.get("description"))[:120])
        fp = j["result"]["file_path"]
        r = requests.get(f"{API}/file/bot{TOKEN}/{fp}", timeout=120)
        open(SRC, "wb").write(r.content)
        if not ok_file(SRC):
            raise Fail("файл не скачался")
        return "telegram"
    if not shortcode(url):
        raise Fail("это не ссылка на рилс Instagram")
    errors = []
    for name, fn in (("yt-dlp", lambda: via_ytdlp([])),
                     ("yt-dlp-chrome", lambda: via_ytdlp(["--impersonate", "chrome"])),
                     ("graphql", via_graphql),
                     ("embed", via_embed)):
        try:
            fn()
            return name
        except Exception as e:
            errors.append(f"{name}: {str(e)[:160]}")
            log(f"download {name} failed")
    raise Fail("Instagram не отдал видео | " + " | ".join(errors))


def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,codec_tag_string,width,height:format=duration,size",
                        "-of", "json", path], capture_output=True, text=True)
    return json.loads(r.stdout or "{}")


def encode(maxrate_k):
    vf = ("scale=720:1280:force_original_aspect_ratio=decrease,"
          "pad=720:1280:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps=30,format=yuv420p")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", SRC, "-t", str(MAX_SEC),
           "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf,
           "-c:v", "libx265", "-preset", "fast", "-crf", "26",
           "-maxrate", f"{maxrate_k}k", "-bufsize", f"{maxrate_k * 2}k",
           "-x265-params", "keyint=30:min-keyint=30:scenecut=0:open-gop=0:log-level=error",
           "-force_key_frames", "expr:gte(t,n_forced*1)",
           "-tag:v", "hvc1", "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "44100",
           "-movflags", "+faststart", DST]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=480)
    if r.returncode != 0 or not ok_file(DST):
        raise Fail("ffmpeg: " + (r.stderr or "")[-200:])


def keyframes_ok(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-skip_frame", "nokey",
                        "-show_entries", "frame=pts_time", "-of", "csv=p=0", path],
                       capture_output=True, text=True)
    ts = [float(x) for x in r.stdout.split() if x.strip()]
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    return len(ts), (max(gaps) if gaps else 0)


def main():
    t0 = time.time()
    try:
        method = download()
        src = probe(SRC)
        log(f"downloaded via {method}: {os.path.getsize(SRC)} bytes, "
            f"duration {src.get('format', {}).get('duration')}")
        for rate in (3500, 2200, 1400):
            encode(rate)
            if os.path.getsize(DST) <= MAX_BYTES:
                break
        else:
            raise Fail("не удалось ужать до 30 МБ")
        info = probe(DST)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        dur = float(info["format"]["duration"])
        n, gap = keyframes_ok(DST)
        size = os.path.getsize(DST)
        log(f"encoded: {v['codec_name']}/{v.get('codec_tag_string')} {v['width']}x{v['height']} "
            f"{dur:.1f}s {size} bytes, keyframes {n}, max gap {gap:.2f}s, {time.time() - t0:.0f}s total")
        if v["codec_name"] != "hevc" or (v["width"], v["height"]) != (720, 1280) or gap > 1.05:
            raise Fail("перекодирование не прошло проверку")
        if dry:
            log("DRY-RUN: postStory пропущен")
            notify(f"Тестовый режим: видео готово ({size / 1048576:.1f} МБ, {dur:.0f} с, H.265 720×1280), "
                   "но в истории НЕ выложено.")
            return
        has_audio = any(s["codec_type"] == "audio" for s in info["streams"])
        content = {"type": "video", "video": "attach://story", "duration": round(min(dur, 60), 2)}
        if not has_audio:
            content["is_animation"] = True
        with open(DST, "rb") as f:
            j = tg("postStory", {"business_connection_id": bc, "active_period": period,
                                 "content": json.dumps(content)},
                   files={"story": ("story.mp4", f, "video/mp4")}, timeout=180)
        if not j.get("ok"):
            d = str(j.get("description"))
            log("postStory failed")
            if "BUSINESS" in d.upper() or "RIGHT" in d.upper() or "CONNECTION" in d.upper():
                notify("Не получилось: у бота нет доступа к историям. Проверь: Настройки → Telegram для бизнеса → Автоматизация чатов → @tgp0st_bot, право «Управление историями» включено.")
            else:
                notify("Telegram не принял историю: " + d[:200])
            sys.exit(1)
        log("postStory ok")
        hours = period // 3600
        notify(f"Готово ✅ История вышла и будет видна {hours} ч.")
    except Fail as e:
        log("FAIL " + str(e)[:400])
        if "Instagram" in str(e):
            notify("Не получилось скачать рилс из Instagram 😕 Пришли сам видеофайл (до 20 МБ) прямо сюда — выложу его.")
        elif "не ссылка" in str(e):
            notify("Это не похоже на ссылку на рилс Instagram. Пришли ссылку вида instagram.com/reel/… или видеофайл.")
        else:
            notify("Не получилось подготовить видео 😕 Попробуй другой ролик или пришли файл.")
        sys.exit(1)


main()
