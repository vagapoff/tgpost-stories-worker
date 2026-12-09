"""Общее для ig_sync.py и ig_oauth.py: лог с маскированием, секреты репозитория, шифрование списка аккаунтов.

Репозиторий публичный: в логи ничего секретного не печатаем, значения маскируются (::add-mask::).
IG_ACCOUNTS хранится в секрете Actions либо открытым JSON (старый вид), либо конвертом AES-256-GCM
(тот же ключ IG_QUEUE_KEY и тот же формат, что у очереди заявок): {"enc":"aes-256-gcm","iv":...,"data":...}.
"""
import hashlib, json, os, re
from base64 import b64decode, b64encode

import requests

REPO = os.environ.get("GITHUB_REPOSITORY", "vagapoff/tgpost-stories-worker")
OWNER_ACCOUNT = "vagapoff.ai"  # аккаунт Рустама: боевой режим по умолчанию, если в записи нет поля live


def log(m):
    print(m, flush=True)


def mask(v):
    if v not in (None, ""):
        print(f"::add-mask::{v}", flush=True)


def clean(text, limit=160):
    """Для логов: без ссылок и токенов."""
    t = re.sub(r"https?://\S+", "<url>", str(text))
    t = re.sub(r"(access_token|client_secret|code)=[^&\s]+", r"\1=***", t)
    t = re.sub(r"EA[AG][A-Za-z0-9]{20,}", "***", t)
    return t[:limit]


def _key():
    k = os.environ.get("IG_QUEUE_KEY", "").strip()
    return b64decode(k) if k else None


def encrypt_obj(obj):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = _key()
    if not key:
        raise ValueError("no IG_QUEUE_KEY")
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(obj, ensure_ascii=False).encode("utf-8"), None)
    return {"enc": "aes-256-gcm", "iv": b64encode(iv).decode(), "data": b64encode(ct).decode()}


def decrypt_obj(env):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = _key()
    if not key:
        raise ValueError("no IG_QUEUE_KEY")
    pt = AESGCM(key).decrypt(b64decode(env["iv"]), b64decode(env["data"]), None)
    return json.loads(pt.decode("utf-8"))


def load_accounts(raw):
    """-> (список аккаунтов, был_ли_открытым_JSON)."""
    raw = (raw or "").strip()
    if not raw:
        return [], False
    j = json.loads(raw)
    if isinstance(j, dict) and j.get("enc") == "aes-256-gcm":
        return decrypt_obj(j), False
    if not isinstance(j, list):
        raise ValueError("IG_ACCOUNTS: ожидался список")
    return j, True


def dump_accounts(accounts):
    """Шифрованный конверт, если есть ключ; иначе открытый JSON."""
    if _key():
        return json.dumps(encrypt_obj(accounts), separators=(",", ":"))
    return json.dumps(accounts, ensure_ascii=False)


def is_live(acc):
    """Боевой режим по флагу на человека. Нет поля live — включён только у аккаунта Рустама."""
    if "live" in acc:
        return acc.get("live") is True
    return acc.get("name") == OWNER_ACCOUNT


def state_key(acc):
    """Ключ в state/seen.json (ветка ig-state публичная): у Рустама прежний, у остальных хеш без ника."""
    if acc.get("name") == OWNER_ACCOUNT:
        return OWNER_ACCOUNT
    basis = str(acc.get("ig_user_id") or acc.get("tg_user_id") or acc.get("chat_id") or acc.get("name"))
    return "u" + hashlib.sha256(basis.encode()).hexdigest()[:10]


def load_prefs(path="state/requests.json"):
    """Настройки людей из шифрованной очереди (ветка ig-requests): {tg_user_id: запись}. Нет файла/ключа — пусто."""
    try:
        obj = json.load(open(path))
        q = decrypt_obj(obj) if isinstance(obj, dict) and obj.get("enc") == "aes-256-gcm" else obj
        return {str(x.get("tg_user_id")): x for x in (q.get("requests") or []) if x.get("tg_user_id") is not None}
    except Exception:
        return {}


def user_prefs(acc, prefs):
    """-> (перепост сторис, перепост рилсов, unix-время включения рилсов).
    Сторис: по умолчанию вкл. Рилсы: по умолчанию ВЫКЛ у всех. Настройка из бота (очередь) важнее поля записи аккаунта."""
    p = prefs.get(str(acc.get("tg_user_id") or acc.get("chat_id")), {})
    stories = p["stories_on"] if "stories_on" in p else acc.get("stories", True)
    reels = p["reels_on"] if "reels_on" in p else acc.get("reels", False)
    at = int(p.get("reels_on_at") or acc.get("reels_on_at") or 0)
    return bool(stories), bool(reels), at


def put_secret(name, value):
    """Обновить секрет Actions через GitHub API (нужен GH_SECRETS_PAT: Secrets RW)."""
    from nacl import encoding, public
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


def link_answers(acc, prefs):
    """Ответы человека на вопрос про ссылку в сторис: {ask_id: {"a": "y"|"n", "url"?, "uid", "at"}} (пишет бот, ветка ig-requests)."""
    p = prefs.get(str(acc.get("tg_user_id") or acc.get("chat_id")), {})
    a = p.get("link_answers")
    return a if isinstance(a, dict) else {}


def can_encrypt():
    return _key() is not None


def reaction_answers(acc, prefs):
    """Ответы человека на вопрос про реакцию: {ask_id: {"a": "y"|"n", "uid", "at"}} (пишет бот, ветка ig-requests)."""
    p = prefs.get(str(acc.get("tg_user_id") or acc.get("chat_id")), {})
    a = p.get("reaction_answers")
    return a if isinstance(a, dict) else {}
