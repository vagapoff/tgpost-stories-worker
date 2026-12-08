#!/usr/bin/env python3
"""Автодубль активных сторис Instagram -> истории Telegram.

Запуск по расписанию (GitHub Actions, каждые 15 минут).
Аккаунты берутся из секрета IG_ACCOUNTS (JSON):
  [{"name": "rustam", "ig_token": "...", "bc": "<business_connection_id>",
    "chat_id": 140029, "period": 172800, "ig_user_id": "1784..."}]
Если задан ig_user_id — токен системного пользователя Meta (SUAT, начинается на EAG, бессрочный):
запросы идут на graph.facebook.com/{ver}/{ig_user_id}/stories, продлевать токен не нужно.
Без ig_user_id — прежний режим (токен Instagram Login, graph.instagram.com/me/stories, продление раз в неделю).
Пока IG_ACCOUNTS нет — скрипт ничего не делает и завершается успешно.

Дедуп: файл state/seen.json в ветке ig-state (его сохраняет workflow).
Первый запуск для аккаунта только запоминает текущие сторис, ничего не выкладывает
(чтобы не продублировать старые).
Публикация только если IG_SYNC_LIVE=1; иначе тестовый режим: готовит файл, не публикует.
Токен Instagram продлевается (refresh_access_token), новый кладётся в секрет IG_ACCOUNTS.
Значения токенов и id маскируются в логах: репозиторий публичный.
"""
import json, os, re, subprocess, sys, time
from base64 import b64encode

import requests
from nacl import encoding, public

from story_lib import TG, Fail, ok_file, kind_of, prepare_video, prepare_photo, post_story

IG = "https://graph.instagram.com"
FB = "https://graph.facebook.com/v21.0"
REPO = os.environ.get("GITHUB_REPOSITORY", "vagapoff/tgpost-stories-worker")
STATE = "state/seen.json"
LIVE = os.environ.get("IG_SYNC_LIVE") == "1"
LIVE_ACCOUNT = "vagapoff.ai"
KEEP_SEC = 3 * 24 * 3600
REFRESH_EVERY = 7 * 24 * 3600
os.makedirs("out", exist_ok=True)


def log(m):
    print(m, flush=True)


def mask(v):
    if v not in (None, ""):
        print(f"::add-mask::{v}", flush=True)


accounts = json.loads(os.environ.get("IG_ACCOUNTS") or "[]")
for a in accounts:
    mask(a.get("ig_token"))
    mask(a.get("bc"))
    mask(a.get("ig_user_id"))
    mask(a.get("chat_id"))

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
        raise Fail("Instagram: " + str((j.get("error") or {}).get("message", r.status_code))[:200])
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


def put_secret(name, value):
    """Обновить секрет Actions через GitHub API (нужен GH_SECRETS_PAT: Secrets RW)."""
    pat = os.environ.get("GH_SECRETS_PAT")
    if not pat:
        return False
    h = {"Authorization": f"Bearer {pat}", "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    k = requests.get(f"https://api.github.com/repos/{REPO}/actions/secrets/public-key", headers=h, timeout=30).json()
    sealed = public.SealedBox(public.PublicKey(k["key"].encode(), encoding.Base64Encoder())).encrypt(value.encode())
    r = requests.put(f"https://api.github.com/repos/{REPO}/actions/secrets/{name}", headers=h, timeout=30,
                     json={"encrypted_value": b64encode(sealed).decode(), "key_id": k["key_id"]})
    return r.status_code in (201, 204)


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
    url = f"https://www.instagram.com/p/{sc}/"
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
            err = (r.stderr or "").strip().splitlines()[-1][:120] if (r.stderr or "").strip() else "no file"
        except Exception as e:
            err = str(e)[:120]
        if ok_file(dst, 1000):
            return name, None
        errors.append(f"{name}: {err}")
    return None, "; ".join(errors)


def process(acc, st, now):
    name = acc.get("name") or "acc"
    token = acc.get("ig_token")
    if not token:
        log(f"[{name}] нет токена Instagram")
        return False
    a_st = st.setdefault(name, {"seen": {}, "initialized": False, "refreshed_at": 0})
    ig_user_id = str(acc.get("ig_user_id") or "") or None
    stories = list_stories(token, ig_user_id)
    log(f"[{name}] активных сторис: {len(stories)}")
    changed = False
    # Боевой режим только для аккаунта Рустама (vagapoff.ai) и только если IG_SYNC_LIVE=1.
    live_acc = LIVE and name == LIVE_ACCOUNT
    log(f"[{name}] режим: {'БОЕВОЙ' if live_acc else 'тест'}")

    if not a_st.get("initialized"):
        for s in stories:
            a_st["seen"][s["id"]] = now
        a_st["initialized"] = True
        if live_acc:
            a_st["live_armed"] = True
        log(f"[{name}] первый запуск: запомнил {len(stories)} текущих сторис, ничего не выкладываю")
        changed = True
    elif live_acc and not a_st.get("live_armed"):
        # Первое включение боевого режима: всё, что уже есть в Instagram (и всё, что пробный режим
        # только подготовил), считаем уже учтённым. Дублируются только сторис, появившиеся после включения.
        for s in stories:
            a_st["seen"][s["id"]] = now
        for sid in a_st.get("dry_done", {}):
            a_st["seen"].setdefault(sid, now)
        a_st["live_armed"] = True
        changed = True
        log(f"[{name}] боевой режим включён: запомнил {len(stories)} текущих сторис, их не выкладываю; дальше только новые")
    else:
        for s in sorted(stories, key=lambda x: x.get("timestamp") or ""):
            sid = s["id"]
            if sid in a_st["seen"]:
                continue
            live = live_acc and bool(acc.get("bc"))
            if not live and sid in a_st.get("dry_done", {}):
                continue
            src = "out/ig_src.bin"
            mu = s.get("media_url")
            got = bool(mu) and download(mu, src)
            via = "API" if got else None
            if not got:
                why = "нет media_url (музыка с авторскими правами?)" if not mu else "media_url не скачался"
                log(f"[{name}] {why} — пробую запасной способ (публичная копия по shortcode)")
                via, err = fallback_download(s, src)
                if not via:
                    # Не помечаем seen: повторим в следующий запуск. Рустаму пишем один раз на сторис.
                    log(f"[{name}] запасной способ не сработал: {err}")
                    fn = a_st.setdefault("fallback_notified", {})
                    if sid not in fn:
                        fn[sid] = now
                        changed = True
                        notify(acc.get("chat_id"),
                               "Новая сторис в Instagram есть, но получить её файл не удалось ни через Instagram, "
                               "ни запасным способом. Буду пробовать ещё. Если хочешь быстрее — сохрани её в Instagram "
                               "и пришли мне файлом.")
                    continue
                log(f"[{name}] запасной способ сработал ({via})")
            kind = "photo" if s.get("media_type") == "IMAGE" else kind_of(src)
            if kind == "photo":
                dst, meta = "out/ig_story.jpg", prepare_photo(src, "out/ig_story.jpg")
                desc = "фото 1080×1920"
            else:
                dst, meta = "out/ig_story.mp4", prepare_video(src, "out/ig_story.mp4")
                desc = f"видео {meta['duration']:.0f} с, H.265 720×1280"
            if live:
                j = post_story(tg, acc["bc"], int(acc.get("period") or 172800), dst, meta)
                if not j.get("ok"):
                    log(f"[{name}] postStory failed: " + str(j.get("description"))[:160])
                    continue  # не помечаем — повторим в следующий запуск
                log(f"[{name}] опубликовано: {desc}")
                notify(acc.get("chat_id"), f"Сторис из Instagram продублирована в твои истории Telegram ✅ ({desc}).")
                a_st["seen"][sid] = now
                changed = True
            else:
                # Тест: не помечаем — при включении боевого режима сторис ещё в пределах 24 ч продублируется.
                a_st.setdefault("dry_done", {})[sid] = now
                changed = True
                log(f"[{name}] ТЕСТ: {desc} готово, в истории НЕ выложено")
                continue

    # чистка старых id
    old = [k for k, t in a_st["seen"].items() if now - int(t) > KEEP_SEC]
    for k in old:
        del a_st["seen"][k]
    dd = a_st.get("dry_done", {})
    for k in [k for k, t in dd.items() if now - int(t) > KEEP_SEC]:
        del dd[k]
    fn = a_st.get("fallback_notified", {})
    for k in [k for k, t in fn.items() if now - int(t) > KEEP_SEC]:
        del fn[k]
    changed = changed or bool(old)

    # продление токена раз в неделю (токен живёт 60 дней, продлевать можно после 24 ч)
    # SUAT (есть ig_user_id) бессрочный — продлевать не нужно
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
                log(f"[{name}] токен продлён на {exp // 86400} дн.")
        except Fail as e:
            log(f"[{name}] продлить токен не вышло: {e}")
    return changed


def main():
    if not accounts:
        log("IG_ACCOUNTS не задан — автодубль не настроен, выходим")
        return
    st = load_state()
    now = int(time.time())
    changed = False
    token_changed = False
    for acc in accounts:
        try:
            changed = process(acc, st, now) or changed
        except Fail as e:
            log(f"[{acc.get('name')}] ошибка: {e}")
        token_changed = token_changed or bool(acc.pop("_token_changed", False))
    if changed:
        save_state(st)
    if token_changed:
        ok = put_secret("IG_ACCOUNTS", json.dumps(accounts, ensure_ascii=False))
        log("секрет IG_ACCOUNTS обновлён" if ok else "не смог обновить секрет IG_ACCOUNTS (нет GH_SECRETS_PAT?)")


if __name__ == "__main__":
    main()
