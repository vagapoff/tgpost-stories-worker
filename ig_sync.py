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
                       load_prefs, user_prefs, OWNER_ACCOUNT)
from story_lib import TG, Fail, ok_file, probe, kind_of, prepare_video, prepare_photo, post_story, MAX_SEC

IG = "https://graph.instagram.com"
FB = "https://graph.facebook.com/v21.0"
STATE = "state/seen.json"
LIVE = os.environ.get("IG_SYNC_LIVE") == "1"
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
        params = {"fields": "id,media_type,media_url,thumbnail_url,permalink,shortcode,timestamp"}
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
    """Публикации аккаунта, только REELS. Листаем страницы, пока не дойдём до since (не больше 8 страниц)."""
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
        if not since or parse_ts(data[-1].get("timestamp")) < since:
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


def publish(acc, label, item, src, what):
    """Перекодировать и выложить в истории Telegram. -> True, если опубликовано."""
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
    j = post_story(tg, acc["bc"], int(acc.get("period") or 172800), dst, meta)
    if not j.get("ok"):
        log(f"[{label}] postStory failed: " + clean(j.get("description"), 120))
        return False
    log(f"[{label}] опубликовано ({what}): {desc}" + (" (обрезано до первых секунд)" if extra else ""))
    who = f" из @{acc.get('name')}" if acc.get("name") else " из Instagram"
    notify(acc.get("chat_id"), f"{what.capitalize()}{who} продублирован{'а' if what == 'сторис' else ''} в твои истории Telegram ✅ ({desc}).{extra}")
    return True


def process_stories(acc, a_st, now, label, token, ig_user_id, stories_on):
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
        if publish(acc, label, s, src, "сторис"):
            a_st["seen"][sid] = now
            changed = True
    return changed


REELS_WATCH_SEC = 14 * 24 * 3600  # следим за рилсом не в ленте до 14 дней с публикации


def process_reels(acc, a_st, now, label, token, ig_user_id, reels_at):
    """Правило Рустама: рилс появился в ленте -> выкладываем в истории; не в ленте -> ждём.
    Считается момент появления В ЛЕНТЕ, а не дата публикации: рилс, впервые замеченный в ленте после включения
    перепоста и ещё не выложенный, выкладываем, даже если опубликован раньше.
    feed_base — рилсы, которые уже были в ленте на момент включения (их не трогаем).
    reels_seen — уже выложенные в истории."""
    media = list_reels(token, ig_user_id, since=now - REELS_WATCH_SEC)
    posted = a_st.setdefault("reels_seen", {})
    in_feed = [m for m in media if classify_reel(m) == "pick"]
    changed = False
    if a_st.get("reels_since") != reels_at or "feed_base" not in a_st:
        if a_st.get("reels_since") != reels_at or "feed_base" not in a_st:
            # момент включения: всё, что уже в ленте, считаем базой
            a_st["feed_base"] = {m["id"]: now for m in in_feed}
        a_st["reels_since"] = reels_at
        changed = True
        log(f"[{label}] рилсы: база ленты зафиксирована ({len(a_st['feed_base'])})")
    base = a_st["feed_base"]
    for m in sorted(media, key=lambda x: x.get("timestamp") or ""):
        rid = m["id"]
        if rid in posted or rid in base:
            continue
        if classify_reel(m) == "trial":
            continue  # не в ленте: ждём, вдруг появится позже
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
            changed = True
    old = [k for k, t in posted.items() if now - int(t) > 30 * 24 * 3600]
    for k in old:
        del posted[k]
    return changed or bool(old)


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
    changed = process_stories(acc, a_st, now, label, token, ig_user_id, stories_on)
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
