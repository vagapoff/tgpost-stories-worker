#!/usr/bin/env python3
"""Обмен кода Business Login for Instagram на долгий токен (60 дней) и сохранение в IG_ACCOUNTS.

Запуск: repository_dispatch type=ig_oauth, client_payload {code, state, chat_id, bc, period}.
Нужны секреты: IG_APP_ID, IG_APP_SECRET, IG_REDIRECT_URI, GH_SECRETS_PAT (Secrets RW), TG_BOT_TOKEN.
Сам код и токены маскируются в логах.
"""
import json, os, sys
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ig_sync import put_secret, mask, log  # noqa: E402
from story_lib import TG  # noqa: E402

ev = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
p = ev.get("client_payload") or {}
code = (p.get("code") or "").strip().removesuffix("#_")
for k in ("code", "bc", "chat_id"):
    mask(p.get(k))
tg = TG(os.environ.get("TG_BOT_TOKEN", ""))
chat_id = p.get("chat_id")


def tell(text):
    if chat_id and tg.token:
        tg.call("sendMessage", {"chat_id": chat_id, "text": text})


def fail(msg):
    log("FAIL " + msg)
    tell("Не получилось подключить Instagram: " + msg)
    sys.exit(1)


app_id = os.environ.get("IG_APP_ID", "")
secret = os.environ.get("IG_APP_SECRET", "")
redirect = os.environ.get("IG_REDIRECT_URI", "")
if not (app_id and secret and redirect):
    fail("приложение Meta ещё не настроено.")
if not code:
    fail("код пустой.")

r = requests.post("https://api.instagram.com/oauth/access_token", timeout=40, data={
    "client_id": app_id, "client_secret": secret, "grant_type": "authorization_code",
    "redirect_uri": redirect, "code": code})
j = r.json() if r.content else {}
short = j.get("access_token") or ((j.get("data") or [{}])[0].get("access_token"))
if not short:
    fail("Instagram не принял код (возможно, он устарел). Нажми «Подключить Instagram» ещё раз.")
mask(short)

r = requests.get("https://graph.instagram.com/access_token", timeout=40, params={
    "grant_type": "ig_exchange_token", "client_secret": secret, "access_token": short})
j = r.json() if r.content else {}
long_tok = j.get("access_token")
if not long_tok:
    fail("не удалось получить долгий токен.")
mask(long_tok)

me = requests.get("https://graph.instagram.com/me", timeout=40,
                  params={"fields": "user_id,username,account_type", "access_token": long_tok}).json()
me = (me.get("data") or [me])[0] if isinstance(me.get("data"), list) else me
username = me.get("username")
log(f"подключён аккаунт типа {me.get('account_type')}")

accounts = json.loads(os.environ.get("IG_ACCOUNTS") or "[]")
entry = {"name": username or str(chat_id), "ig_token": long_tok, "bc": p.get("bc"),
         "chat_id": chat_id, "period": int(p.get("period") or 172800), "tg_user_id": p.get("tg_user_id")}
accounts = [a for a in accounts if str(a.get("chat_id")) != str(chat_id)] + [entry]
if not put_secret("IG_ACCOUNTS", json.dumps(accounts, ensure_ascii=False)):
    fail("не удалось сохранить токен.")
tell("Instagram подключён ✅ Новые сторис из Instagram будут дублироваться в твои истории Telegram.")
log("ok")
