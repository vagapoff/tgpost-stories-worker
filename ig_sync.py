#!/usr/bin/env python3
"""Автодубль активных сторис Instagram -> истории Telegram, для многих людей.

Запуск: workflow ig-sync по repository_dispatch (его будит внешний cron каждые 15 минут) или вручную.
Аккаунты — секрет IG_ACCOUNTS: JSON-список либо шифрованный конверт AES-256-GCM (ключ IG_QUEUE_KEY).
Запись аккаунта: {"name", "ig_token", "ig_user_id", "bc", "chat_id", "period", "live"}.
Токен — системного пользователя Meta (SUAT, EAG…, бессрочный): graph.facebook.com/{ver}/{ig_user_id}/stories.
Без ig_user_id — прежний режим Instagram Login (graph.instagram.com/me/stories, продление токена раз в неделю).

Боевой режим (публикация) — только если есть флаг IG_SYNC_LIVE=1 И у записи live=true
(нет поля live — включён только у аккаунта Рустама). У остальных только проверка доступа к Instagram.
Первый боевой запуск аккаунта только запоминает текущие сторис (чтобы не выложить старое).
Дедуп: state/seen.json в ветке ig-state (ключи — хеш, ник только у Рустама). Обход всех аккаунтов за один запуск,
ошибка одного не мешает остальным, общий лимит времени.
Если API не отдал media_url (музыка), файл берётся запасным способом (yt-dlp по shortcode).
Репозиторий публичный: токены, id, chat_id и ссылки в лог не печатаются, значения маскируются.
"""
import datetime, json, os, re, subprocess, sys, time

import requests

from ig_common import (log, mask, clean, load_accounts, dump_accounts, is_live, state_key, put_secret,
                       load_prefs, user_prefs, link_answers, reaction_answers, can_encrypt, encrypt_obj, decrypt_obj, OWNER_ACCOUNT)
import link_lib
import reaction_lib
from story_lib import TG, Fail, ok_file, probe, kind_of, prepare_video, prepare_photo, post_story, MAX_SEC

IG = "https://graph.instagram.com"
FB = "https://graph.facebook.com/v21.0"
STATE = "state/seen.json"
LIVE = os.environ.get("IG_SYNC_LIVE") == "1"
LINKS = os.environ.get("IG_SYNC_LINKS", "1") != "0"  # вопрос про ссылку из сторис; 0 — выключить
LINK_ASK_TTL = 30 * 60  # без ответа за 30 минут выкладываем без ссылки
KEEP_SEC = 3 * 24 * 3600
REFRESH_EVERY = 7 * 24 * 3600
MAX_STORY_SEC = 59  # видео в истории Telegram — до 60 с; рилс длиннее обрезается до первых секунд
BUDGET_SEC = 9 * 60  # workflow timeout 12 минут: к 9-й останавливаемся и сохраняем состояние
os.makedirs("out", exist_ok=True)

tg = TG(os.environ.get("TG_BOT_TOKEN", ""))


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w"), ensure_ascii=False, indent=1, sort_keys=True)


def ig_get(path, token, base=IG, **params):
    r = requests.get(f"{base}/{path}", params={**params, "access_token": token}, timeout=40)
    try:
        j = r.json()
    except Exception:
        j = {"error": {"message": f"HTTP {r.status_code}"}}
    if r.status_code != 200 or "error" in j:
        raise Fail("Instagram: " + clean((j.get("error") or {}).get("message", r.status_code), 200))
    return j


def list_stories(token, ig_user_id=None):
    items, after = [], None
    for _ in range(5):
        params = {"fields": "id,media_type,media_url,thumbnail_url,permalink,shortcode,timestamp,caption"}
        if after:
            params["after"] = after
        if ig_user_id:  # SUAT: Graph API Facebook, сторис по id Instagram-аккаунта
            j = ig_get(f"{ig_user_id}/stories", token, base=FB, **params)
        else:
            j = ig_get("me/stories", token, **params)
        items += j.get("data") or []
        after = ((j.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not (j.get("paging") or {}).get("next"):
            break
    return items


def refresh_token(token):
    j = ig_get("refresh_access_token", token, grant_type="ig_refresh_token")
    return j.get("access_token"), int(j.get("expires_in") or 0)


def notify(chat_id, text):
    if chat_id and tg.token:
        tg.call("sendMessage", {"chat_id": chat_id, "text": text})


def download(url, dst):
    r = requests.get(url, timeout=120)
    with open(dst, "wb") as f:
        f.write(r.content)
    return ok_file(dst, 1000)


def shortcode_of(story):
    sc = story.get("shortcode")
    if sc:
        return sc
    m = re.search(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", story.get("permalink") or "")
    return m.group(1) if m else None


def fallback_download(story, dst):
    """Запасной способ: API не отдал media_url (обычно музыка с авторскими правами).
    Качаем публичную копию по shortcode: https://www.instagram.com/p/<shortcode>/ ."""
    sc = shortcode_of(story)
    if not sc or not re.fullmatch(r"[A-Za-z0-9_-]+", sc):
        return None, "нет shortcode"
    mask(sc)
    url = f"https://www.instagram.com/p/{sc}/"
    mask(url)
    errors = []
    # Только одиночные форматы «видео+звук в одном файле» (b): при склейке yt-dlp дописывает .mp4 к имени.
    for name, extra, fmt in (("yt-dlp", [], "b"),
                             ("yt-dlp-chrome", ["--impersonate", "chrome"], "b"),
                             ("yt-dlp-mp4", [], "b[ext=mp4]/b")):
        for f in (dst, dst + ".mp4", dst + ".part"):
            if os.path.exists(f):
                os.remove(f)
        try:
            r = subprocess.run(["yt-dlp", "-q", "--no-warnings", "--no-playlist", *extra,
                                "-f", fmt, "-o", dst, url],
                               capture_output=True, text=True, timeout=150)
            err = clean((r.stderr or "").strip().splitlines()[-1], 100) if (r.stderr or "").strip() else "no file"
        except Exception as e:
            err = clean(e, 100)
        if ok_file(dst, 1000):
            return name, None
        errors.append(f"{name}: {err}")
    return None, "; ".join(errors)


def parse_ts(s):
    """Время из Graph API: 2026-12-08T05:34:39+0000 -> unix."""
    try:
        return int(datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").timestamp())
    except Exception:
        return 0


def list_reels(token, ig_user_id, since=0):
    """Публикации аккаунта, только REELS. Листаем все страницы (не больше 8).
    Не останавливаемся по дате: у пробного рилса timestamp — день публикации, а в ленту он может выйти позже,
    и старые рилсы на следующих страницах тоже нужно видеть, чтобы пометить их уже известными."""
    fields = "id,media_type,media_product_type,is_shared_to_feed,media_url,permalink,shortcode,timestamp"
    items, after = [], None
    for _ in range(8):
        params = {"fields": fields, "limit": 25}
        if after:
            params["after"] = after
        if ig_user_id:
            j = ig_get(f"{ig_user_id}/media", token, base=FB, **params)
        else:
            j = ig_get("me/media", token, **params)
        data = j.get("data") or []
        items += data
        after = ((j.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not (j.get("paging") or {}).get("next") or not data:
            break
    return [m for m in items if m.get("media_product_type") == "REELS"]


def classify_reel(m):
    """'pick' — рилс в ленте; 'trial' — не в ленте (пробный рилс или опубликован без «Показывать в ленте»).
    API не даёт отдельного признака пробного рилса: is_shared_to_feed=false у пробных и у рилсов без показа в ленте."""
    return "trial" if m.get("is_shared_to_feed") is False else "pick"


def fetch_source(item, src, label):
    """Файл сторис/рилса: сначала media_url из API, иначе запасной способ (yt-dlp по shortcode).
    -> (способ или None, текст ошибки)"""
    mu = item.get("media_url")
    if mu and download(mu, src):
        return "API", None
    why = "нет media_url (музыка с авторскими правами?)" if not mu else "media_url не скачался"
    log(f"[{label}] {why} — пробую запасной способ (публичная копия по shortcode)")
    via, err = fallback_download(item, src)
    if via:
        log(f"[{label}] запасной способ сработал ({via})")
    else:
        log(f"[{label}] запасной способ не сработал: {err}")
    return via, err


REACTION = os.environ.get("IG_SYNC_REACTION", "1") != "0"  # искать стикер-реакцию в сторис IG и переносить её; 0 — выключить поиск
REACTION_SPOTS = [  # (центр x%, центр y%) по порядку предпочтения: правый низ, левый низ, правый верх, левый верх
    (80, 82), (20, 82), (80, 18), (20, 18),
]
REACTION_W, REACTION_H = 18, 10  # размер зоны в % ширины и высоты кадра (9:16: визуально почти квадрат)


def _rect(a):
    return (a["x_percentage"] - a["width_percentage"] / 2, a["y_percentage"] - a["height_percentage"] / 2,
            a["x_percentage"] + a["width_percentage"] / 2, a["y_percentage"] + a["height_percentage"] / 2)


def _overlap(a, b, margin=2.0):
    ax0, ay0, ax1, ay1 = _rect(a)
    bx0, by0, bx1, by1 = _rect(b)
    return not (ax1 + margin <= bx0 or bx1 + margin <= ax0 or ay1 + margin <= by0 or by1 + margin <= ay0)


def reaction_area(link_areas=None):
    """Зона стикера-реакции 🔥: правый нижний угол; если там зона ссылки — первый свободный угол из списка."""
    link_pos = [x["position"] for x in (link_areas or []) if x.get("position")]
    chosen = None
    for cx, cy in REACTION_SPOTS:
        cand = {"x_percentage": cx, "y_percentage": cy, "width_percentage": REACTION_W, "height_percentage": REACTION_H,
                "rotation_angle": 0, "corner_radius_percentage": 0}
        if not any(_overlap(cand, lp) for lp in link_pos):
            chosen = cand
            break
    if chosen is None:  # все углы заняты ссылкой — ставим в правый низ всё равно (ссылок столько не бывает)
        cx, cy = REACTION_SPOTS[0]
        chosen = {"x_percentage": cx, "y_percentage": cy, "width_percentage": REACTION_W, "height_percentage": REACTION_H,
                  "rotation_angle": 0, "corner_radius_percentage": 0}
    return {"position": chosen, "type": {"type": "suggested_reaction", "reaction_type": {"type": "emoji", "emoji": "🔥"}}}



def reaction_zone(area):
    """Зона стикера-реакции 🔥 в Telegram на месте, где стикер был в Instagram."""
    return {"position": area, "type": {"type": "suggested_reaction", "reaction_type": {"type": "emoji", "emoji": "🔥"}}}


def publish(acc, label, item, src, what, link=None, reaction=None):
    """Перекодировать и выложить в истории Telegram. link={"url", "area"} — кликабельная ссылка поверх картинки.
    -> True, если опубликовано (если Telegram не принял ссылку — выкладываем без неё)."""
    kind = "photo" if item.get("media_type") == "IMAGE" else kind_of(src)
    extra = ""
    if kind == "photo":
        dst, meta = "out/ig_story.jpg", prepare_photo(src, "out/ig_story.jpg")
        desc = "фото 1080×1920"
    else:
        try:
            src_dur = float((probe(src).get("format") or {}).get("duration") or 0)
        except Exception:
            src_dur = 0
        dst, meta = "out/ig_story.mp4", prepare_video(src, "out/ig_story.mp4")
        desc = f"видео {meta['duration']:.0f} с, H.265 720×1280"
        if what == "рилс" and src_dur > MAX_STORY_SEC + 0.5:
            extra = f" Рилс длиннее минуты — выложил первые {int(MAX_STORY_SEC)} с."
    period = int(acc.get("period") or 172800)
    link_areas = []
    if link and link.get("url"):
        mask(link["url"])
        link_areas = [{"position": link.get("area") or link_lib.default_area(), "type": {"type": "link", "url": link["url"]}}]
    react = [reaction_zone(reaction["area"])] if (REACTION and reaction and reaction.get("area")) else []
    # Попытки по порядку: ссылка + реакция -> только ссылка -> только реакция -> без зон. Дублей не будет:
    # следующая попытка делается, только если предыдущая не опубликовала историю.
    attempts = []
    if link_areas and react:
        attempts = [link_areas + react, link_areas, react, None]
    elif link_areas:
        attempts = [link_areas, None]
    elif react:
        attempts = [react, None]
    else:
        attempts = [None]
    j = {"ok": False}
    used = None
    for areas in attempts:
        j = post_story(tg, acc["bc"], period, dst, meta, areas=areas)
        if j.get("ok"):
            used = areas or []
            break
        log(f"[{label}] postStory не принят (зоны: {', '.join(a['type']['type'] for a in areas) if areas else 'нет'}): "
            + clean(j.get("description"), 120))
    if not j.get("ok"):
        return False
    with_link = any(a["type"]["type"] == "link" for a in used)
    with_reaction = any(a["type"]["type"] == "suggested_reaction" for a in used)
    if link_areas and not with_link:
        log(f"[{label}] ссылку Telegram не принял — история выложена без неё")
    log(f"[{label}] опубликовано ({what}): {desc}" + (" (обрезано до первых секунд)" if extra else "")
        + (", со ссылкой" if with_link else "") + (", с реакцией 🔥" if with_reaction else ""))
    who = f" из @{acc.get('name')}" if acc.get("name") else " из Instagram"
    if link and link.get("url") and not with_link:
        extra += " Ссылку Telegram не принял — история выложена без неё."
    elif with_link:
        extra += " Со ссылкой."
    if with_reaction:
        extra += " С реакцией 🔥."
    notify(acc.get("chat_id"), f"{what.capitalize()}{who} продублирован{'а' if what == 'сторис' else ''} в твои истории Telegram ✅ ({desc}).{extra}")
    publish.with_link = with_link
    publish.with_reaction = with_reaction
    publish.story_id = (j.get("result") or {}).get("id")
    return True


def ask_about_link(acc, label, s, src, ask_id, now):
    """Нашли ссылку в сторис: шлём владельцу кадр с рамкой и вопрос с кнопками. -> запись для состояния или None."""
    kind = "photo" if s.get("media_type") == "IMAGE" else kind_of(src)
    try:
        dur = float((probe(src).get("format") or {}).get("duration") or 0) if kind != "photo" else 0
    except Exception:
        dur = 0
    link = link_lib.detect_link(src, kind, s, dur)
    if not link:
        return None
    mask(link["url"])
    log(f"[{label}] в сторис найдена ссылка ({link['from']}), спрашиваю владельца")
    prev = link_lib.mark_preview(link["preview"], link.get("box"), "out/lk_preview.jpg") if link.get("preview") else None
    data = {"chat_id": acc["chat_id"], "caption": link_lib.question_text(link, LINK_ASK_TTL // 60),
            "reply_markup": json.dumps(link_lib.question_keyboard(ask_id))}
    if prev:
        with open(prev, "rb") as f:
            j = tg.call("sendPhoto", data, files={"photo": ("story.jpg", f, "image/jpeg")}, timeout=60)
    else:
        data["text"] = data.pop("caption")
        j = tg.call("sendMessage", data)
    if not j.get("ok"):
        log(f"[{label}] вопрос про ссылку не отправился: " + clean(j.get("description"), 100))
        return None
    return {"asked_at": now, "mid": (j.get("result") or {}).get("message_id"), "photo": bool(prev),
            "c": encrypt_obj({"url": link["url"], "area": link["area"]})}


def decide_link(acc, ask, ans, now):
    """-> ("wait", None) | ("url", {url, area}) | ("none", причина)."""
    try:
        cand = decrypt_obj(ask["c"])
    except Exception:
        cand = {}
    if ans and str(ans.get("uid")) in {str(acc.get("tg_user_id")), str(acc.get("chat_id"))}:
        if ans.get("a") == "n":
            return "none", "answer"
        if ans.get("a") == "y":
            custom = link_lib.normalize_url(ans.get("url")) if ans.get("url") else None
            if custom:
                return "url", {"url": custom, "area": cand.get("area") or link_lib.default_area()}
            if cand.get("url"):
                return "url", cand
            return "none", "answer"
    if now - int(ask.get("asked_at") or 0) >= LINK_ASK_TTL:
        return "none", "timeout"
    return "wait", None


def close_question(acc, ask, text):
    """Правим вопрос владельцу: итог без кнопок. Ошибки не важны."""
    if not ask.get("mid") or not tg.token:
        return
    key = "caption" if ask.get("photo") else "text"
    method = "editMessageCaption" if ask.get("photo") else "editMessageText"
    tg.call(method, {"chat_id": acc["chat_id"], "message_id": ask["mid"], key: text,
                     "reply_markup": json.dumps({"inline_keyboard": []})})


RX_ASK_TTL = 30 * 60  # без ответа на вопрос про реакцию за 30 минут — публикуем без реакции


def detect_reaction_in(s, src):
    """Стикер-реакция на кадрах сторис. -> dict reaction_lib или None."""
    kind = "photo" if s.get("media_type") == "IMAGE" else kind_of(src)
    try:
        dur = float((probe(src).get("format") or {}).get("duration") or 0) if kind != "photo" else 0
    except Exception:
        dur = 0
    best = None
    for path, _t in link_lib.extract_frames(src, kind, dur):
        d = reaction_lib.detect_reaction(path)
        if d and (best is None or d["score"] > best["score"]):
            best = dict(d, preview=path)
    return best


def ask_about_reaction(acc, label, s, src, ask_id, now, det):
    """Похоже на стикер-реакцию, но не уверенно: спрашиваем владельца. -> запись состояния или None."""
    prev = link_lib.mark_preview(det["preview"], det["area"], "out/rx_preview.jpg") if det.get("preview") else None
    text = ("Похоже, в сторис из Instagram есть стикер-реакция (отмечен рамкой).\n\n"
            "Поставить реакцию 🔥 в историю Telegram на это место?\n\n"
            f"Если не ответишь за {RX_ASK_TTL // 60} минут — выложу без реакции.")
    kb = {"inline_keyboard": [[{"text": "✅ Да, поставить 🔥", "callback_data": f"rx:y:{ask_id}"},
                               {"text": "🚫 Нет", "callback_data": f"rx:n:{ask_id}"}]]}
    data = {"chat_id": acc["chat_id"], "caption": text, "reply_markup": json.dumps(kb, ensure_ascii=False)}
    if prev:
        with open(prev, "rb") as f:
            j = tg.call("sendPhoto", data, files={"photo": ("story.jpg", f, "image/jpeg")}, timeout=60)
    else:
        data["text"] = data.pop("caption")
        j = tg.call("sendMessage", data)
    if not j.get("ok"):
        log(f"[{label}] вопрос про реакцию не отправился: " + clean(j.get("description"), 100))
        return None
    log(f"[{label}] похоже на стикер-реакцию, спрашиваю владельца")
    return {"asked_at": now, "mid": (j.get("result") or {}).get("message_id"), "photo": bool(prev),
            "c": encrypt_obj({"area": det["area"]})}


def decide_reaction(acc, ask, ans, now):
    """-> 'wait' | 'y' | 'n'."""
    if ans and str(ans.get("uid")) in {str(acc.get("tg_user_id")), str(acc.get("chat_id"))} and ans.get("a") in ("y", "n"):
        return ans["a"]
    if now - int(ask.get("asked_at") or 0) >= RX_ASK_TTL:
        return "n"
    return "wait"



def process_stories(acc, a_st, now, label, token, ig_user_id, stories_on, answers=None, r_prefs=None):
    answers = answers or {}
    stories = list_stories(token, ig_user_id)
    changed = False
    if not a_st.get("initialized") or not stories_on:
        # Первый запуск или «Перепост сторис» выключен: текущие сторис только запоминаем.
        new = [s for s in stories if s["id"] not in a_st["seen"]]
        for s in new:
            a_st["seen"][s["id"]] = now
        first = not a_st.get("initialized")
        a_st["initialized"] = True
        a_st["live_armed"] = True
        if first:
            log(f"[{label}] сторис: первый запуск, запомнил {len(stories)}, ничего не выкладываю")
        elif new:
            log(f"[{label}] сторис: перепост выключен, запомнил {len(new)}")
        return first or bool(new)
    log(f"[{label}] сторис: активных {len(stories)}")
    for s in sorted(stories, key=lambda x: x.get("timestamp") or ""):
        sid = s["id"]
        if sid in a_st["seen"]:
            continue
        ask_id = link_lib.ask_id_for(sid, acc.get("ig_user_id") or acc.get("name"))
        asks = a_st.setdefault("link_asks", {})
        ask = asks.get(ask_id)
        verdict, link, reason = "none", None, None
        if ask:  # вопрос про ссылку уже задан: ждём ответ, не публикуем, не спрашиваем повторно
            verdict, res = decide_link(acc, ask, answers.get(ask_id), now)
            if verdict == "wait":
                continue
            link, reason = (res if verdict == "url" else None), (res if verdict == "none" else None)
        src = "out/ig_src.bin"
        via, err = fetch_source(s, src, label)
        if not via:
            # Не помечаем seen: повторим в следующий запуск. Человеку пишем один раз на сторис.
            fn = a_st.setdefault("fallback_notified", {})
            if sid not in fn:
                fn[sid] = now
                changed = True
                notify(acc.get("chat_id"),
                       "Новая сторис в Instagram есть, но получить её файл не удалось ни через Instagram, "
                       "ни запасным способом. Буду пробовать ещё. Если хочешь быстрее — сохрани её в Instagram "
                       "и пришли мне файлом.")
            continue
        if ask is None and LINKS and acc.get("chat_id") and tg.token and can_encrypt():
            try:
                new_ask = ask_about_link(acc, label, s, src, ask_id, now)
            except Exception as e:  # поиск ссылки не должен мешать публикации
                log(f"[{label}] поиск ссылки не удался: {type(e).__name__}: {clean(e, 100)}")
                new_ask = None
            if new_ask:
                asks[ask_id] = new_ask
                changed = True
                continue  # публикуем после ответа или через 30 минут
        # --- реакция: ищем стикер-реакцию на кадре; если не уверены — спрашиваем владельца ---
        r_asks = a_st.setdefault("reaction_asks", {})
        r_ask = r_asks.get(ask_id)
        reaction = None
        if REACTION and acc.get("chat_id") and tg.token and can_encrypt():
            if r_ask is None:
                try:
                    det = detect_reaction_in(s, src)
                except Exception as e:
                    log(f"[{label}] поиск реакции не удался: {type(e).__name__}")
                    det = None
                if det and det["status"] == "found":
                    r_asks[ask_id] = {"decided": "y", "asked_at": now, "c": encrypt_obj({"area": det["area"]})}
                    r_ask = r_asks[ask_id]
                    changed = True
                    log(f"[{label}] на кадре найден стикер-реакция — поставлю 🔥 на его место")
                elif det and det["status"] == "maybe":
                    new_r = ask_about_reaction(acc, label, s, src, ask_id, now, det)
                    if new_r:
                        r_asks[ask_id] = new_r
                        r_ask = new_r
                        changed = True
            if r_ask is not None and "decided" not in r_ask:
                rv = decide_reaction(acc, r_ask, (reaction_answers(acc, r_prefs)).get(ask_id), now)
                if rv == "wait":
                    if ask is not None and "done_wait" not in ask:
                        pass
                    continue  # ждём ответа владельца (до 30 минут), потом без реакции
                r_ask["decided"] = rv
                changed = True
            if r_ask is not None and r_ask.get("decided") == "y":
                try:
                    reaction = decrypt_obj(r_ask["c"])
                except Exception:
                    reaction = None
        publish.with_link = False
        if publish(acc, label, s, src, "сторис", link=link, reaction=reaction):
            a_st["seen"][sid] = now
            changed = True
            if r_ask is not None and r_ask.get("mid") and not r_ask.get("closed"):
                r_ask["closed"] = True
                close_question(acc, r_ask, "✅ Выложил историю с реакцией 🔥." if publish.with_reaction
                               else "Выложил историю без реакции.")
            if ask:
                ask["done"] = now
                if verdict == "url":
                    close_question(acc, ask, "✅ Выложил в историю Telegram со ссылкой." if publish.with_link
                                   else "Выложил историю без ссылки: Telegram не принял ссылку.")
                elif reason == "timeout":
                    close_question(acc, ask, "Ответа не было 30 минут — выложил историю без ссылки.")
                else:
                    close_question(acc, ask, "Выложил историю без ссылки.")
    return changed


REELS_WATCH_SEC = 14 * 24 * 3600  # справочно: пробный рилс обычно выходит в ленту в пределах двух недель
OLD_REEL_SEC = 30 * 24 * 3600  # рилс старше 30 дней с публикации не выкладываем, если его не видели вне ленты


def process_reels(acc, a_st, now, label, token, ig_user_id, reels_at):
    """Правило Рустама: рилс появился в ленте -> выкладываем в истории; не в ленте -> ждём.
    Старые рилсы, которые уже были в ленте, не выкладываем.
    feed_base — рилсы, которые уже были в ленте (их не трогаем).
    reels_seen — уже выложенные в истории.
    reels_off_feed — рилсы, которые мы видели вне ленты (пробные). Если такой позже появился в ленте,
    выкладываем его даже при старой дате публикации: у пробного рилса timestamp остаётся днём публикации.
    Рилс, которого не было ни в базе, ни среди виденных вне ленты, и который опубликован больше 30 дней назад,
    считаем старым и в истории не выкладываем."""
    media = list_reels(token, ig_user_id)
    posted = a_st.setdefault("reels_seen", {})
    off_feed = a_st.setdefault("reels_off_feed", {})
    in_feed = [m for m in media if classify_reel(m) == "pick"]
    changed = False
    if a_st.get("reels_since") != reels_at or "feed_base" not in a_st:
        # момент включения: всё, что уже в ленте, считаем базой
        a_st["feed_base"] = {m["id"]: now for m in in_feed}
        for m in media:
            if classify_reel(m) == "trial":
                off_feed[m["id"]] = now
        a_st["reels_since"] = reels_at
        changed = True
        log(f"[{label}] рилсы: база ленты зафиксирована ({len(a_st['feed_base'])})")
    base = a_st["feed_base"]
    for m in sorted(media, key=lambda x: x.get("timestamp") or ""):
        rid = m["id"]
        if rid in posted or rid in base:
            continue
        if classify_reel(m) == "trial":
            if rid not in off_feed:
                off_feed[rid] = now
                changed = True
            continue  # не в ленте: ждём, вдруг появится позже
        ts = parse_ts(m.get("timestamp"))
        graduated = rid in off_feed
        if not graduated and ts and now - ts > OLD_REEL_SEC:
            base[rid] = now
            changed = True
            log(f"[{label}] рилсы: старый рилс уже был в ленте, пропускаю")
            continue
        src = "out/ig_src.bin"
        via, err = fetch_source(m, src, label)
        if not via:
            fn = a_st.setdefault("fallback_notified", {})
            if rid not in fn:
                fn[rid] = now
                changed = True
                notify(acc.get("chat_id"), "Новый рилс в ленте Instagram есть, но получить его файл не удалось. Буду пробовать ещё.")
            continue
        if publish(acc, label, m, src, "рилс"):
            posted[rid] = now
            off_feed.pop(rid, None)
            changed = True
    # Выложенные не забываем через 30 дней: иначе старый рилс снова стал бы «новым».
    for k, t in list(posted.items()):
        if now - int(t) > 30 * 24 * 3600 and k not in base:
            base[k] = t
            changed = True
    return changed


def process(acc, st, now, label, prefs):
    token = acc.get("ig_token")
    if not token:
        log(f"[{label}] нет токена Instagram")
        return False
    ig_user_id = str(acc.get("ig_user_id") or "") or None
    live_acc = LIVE and is_live(acc) and bool(acc.get("bc"))

    if not live_acc:
        # Боевой режим не включён: только проверяем, что доступ к Instagram жив. Состояние не трогаем.
        n = len(list_stories(token, ig_user_id))
        log(f"[{label}] режим: тест (публикация выключена), доступ к Instagram есть, активных сторис: {n}")
        return False

    stories_on, reels_on, reels_at = user_prefs(acc, prefs)
    a_st = st.setdefault(state_key(acc), {"seen": {}, "initialized": False, "refreshed_at": 0})
    log(f"[{label}] режим: БОЕВОЙ, перепост сторис: {'вкл' if stories_on else 'выкл'}, рилсов: {'вкл' if reels_on else 'выкл'}")
    changed = process_stories(acc, a_st, now, label, token, ig_user_id, stories_on, link_answers(acc, prefs), prefs)
    if reels_on and reels_at:
        try:
            changed = process_reels(acc, a_st, now, label, token, ig_user_id, reels_at) or changed
        except Fail as e:
            log(f"[{label}] рилсы: ошибка: {clean(e)}")

    # чистка старых id
    old = [k for k, t in a_st["seen"].items() if now - int(t) > KEEP_SEC]
    for k in old:
        del a_st["seen"][k]
    a_st.pop("dry_done", None)
    fn = a_st.get("fallback_notified", {})
    for k in [k for k, t in fn.items() if now - int(t) > KEEP_SEC]:
        del fn[k]
    la = a_st.get("link_asks", {})
    for k in [k for k, v in la.items() if now - int(v.get("asked_at") or 0) > KEEP_SEC]:
        del la[k]
    changed = changed or bool(old)

    # продление токена раз в неделю; SUAT (есть ig_user_id) бессрочный — продлевать не нужно
    if not ig_user_id and now - int(a_st.get("refreshed_at") or 0) > REFRESH_EVERY:
        try:
            new, exp = refresh_token(token)
            if new:
                mask(new)
                acc["ig_token"] = new
                a_st["refreshed_at"] = now
                a_st["token_expires_at"] = now + exp
                changed = True
                acc["_token_changed"] = True
                log(f"[{label}] токен продлён на {exp // 86400} дн.")
        except Fail as e:
            log(f"[{label}] продлить токен не вышло: {e}")
    return changed


def main():
    t0 = time.time()
    try:
        accounts, plain = load_accounts(os.environ.get("IG_ACCOUNTS"))
    except Exception as e:
        log("IG_ACCOUNTS не читается: " + type(e).__name__)
        sys.exit(1)
    if not accounts:
        log("IG_ACCOUNTS не задан — автодубль не настроен, выходим")
        return
    for a in accounts:
        for k in ("ig_token", "bc", "ig_user_id", "chat_id", "tg_user_id", "shortcode"):
            mask(a.get(k))
        if a.get("name") != OWNER_ACCOUNT:
            mask(a.get("name"))
    log(f"аккаунтов: {len(accounts)}, боевой флаг {'включён' if LIVE else 'выключен'}")

    st = load_state()
    prefs = load_prefs()
    now = int(time.time())
    changed = False
    token_changed = False
    done = 0
    for i, acc in enumerate(accounts, 1):
        label = OWNER_ACCOUNT if acc.get("name") == OWNER_ACCOUNT else f"acc{i}"
        if time.time() - t0 > BUDGET_SEC:
            log(f"лимит времени: обработано {done} из {len(accounts)}, остальные в следующий запуск")
            break
        try:
            changed = process(acc, st, now, label, prefs) or changed
        except Fail as e:
            log(f"[{label}] ошибка: {clean(e)}")
        except Exception as e:  # один сбойный аккаунт не должен ронять остальных
            log(f"[{label}] сбой: {type(e).__name__}: {clean(e, 120)}")
        done += 1
        token_changed = token_changed or bool(acc.pop("_token_changed", False))
        if os.path.exists("out"):
            for f in os.listdir("out"):
                try:
                    os.remove(os.path.join("out", f))
                except OSError:
                    pass
    if changed:
        save_state(st)

    # Список аккаунтов: при смене токена и один раз при переходе открытого JSON в шифрованный вид.
    if token_changed or (plain and os.environ.get("IG_QUEUE_KEY")):
        try:
            raw = dump_accounts(accounts)
            if load_accounts(raw)[0] == accounts and put_secret("IG_ACCOUNTS", raw):
                log("секрет IG_ACCOUNTS обновлён" + (" (шифрованный формат)" if raw.startswith('{"enc"') else ""))
            else:
                log("не смог обновить секрет IG_ACCOUNTS (нет GH_SECRETS_PAT или ключа?)")
        except Exception as e:
            log("не смог обновить IG_ACCOUNTS: " + type(e).__name__)
    log(f"готово за {time.time() - t0:.0f} с")


if __name__ == "__main__":
    main()
