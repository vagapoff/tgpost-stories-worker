"""Ссылка из сторис Instagram -> кликабельная зона в истории Telegram.

Instagram Graph API не отдаёт ссылку из стикера-ссылки: у сторис нет ни поля со ссылкой, ни списка стикеров
(проверено на реальных сторис: id, caption, media_type, media_url, permalink, shortcode, thumbnail_url, timestamp,
media_product_type, alt_text, owner, children — ссылки нет). Остаётся то, что видно на кадре: стикер «Ссылка» нарисован
в самой картинке/видео, поэтому домен читаем OCR-ом (RapidOCR, ставится лениво при первой надобности),
плюс адрес из подписи (caption), если он там есть.

Instagram на стикере показывает только домен, поэтому найденное владельцу показывается на подтверждение,
а полную ссылку он может прислать ответом.
"""
import hashlib, json, os, re, subprocess, sys

from story_lib import ok_file

# Кадры считаем в той же геометрии, что и итоговая история (9:16, чёрные поля), чтобы проценты зоны совпали.
FRAME_W, FRAME_H = 1080, 1920
FRAME_VF = (f"scale={FRAME_W}:{FRAME_H}:force_original_aspect_ratio=decrease,"
            f"pad={FRAME_W}:{FRAME_H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1")

TLDS = {"com", "ru", "net", "org", "io", "me", "ai", "app", "dev", "co", "info", "pro", "xyz", "online", "site", "shop",
        "store", "club", "school", "space", "su", "ua", "by", "kz", "uz", "bio", "link", "ly", "gl", "page", "tv", "fm",
        "cc", "to", "id", "de", "fr", "es", "it", "uk", "us", "eu", "tr", "pl", "cz", "ge", "am", "az", "kg", "md",
        "lv", "lt", "ee", "fi", "se", "no", "nl", "ch", "at", "be", "pt", "gr", "il", "in", "cn", "jp", "kr", "br",
        "mx", "ar", "cl", "ca", "au", "nz", "za", "edu", "gov", "biz", "tech", "cloud", "tools", "digital", "media",
        "live", "life", "world", "today", "news", "blog", "studio", "design", "agency", "team", "work", "fun", "top",
        "vip", "one", "run", "plus", "ink", "wiki", "tel", "gg", "sh", "so", "is", "st", "nu", "xxx", "рф"}
SKIP_DOMAINS = {"instagram.com", "www.instagram.com", "facebook.com", "fb.com", "ig.me"}

URL_RE = re.compile(r"(?i)(?<![\w@.\-/])((?:https?://)?(?:www\.)?(?:[a-z0-9\u0400-\u04ff](?:[a-z0-9\u0400-\u04ff\-]*[a-z0-9\u0400-\u04ff])?\.)+"
                    r"[a-z\u0400-\u04ff]{2,24}(?::\d{2,5})?(?:/[^\s<>\"']*)?)")


def ask_id_for(story_id, who):
    """Короткий id вопроса: идёт в callback_data кнопок бота и в ключ состояния (репозиторий публичный — только хеш)."""
    return hashlib.sha256(f"{story_id}|{who}".encode()).hexdigest()[:10]


def normalize_url(raw):
    """Строка -> https-ссылка либо None. Принимает http(s)://… и «домен/путь»."""
    t = (raw or "").strip().strip("<>()[]\"'.,;:!?»«")
    if not t or " " in t or len(t) > 300:
        return None
    full = t if re.match(r"(?i)^https?://", t) else "https://" + t
    m = re.match(r"(?i)^https?://([^/:?#]+)(:\d+)?([/?#].*)?$", full)
    if not m:
        return None
    host = m.group(1).lower()
    tld = host.rsplit(".", 1)[-1] if "." in host else ""
    if tld not in TLDS or host in SKIP_DOMAINS:
        return None
    return full


def urls_in_text(text):
    """Все ссылки из текста (подпись, результат OCR) -> список строк в нормальном виде, в порядке появления."""
    out = []
    for m in URL_RE.finditer(text or ""):
        u = normalize_url(m.group(1))
        if u and u not in out:
            out.append(u)
    return out


def _clean_ocr_line(t):
    t = (t or "").strip()
    t = re.sub(r"\s*([./:])\s*", r"\1", t)       # «vagapoff . ru» -> «vagapoff.ru»
    t = re.sub(r"[,;](?=[a-zA-Z]{2,4}\b)", ".", t)  # «site,ru» -> «site.ru»
    return t


_ocr = None


def get_ocr():
    """RapidOCR; если не установлен — ставим (pip, ~40 с, только когда в сторис вообще есть что читать)."""
    global _ocr
    if _ocr is not None:
        return _ocr
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "rapidocr-onnxruntime"], check=True, timeout=300)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "onnxruntime", "opencv-python-headless", "pyclipper",
                        "numpy", "Pillow", "PyYAML", "six", "Shapely", "tqdm"], check=True, timeout=400)
        from rapidocr_onnxruntime import RapidOCR
    _ocr = RapidOCR()
    return _ocr


def ocr_lines(image_path):
    """-> [(текст, (x0, y0, x1, y1) в пикселях)]"""
    res, _ = get_ocr()(image_path)
    out = []
    for box, text, conf in (res or []):
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        out.append((text, (min(xs), min(ys), max(xs), max(ys)), float(conf)))
    return out


def extract_frames(src, kind, dur, workdir="out"):
    """Кадры 1080x1920 из исходника: у фото один, у видео до трёх (начало, 35%, 70%). -> [(путь, секунда)]"""
    times = [0.0] if kind == "photo" else sorted({0.3, round(max(dur, 0.6) * 0.35, 2), round(max(dur, 0.6) * 0.7, 2)})
    frames = []
    for i, t in enumerate(times):
        dst = os.path.join(workdir, f"lk_frame{i}.jpg")
        cmd = ["ffmpeg", "-y", "-v", "error"]
        if kind != "photo":
            cmd += ["-ss", str(t)]
        cmd += ["-i", src, "-frames:v", "1", "-vf", FRAME_VF, "-q:v", "3", dst]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if r.returncode == 0 and ok_file(dst, 1000):
            frames.append((dst, t))
    return frames


def sticker_area(bbox, w=FRAME_W, h=FRAME_H):
    """Зона стикера по рамке прочитанного текста: чуть шире (иконка, поля) и выше, в процентах кадра."""
    x0, y0, x1, y1 = bbox
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    bw, bh = (x1 - x0), (y1 - y0)
    aw = min(bw * 1.45 + 0.06 * w, 0.95 * w)
    ah = min(max(bh * 2.1, 0.045 * h), 0.2 * h)
    pct = lambda v, tot: round(max(0.0, min(100.0, v * 100.0 / tot)), 2)
    cxp = max(aw / 2, min(w - aw / 2, cx))  # зона целиком внутри кадра
    cyp = max(ah / 2, min(h - ah / 2, cy))
    return {"x_percentage": pct(cxp, w), "y_percentage": pct(cyp, h),
            "width_percentage": pct(aw, w), "height_percentage": pct(ah, h),
            "rotation_angle": 0, "corner_radius_percentage": 8}


def default_area():
    """Разумное место, если стикер на кадре не нашли (ссылка пришла из подписи или от владельца): нижняя треть, по центру."""
    return {"x_percentage": 50, "y_percentage": 82, "width_percentage": 60, "height_percentage": 7,
            "rotation_angle": 0, "corner_radius_percentage": 8}


def detect_link(src, kind, item, dur=0.0, workdir="out"):
    """Ищем ссылку в сторис. -> dict {url, seen_text, area, from, preview(путь кадра)} или None.
    Источники: подпись (caption) и текст на кадрах (стикер-ссылка нарисован в картинке)."""
    hits = {}  # url -> {"n": сколько кадров, "area": зона, "text": как прочитано, "frame": путь}
    frames = extract_frames(src, kind, dur, workdir)
    for path, _t in frames:
        try:
            lines = ocr_lines(path)
        except Exception as e:
            print(f"OCR не сработал: {type(e).__name__}", flush=True)
            return None
        for text, bbox, conf in lines:
            if conf < 0.5:
                continue
            for u in urls_in_text(_clean_ocr_line(text)):
                h = hits.setdefault(u, {"n": 0, "area": sticker_area(bbox), "text": text.strip(), "frame": path})
                h["n"] += 1
    cap_urls = urls_in_text(item.get("caption") or "")
    if hits:
        # чаще встречается на кадрах -> надёжнее; при равенстве — длиннее (с путём)
        url, h = max(hits.items(), key=lambda kv: (kv[1]["n"], len(kv[0])))
        return {"url": url, "seen_text": h["text"], "area": h["area"], "from": "frame", "preview": h["frame"],
                "box": h["area"]}
    if cap_urls:
        return {"url": cap_urls[0], "seen_text": cap_urls[0], "area": default_area(), "from": "caption",
                "preview": frames[0][0] if frames else None, "box": None}
    return None


def mark_preview(frame, area, dst):
    """Копия кадра с красной рамкой на найденном месте (для вопроса владельцу). Нет рамки -> просто сжатая копия."""
    vf = "scale=540:960"
    if area:
        x0 = (area["x_percentage"] - area["width_percentage"] / 2) / 100 * 540
        y0 = (area["y_percentage"] - area["height_percentage"] / 2) / 100 * 960
        w = area["width_percentage"] / 100 * 540
        h = area["height_percentage"] / 100 * 960
        vf += f",drawbox=x={x0:.0f}:y={y0:.0f}:w={w:.0f}:h={h:.0f}:color=red@0.9:t=3"
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", frame, "-vf", vf, "-q:v", "4", dst],
                       capture_output=True, text=True, timeout=60)
    return dst if r.returncode == 0 and ok_file(dst, 500) else None


def question_text(link, ttl_min):
    """Текст вопроса владельцу сторис."""
    url = link["url"]
    shown = re.sub(r"^https?://", "", url).rstrip("/")
    src = "на стикере-ссылке" if link["from"] == "frame" else "в подписи"
    t = [f"В сторис из Instagram есть ссылка. Вижу {src}: {link['seen_text'] if link['from'] == 'frame' else shown}"]
    if link["from"] == "frame":
        t.append("Instagram не отдаёт саму ссылку, я прочитал её с картинки. Если это только адрес сайта или прочиталось не так — нажми «Другая ссылка» и пришли полную.")
    t.append(f"Добавить в историю Telegram кликабельную ссылку {url} ?")
    t.append(f"Если не ответишь за {ttl_min} минут — выложу без ссылки.")
    return "\n\n".join(t)


def question_keyboard(ask_id):
    return {"inline_keyboard": [
        [{"text": "✅ Да, со ссылкой", "callback_data": f"lk:y:{ask_id}"}],
        [{"text": "✏️ Другая ссылка", "callback_data": f"lk:o:{ask_id}"},
         {"text": "🚫 Без ссылки", "callback_data": f"lk:n:{ask_id}"}],
    ]}
