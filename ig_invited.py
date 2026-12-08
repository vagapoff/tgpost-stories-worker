"""Заявки, отмеченные invited извне: правим сообщение Рустама («добавлено ✅») и пишем человеку.
Запускается при каждом изменении ветки ig-requests и раз в 15 минут вместе с ig-sync (подстраховка)."""
import base64, json, os, sys, time
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ig_common import decrypt_obj, encrypt_obj, log  # noqa: E402

REPO = "vagapoff/tgpost-stories-worker"
OWNER_CHAT = 140029
META_ROLES_URL = "https://developers.facebook.com/apps/29249064091386813/roles/roles/"
INVITED_TEXT = (
    "Тебя добавили в тестировщики Instagram ✅\n\n"
    "Прими приглашение: Instagram → Настройки → «Приложения и сайты» → «Приглашения тестировщика» → «Принять».\n"
    "Чтобы Instagram не мучил проверками: сначала зайди на instagram.com в Safari/Chrome под своим аккаунтом, потом нажми кнопку ниже и в окне через «⋯» выбери «Открыть в Safari»/«Открыть в браузере». Можно войти и через Facebook.\n"
    "Потом нажми «Подключить Instagram» и войди."
)


def gh():
    pat = os.environ.get("GH_SECRETS_PAT") or os.environ.get("GITHUB_TOKEN")
    return {"Authorization": f"Bearer {pat}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


def tg(method, **params):
    tok = os.environ.get("TG_BOT_TOKEN")
    try:
        return requests.post(f"https://api.telegram.org/bot{tok}/{method}", json=params, timeout=30).json()
    except Exception:
        return {"ok": False}


def load():
    url = f"https://api.github.com/repos/{REPO}/contents/requests.json"
    r = requests.get(url, headers=gh(), params={"ref": "ig-requests"}, timeout=30)
    if r.status_code != 200:
        return None, None
    j = r.json()
    obj = json.loads(base64.b64decode(j["content"]).decode("utf-8"))
    q = decrypt_obj(obj) if isinstance(obj, dict) and obj.get("enc") == "aes-256-gcm" else obj
    return q, j["sha"]


def save(q, sha):
    url = f"https://api.github.com/repos/{REPO}/contents/requests.json"
    env = encrypt_obj(q)
    w = requests.put(url, headers=gh(), timeout=30, json={
        "message": "ig-requests: обновление очереди", "branch": "ig-requests", "sha": sha,
        "content": base64.b64encode((json.dumps(env, indent=1) + "\n").encode()).decode()})
    return w.status_code


def main():
    q, sha = load()
    if not q:
        log("очередь не прочиталась")
        return
    todo = [x for x in q.get("requests") or [] if x.get("status") == "invited" and not x.get("invited_notified")]
    if not todo:
        log("новых отметок invited нет")
        return
    for x in todo:
        nick = x.get("ig_username")
        if x.get("owner_msg_id"):
            tg("editMessageText", chat_id=OWNER_CHAT, message_id=x["owner_msg_id"],
               text=f"Новая заявка: @{nick} — добавлено ✅",
               reply_markup={"inline_keyboard": [[{"text": "Добавить в Meta", "url": META_ROLES_URL}]]})
        tg("sendMessage", chat_id=x.get("chat_id") or x.get("tg_user_id"), text=INVITED_TEXT,
           reply_markup={"inline_keyboard": [[{"text": "Подключить Instagram", "callback_data": "igc"}]]})
        x["invited_notified"] = True
        log("отметка invited обработана")
    q["updated_at"] = int(time.time())
    log(f"очередь записана: {save(q, sha)}")


if __name__ == "__main__":
    main()
