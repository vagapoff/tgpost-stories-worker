"""Поиск стикера-реакции Instagram (эмодзи-слайдер) на кадре сторис.

Instagram API стикеры не отдаёт, поэтому смотрим на сам кадр. У эмодзи-слайдера Instagram есть характерная
деталь: тонкая цветная полоска-шкала (градиент) во всю ширину белой «пилюли», а над ней эмодзи.
Фон сторис часто сам белый, поэтому пилюлю по белому не найти — ищем полоску-шкалу: длинный тонкий
горизонтальный отрезок насыщенного цвета, над которым есть белая подложка и цветное эмодзи.
Результат: 'found' (уверенно), 'maybe' (похоже, но не уверенно — спросить владельца), None (нет).
"""
try:
    import cv2
    import numpy as np
except ImportError:  # в Actions opencv не ставится заранее
    cv2 = None
    np = None

WORK_W = 540


def _area(cx, cy, w, h, W, H):
    """Прямоугольник стикера (пиксели уменьшенного кадра) -> зона Telegram в процентах, внутри кадра."""
    wp = min(max(w / W * 100 * 1.1, 16.0), 70.0)
    hp = min(max(h / H * 100 * 1.3, 7.0), 30.0)
    cxp = min(max(cx / W * 100, wp / 2), 100 - wp / 2)
    cyp = min(max(cy / H * 100, hp / 2), 100 - hp / 2)
    return {"x_percentage": round(cxp, 2), "y_percentage": round(cyp, 2),
            "width_percentage": round(wp, 2), "height_percentage": round(hp, 2),
            "rotation_angle": 0, "corner_radius_percentage": 0}


def _runs(row, min_len):
    """Непрерывные отрезки True в строке длиной >= min_len. -> [(x0, x1)]"""
    out, start = [], None
    for i, v in enumerate(row):
        if v and start is None:
            start = i
        elif not v and start is not None:
            if i - start >= min_len:
                out.append((start, i))
            start = None
    if start is not None and len(row) - start >= min_len:
        out.append((start, len(row)))
    return out


def _tracks(img):
    """Кандидаты-шкалы: длинные тонкие горизонтальные цветные полоски. -> [(x0, x1, y_center, thickness)]"""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    colorful = ((hsv[..., 1] > 80) & (hsv[..., 2] > 80)).astype(np.uint8)
    H, W = colorful.shape
    min_len = int(0.30 * W)
    found = []
    seg_min = int(0.06 * W)
    for y in range(H):
        segs = _runs(colorful[y] > 0, seg_min)
        # склеиваем куски одной строки через разрыв (эмодзи поверх шкалы): суммарная длина цветного >= min_len
        i = 0
        while i < len(segs):
            a, b = segs[i]
            colored = b - a
            j = i + 1
            while j < len(segs) and segs[j][0] - b <= 0.22 * W:
                colored += segs[j][1] - segs[j][0]
                b = segs[j][1]
                j += 1
            if colored >= min_len and (b - a) >= 0.30 * W:
                found.append((a, b, y))
            i = j if j > i + 1 else i + 1
    # группируем соседние строки в полоски
    groups = []
    for x0, x1, y in found:
        for g in groups:
            if abs(g["y1"] - y) <= 2 and min(g["x1"], x1) - max(g["x0"], x0) > 0.6 * (x1 - x0):
                g["y1"] = y
                g["x0"] = min(g["x0"], x0)
                g["x1"] = max(g["x1"], x1)
                break
        else:
            groups.append({"x0": x0, "x1": x1, "y0": y, "y1": y})
    out = []
    for g in groups:
        thick = g["y1"] - g["y0"] + 1
        if thick <= 0.012 * H:  # шкала тонкая
            out.append((g["x0"], g["x1"], (g["y0"] + g["y1"]) / 2, thick))
    return out


def _score_track(img, tr):
    """Шкала должна лежать в нижней части белой пилюли, а над ней — цветное эмодзи."""
    x0, x1, yc, thick = tr
    H, W = img.shape[:2]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    tw = x1 - x0
    pill_h = tw / 5.2  # пропорции пилюли слайдера ~ 5:1
    top = int(max(0, yc - pill_h * 0.85))
    bot = int(min(H, yc + pill_h * 0.25))
    xa, xb = int(x0), int(x1)
    roi = hsv[top:bot, xa:xb]
    if roi.size == 0:
        return 0.0, {}
    white = (roi[..., 2] > 215) & (roi[..., 1] < 45)
    white_share = float(white.mean())
    colorful = (roi[..., 1] > 80) & (roi[..., 2] > 80)
    # эмодзи: цветное пятно в средней части над шкалой, не у самых краёв
    rh = roi.shape[0]
    y_track = int(yc - top)
    upper = colorful[:max(1, y_track - 2), int(roi.shape[1] * 0.2):int(roi.shape[1] * 0.8)]
    emo = float(upper.mean()) if upper.size else 0.0
    # под шкалой (низ пилюли) тоже белое
    below = white[min(rh - 1, y_track + int(thick) + 1):, :]
    below_white = float(below.mean()) if below.size else 0.0
    score = 0.0
    if white_share < 0.3:  # без белой подложки-пилюли это не слайдер
        return 0.0, {"white": round(white_share, 2)}
    if white_share > 0.45:
        score += 0.35
    else:
        score += 0.15
    if emo > 0.05:
        score += 0.4
    elif emo > 0.02:
        score += 0.2
    if below_white > 0.5:
        score += 0.25
    return score, {"white": round(white_share, 2), "emoji": round(emo, 2), "below": round(below_white, 2)}


def detect_reaction(frame_path):
    """-> dict {status: 'found'|'maybe', area, score, details} или None."""
    if cv2 is None:
        return None
    img = cv2.imread(frame_path)
    if img is None:
        return None
    H0, W0 = img.shape[:2]
    img = cv2.resize(img, (WORK_W, int(H0 * WORK_W / W0)), interpolation=cv2.INTER_AREA)
    H, W = img.shape[:2]
    best = None
    for tr in _tracks(img):
        score, det = _score_track(img, tr)
        if best is None or score > best[0]:
            best = (score, tr, det)
    if best is None or best[0] < 0.5:
        return None
    score, (x0, x1, yc, _), det = best
    tw = x1 - x0
    pill_h = tw / 5.2
    cy = yc - pill_h * 0.30
    area = _area((x0 + x1) / 2, cy, tw, pill_h, W, H)
    return {"status": "found" if score >= 0.9 else "maybe", "area": area, "score": round(score, 2), "details": det}
