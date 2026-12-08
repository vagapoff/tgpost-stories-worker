#!/usr/bin/env python3
"""Обмен кода Facebook Login for Business (Instagram API with Unified Login) на токен
системного пользователя бизнес-интеграции (SUAT) и сохранение аккаунта в IG_ACCOUNTS.

Запуск: repository_dispatch type=ig_oauth,
client_payload {code, chat_id, tg_user_id, bc, period, ig_username}.
Нужны секреты: IG_APP_SECRET (секрет приложения Meta), GH_SECRETS_PAT (Secrets RW), TG_BOT_TOKEN.
IG_APP_ID необязателен (по умолчанию — приложение «Tgpost Stories»).
Код, токены и id маскируются в логах: репозиторий публичный.

Документация Meta:
- обмен кода: GET graph.facebook.com/{ver}/oauth/access_token?client_id&client_secret&code
- id аккаунтов Instagram клиента: GET /me/assigned_instagram_accounts?fields=id,username
"""
import json, os, sys, time
from base64 import b64decode, b64encode
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ig_common import put_secret, mask, log, load_accounts, dump_accounts, is_live  # noqa: E402
from story_lib import TG  # noqa: E402

FB = "https://graph.facebook.com/v21.0"
DEFAULT_APP_ID = "29249064091386813"
REPO = os.environ.get("GITHUB_REPOSITORY", "vagapoff/tgpost-stories-worker")
QUEUE_BRANCH = "ig-requests"
QUEUE_PATH = "requests.json"

ev = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
p = ev.get("client_payload") or {}
code = (p.get("code") or "").strip().removesuffix("#_")
for k in ("code", "bc", "chat_id", "tg_user_id"):
    mask(p.get(k))
tg = TG(os.environ.get("TG_BOT_TOKEN", ""))
chat_id = p.get("chat_id")


def tell(text):
    if chat_id and tg.token:
        tg.call("sendMessage", {"chat_id": chat_id, "text": text})


def fail(msg, user_msg=None):
    log("FAIL " + msg)
    tell("Не получилось подключить Instagram: " + (user_msg or msg))
    sys.exit(0)  # ожидаемая неудача подключения: человеку уже написали, workflow не помечаем упавшим


def gh_headers():
    pat = os.environ.get("GH_SECRETS_PAT")
    return {"Authorization": f"Bearer {pat}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _queue_key():
    from base64 import b64decode as _d
    k = os.environ.get("IG_QUEUE_KEY", "").strip()
    return _d(k) if k else None


def queue_decode(file_obj):
    """file_obj — разобранный JSON файла очереди (шифрованный конверт или старый открытый)."""
    if isinstance(file_obj, dict) and file_obj.get("enc") == "aes-256-gcm":
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = _queue_key()
        if not key:
            raise ValueError("no IG_QUEUE_KEY")
        pt = AESGCM(key).decrypt(b64decode(file_obj["iv"]), b64decode(file_obj["data"]), None)
        return json.loads(pt.decode("utf-8"))
    return file_obj


def queue_encode(q):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = _queue_key()
    if not key:
        raise ValueError("no IG_QUEUE_KEY")
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(q, ensure_ascii=False).encode("utf-8"), None)
    env = {"enc": "aes-256-gcm", "iv": b64encode(iv).decode(), "data": b64encode(ct).decode()}
    return json.dumps(env, indent=1) + "\n"


def queue_set_status(tg_user_id, status):
    """Обновить статус заявки в ветке ig-requests (файл requests.json)."""
    if not os.environ.get("GH_SECRETS_PAT") or not tg_user_id:
        return False
    h = gh_headers()
    url = f"https://api.github.com/repos/{REPO}/contents/{QUEUE_PATH}"
    for _ in range(3):
        r = requests.get(url, headers=h, params={"ref": QUEUE_BRANCH}, timeout=30)
        if r.status_code == 404:
            return False
        j = r.json()
        try:
            q = queue_decode(json.loads(b64decode(j.get("content") or "").decode("utf-8")))
        except Exception:
            return False
        hit = False
        for x in q.get("requests") or []:
            if str(x.get("tg_user_id")) == str(tg_user_id):
                x["status"] = status
                x["updated_at"] = int(time.time())
                hit = True
        if not hit:
            return False
        q["updated_at"] = int(time.time())
        w = requests.put(url, headers=h, timeout=30, json={
            "message": "ig-requests: обновление очереди",
            "content": b64encode(queue_encode(q).encode()).decode(),
            "branch": QUEUE_BRANCH, "sha": j["sha"]})
        if w.status_code in (200, 201):
            return True
        if w.status_code not in (409, 422):
            return False
    return False


def main():
    secret = os.environ.get("IG_APP_SECRET", "")
    app_id = os.environ.get("IG_APP_ID") or DEFAULT_APP_ID
    if not secret:
        fail("нет секрета IG_APP_SECRET.", "подключение Instagram ещё настраивается. Заявка сохранена, я напишу, когда можно будет войти.")
    if not code:
        fail("код пустой.")
    if not os.environ.get("GH_SECRETS_PAT"):
        fail("нет секрета GH_SECRETS_PAT.", "подключение Instagram ещё настраивается. Заявка сохранена.")

    r = requests.get(f"{FB}/oauth/access_token", timeout=40, params={
        "client_id": app_id, "client_secret": secret, "code": code})
    try:
        j = r.json()
    except Exception:
        j = {}
    token = j.get("access_token")
    if not token:
        err = str((j.get("error") or {}).get("message", r.status_code))[:160]
        log("обмен кода не удался: " + err.replace(secret, "***"))
        fail("обмен кода не удался.", "код не подошёл (возможно, он устарел). Нажми «Войти и дать доступ» ещё раз и пришли новый код.")
    mask(token)

    a = requests.get(f"{FB}/me/assigned_instagram_accounts", timeout=40,
                     params={"fields": "id,username", "access_token": token})
    try:
        data = (a.json() or {}).get("data") or []
    except Exception:
        data = []
    if not data:
        fail("нет доступных аккаунтов Instagram.",
             "Meta не отдала ни одного аккаунта Instagram. При входе выбери свой профессиональный аккаунт Instagram и разреши доступ.")

    want = (p.get("ig_username") or "").lstrip("@").lower()
    if want:
        chosen = next((d for d in data if (d.get("username") or "").lower() == want), None)
        if not chosen:
            log(f"ник из заявки не совпал ни с одним из {len(data)} доступных аккаунтов")
            fail("ник не совпал.", f"Доступ выдан не для @{want}. Войди ещё раз и выбери аккаунт @{want}.")
    elif len(data) == 1:
        chosen = data[0]
    else:
        fail("несколько аккаунтов и нет ника из заявки.",
             "Напиши /iglogin и укажи ник Instagram, потом войди ещё раз.")

    ig_user_id = str(chosen.get("id"))
    username = chosen.get("username") or want
    mask(ig_user_id)

    s = requests.get(f"{FB}/{ig_user_id}/stories", timeout=40,
                     params={"fields": "id", "access_token": token})
    if s.status_code != 200:
        try:
            err = str((s.json().get("error") or {}).get("message", s.status_code))[:160]
        except Exception:
            err = str(s.status_code)
        log("сторис недоступны: " + err)
        fail("сторис недоступны.", "доступ выдан, но читать сторис не получилось. Напиши /iglogin ещё раз позже.")

    try:
        accounts, _ = load_accounts(os.environ.get("IG_ACCOUNTS"))
    except Exception:
        fail("IG_ACCOUNTS не читается.", "не удалось сохранить доступ. Попробуй позже.")
    tg_uid = p.get("tg_user_id") or chat_id
    same = [x for x in accounts
            if str(x.get("tg_user_id") or x.get("chat_id")) == str(tg_uid)
            or str(x.get("ig_user_id") or "") == ig_user_id]
    # Боевой режим человеку НЕ включается автоматически; при повторном входе сохраняется прежний флаг.
    entry = {"name": username, "ig_token": token, "ig_user_id": ig_user_id, "bc": p.get("bc"),
             "chat_id": chat_id, "period": int(p.get("period") or 172800), "tg_user_id": tg_uid,
             "live": any(is_live(x) for x in same)}
    accounts = [x for x in accounts if x not in same] + [entry]
    if not put_secret("IG_ACCOUNTS", dump_accounts(accounts)):
        fail("не удалось сохранить токен.", "не удалось сохранить доступ. Попробуй позже.")
    ok_q = queue_set_status(tg_uid, "done")
    log("заявка в очереди: " + ("done" if ok_q else "не обновлена"))
    tell("Instagram подключён ✅ Новые сторис из Instagram будут дублироваться в твои истории Telegram.")
    log("ok")


if __name__ == "__main__":
    main()
