# tgpost-stories-worker

Воркер сервиса @tgp0st_bot: рилс Instagram или видеофайл → история Telegram.

Бот (Telegram Serverless) присылает событие `repository_dispatch` типа `story` с полями
`chat_id`, `bc` (business_connection_id), `url` или `file_id`, `period`, `dry`.
Воркер скачивает ролик (yt-dlp, запасные способы), перекодирует его в 720×1280 H.265 (hvc1),
30 к/с, ключевой кадр каждую секунду, до 60 с и до 30 МБ, и вызывает `postStory`.

Секрет репозитория: `TG_BOT_TOKEN` — токен бота. Без него воркер работает только в тестовом режиме.
Запуск вручную (Actions → story → Run workflow) — всегда тест без публикации, результат в артефакте.
Значения из события маскируются в логах: репозиторий публичный.

## Фото

Кроме видео бот принимает фото (и фото-документ). Фото для истории: JPEG 1080×1920, до 10 МБ.
Файл, присланный боту, скачивается через `getFile` — Bot API отдаёт файлы только до 20 МБ.

## Автодубль сторис Instagram → истории Telegram (`ig_sync.py`, workflow `ig-sync`)

Запуск: `repository_dispatch` типа `ig_sync` или `workflow_dispatch` (ручной). Будит внешний cron каждые 15 минут
(cron-job.org); встроенного `schedule` нет. `concurrency: ig-sync` — параллельные запуски идут по очереди, повторы
(например, два будильника) дублей не дают: дедуп по id сторис в `state/seen.json` (ветка `ig-state`).

Аккаунты — секрет `IG_ACCOUNTS`: шифрованный конверт AES-256-GCM (ключ — секрет `IG_QUEUE_KEY`, тот же формат, что у
очереди заявок) либо открытый JSON-список (воркер сам переведёт его в шифрованный вид). Запись: `name`, `ig_token`
(SUAT `EAG…`, бессрочный), `ig_user_id`, `bc`, `chat_id`, `period`, `live`.
За один запуск обходятся все аккаунты; сбой одного не мешает остальным; общий лимит времени 9 минут.

Боевой режим (публикация) — флаг `IG_SYNC_LIVE=1` и `live: true` у записи (нет поля `live` — включён только у
аккаунта Рустама). Новым людям `live` выставляется `false`; включается вручную. У аккаунтов без `live` воркер лишь
проверяет доступ к Instagram. Первый боевой запуск человека только запоминает текущие сторис.
Новые сторис перекодируются (720×1280 H.265, ключевой кадр раз в секунду, до 60 с и 30 МБ) и выкладываются в истории Telegram.
Если API не отдал `media_url` (музыка с авторскими правами), файл берётся запасным способом: yt-dlp по shortcode;
человеку пишем, только если не вышло и это.

Репозиторий публичный: в логах только метки (`vagapoff.ai`, `acc2`…), токены, id, chat_id, ники других людей и ссылки не
печатаются и маскируются; в `state/seen.json` ключи людей — хеш. Секреты: `IG_ACCOUNTS`, `IG_QUEUE_KEY`, `TG_BOT_TOKEN`,
`GH_SECRETS_PAT` (Secrets RW, чтобы записывать `IG_ACCOUNTS`), `IG_SYNC_LIVE`.
Ограничение Instagram (с 30.07.2026): `media_url` не отдаётся для видео с защищённой музыкой.

## Подключение Instagram других людей (`/iglogin` в боте, `ig_oauth.py`)

Поток: **Facebook Login for Business с `config_id`** (Instagram API with Unified Login). Ссылка входа:
`https://www.facebook.com/dialog/oauth?client_id=<APP_ID>&config_id=<CONFIG_ID>&redirect_uri=<REDIRECT>&response_type=code`.
После входа Meta возвращает на страницу `docs/ig-connect/` код, страница показывает его как `igcode:…`,
человек присылает его боту, бот шлёт `repository_dispatch` типа `ig_oauth`.
Воркер меняет код на SUAT (`GET graph.facebook.com/v21.0/oauth/access_token`, нужен `IG_APP_SECRET`),
берёт id аккаунтов Instagram через `GET /me/assigned_instagram_accounts`, сверяет ник с заявкой,
проверяет чтение сторис и добавляет запись (`ig_token`, `ig_user_id`, `bc`, `chat_id`) в `IG_ACCOUNTS`
(нужен `GH_SECRETS_PAT`). Старый обмен через `api.instagram.com` / `graph.instagram.com` убран.

Очередь заявок: ветка `ig-requests`, файл `requests.json`. Запись:
`{ig_username, chat_id, tg_user_id, tg_username, status: new|invited|done, created_at, updated_at}`.
Бот добавляет заявку со статусом `new`; тот, кто добавляет тестировщика в Meta, ставит `invited`;
`ig_oauth` после успешного подключения ставит `done`.

## Перепост рилсов и настройки людей

- Настройки каждого человека (`stories_on`, `reels_on`, `reels_on_at`) лежат в шифрованной очереди (ветка `ig-requests`), их ставят кнопками в боте. Воркер только читает их.
- Сторис: по умолчанию включён. Рилсы: по умолчанию выключен у всех.
- Рилсы берутся из Graph API (`media_product_type = REELS`). Публикуются только рилсы, вышедшие после включения перепоста.
- Пробные рилсы API отдельно не отдаёт. Пропускаем рилсы с `is_shared_to_feed = false` (пробные и опубликованные без показа в ленте).
- Видео длиннее минуты обрезается до первых 59 с, человеку об этом пишем.
