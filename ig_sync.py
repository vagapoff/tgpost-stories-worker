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
import json, os, re, subprocess, sys, time

import requests

from ig_common import (log, mask, clean, load_accounts, dump_accounts, is_live, state_key, put_secret,
                       OWNER_ACCOUNT)
from story_lib import TG, Fail, ok_file, kind_of, prepare_video, prepare_photo, post_story

IG = "https://graph.instagram.com"
FB = "https://graph.facebook.com/v21.0"
STATE = "state/seen.json"
LIVE = os.environ.get("IG_SYNC_LIVE") == "1"
KEEP_SEC = 3 * 24 * 3600
REFRESH_EVERY = 7 * 24 * 3600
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


def process(acc, st, now, label):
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

    a_st = st.setdefault(state_key(acc), {"seen": {}, "initialized": False, "refreshed_at": 0})
    stories = list_stories(token, ig_user_id)
    log(f"[{label}] режим: БОЕВОЙ, активных сторис: {len(stories)}")
    changed = False

    if not a_st.get("initialized"):
        for s in stories:
            a_st["seen"][s["id"]] = now
        a_st["initialized"] = True
        a_st["live_armed"] = True
        log(f"[{label}] первый запуск: запомнил {len(stories)} текущих сторис, ничего не выкладываю")
        changed = True
    else:
        for s in sorted(stories, key=lambda x: x.get("timestamp") or ""):
            sid = s["id"]
            if sid in a_st["seen"]:
                continue
            src = "out/ig_src.bin"
            mu = s.get("media_url")
            got = bool(mu) and download(mu, src)
            via = "API" if got else None
            if not got:
                why = "нет media_url (музыка с авторскими правами?)" if not mu else "media_url не скачался"
                log(f"[{label}] {why} — пробую запасной способ (публичная копия по shortcode)")
                via, err = fallback_download(s, src)
                if not via:
                    # Не помечаем seen: повторим в следующий запуск. Человеку пишем один раз на сторис.
                    log(f"[{label}] запасной способ не сработал: {err}")
                    fn = a_st.setdefault("fallback_notified", {})
                    if sid not in fn:
                        fn[sid] = now
                        changed = True
                        notify(acc.get("chat_id"),
                               "Новая сторис в Instagram есть, но получить её файл не удалось ни через Instagram, "
                               "ни запасным способом. Буду пробовать ещё. Если хочешь быстрее — сохрани её в Instagram "
                               "и пришли мне файлом.")
                    continue
                log(f"[{label}] запасной способ сработал ({via})")
            kind = "photo" if s.get("media_type") == "IMAGE" else kind_of(src)
            if kind == "photo":
                dst, meta = "out/ig_story.jpg", prepare_photo(src, "out/ig_story.jpg")
                desc = "фото 1080×1920"
            else:
                dst, meta = "out/ig_story.mp4", prepare_video(src, "out/ig_story.mp4")
                desc = f"видео {meta['duration']:.0f} с, H.265 720×1280"
            j = post_story(tg, acc["bc"], int(acc.get("period") or 172800), dst, meta)
            if not j.get("ok"):
                log(f"[{label}] postStory failed: " + clean(j.get("description"), 120))
                continue  # не помечаем — повторим в следующий запуск
            log(f"[{label}] опубликовано: {desc}")
            notify(acc.get("chat_id"), f"Сторис из Instagram продублирована в твои истории Telegram ✅ ({desc}).")
            a_st["seen"][sid] = now
            changed = True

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
            changed = process(acc, st, now, label) or changed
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
