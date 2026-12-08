#!/usr/bin/env python3
"""Воркер tgpost: рилс / видеофайл / фото -> история Telegram.

Вход: событие repository_dispatch (type=story) с client_payload
  {chat_id, bc, url | file_id, period, dry}
или workflow_dispatch (url) — тест, всегда без публикации.
Значения из payload маскируются в логах: репозиторий публичный.
"""
import json, os, re, subprocess, sys, time, http.cookiejar, urllib.parse, urllib.request

from story_lib import TG, Fail, ok_file, probe, kind_of, prepare_video, prepare_photo, post_story

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
PERIODS = {21600, 43200, 86400, 172800}
os.makedirs("out", exist_ok=True)
SRC = "out/src.bin"
DST_VIDEO = "out/story.mp4"
DST_PHOTO = "out/story.jpg"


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
_m = re.search(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
if _m:
    mask(_m.group(1))
file_id = p.get("file_id")
period = int(p.get("period") or 172800)
if period not in PERIODS:
    period = 172800
tg = TG(os.environ.get("TG_BOT_TOKEN", ""))
dry = bool(p.get("dry")) or not bc or not tg.token


def notify(text):
    if not chat_id or not tg.token:
        log("notify skipped")
        return
    j = tg.call("sendMessage", {"chat_id": chat_id, "text": text})
    log(f"notify ok={j.get('ok')}")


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
        if not tg.token:
            raise Fail("нет токена для файла")
        tg.download_file(file_id, SRC)
        if not ok_file(SRC, 1000):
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


def main():
    t0 = time.time()
    try:
        method = download()
        kind = kind_of(SRC)
        log(f"downloaded via {method}: {os.path.getsize(SRC)} bytes, kind {kind}")
        if kind == "photo":
            dst = DST_PHOTO
            meta = prepare_photo(SRC, dst)
            desc = f"фото {meta['size'] / 1048576:.1f} МБ, 1080×1920"
        else:
            dst = DST_VIDEO
            meta = prepare_video(SRC, dst)
            desc = (f"видео {meta['size'] / 1048576:.1f} МБ, {meta['duration']:.0f} с, H.265 720×1280")
            log(f"encoded: {meta['codec']} keyframes {meta['keyframes']}, max gap {meta['gap']:.2f}s")
        log(f"prepared: {desc}, {time.time() - t0:.0f}s total")
        if dry:
            log("DRY-RUN: postStory пропущен")
            notify(f"Тестовый режим: {desc} готово, но в истории НЕ выложено.")
            return
        j = post_story(tg, bc, period, dst, meta)
        if not j.get("ok"):
            d = str(j.get("description"))
            log("postStory failed")
            if "BUSINESS" in d.upper() or "RIGHT" in d.upper() or "CONNECTION" in d.upper():
                notify("Не получилось: у бота нет доступа к историям. Проверь: Настройки → Telegram для бизнеса → Автоматизация чатов → @tgp0st_bot, право «Управление историями» включено.")
            else:
                notify("Telegram не принял историю: " + d[:200])
            sys.exit(0)  # пользователю уже отправлено объяснение; без письма GitHub о падении
        log("postStory ok")
        hours = period // 3600
        notify(f"Готово ✅ История вышла и будет видна {hours} ч.")
    except Fail as e:
        log("FAIL " + str(e)[:400])
        s = str(e)
        if "20 МБ" in s:
            notify("Файл больше 20 МБ — такой бот скачать не может. Пришли файл поменьше или ссылку на рилс.")
        elif "Instagram" in s:
            notify("Не получилось скачать рилс из Instagram 😕 Пришли сам видеофайл (до 20 МБ) прямо сюда — выложу его.")
        elif "не ссылка" in s:
            notify("Это не похоже на ссылку на рилс Instagram. Пришли ссылку вида instagram.com/reel/…, видео или фото.")
        else:
            notify("Не получилось подготовить файл 😕 Попробуй другой ролик или пришли файл.")
        sys.exit(0)  # пользователю уже отправлено объяснение; без письма GitHub о падении


main()
