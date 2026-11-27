# TheReelSmart

Сервис для узбекского рынка: одно длинное видео превращается в готовые Reels. Клиент загружает файл или даёт ссылку на Google Drive и пишет, что ему нужно. Сервис распознаёт речь, AI выбирает лучшие моменты, режет их в 9:16, добавляет заголовок и субтитры с подсветкой слов на узбекском или русском, пишет подпись с хэштегами и публикует в Instagram.

## Как устроено

| Часть | Что делает |
|---|---|
| `app.py` | Сайт на Flask: лендинг, регистрация, кабинет, загрузка, клипы, тарифы, Instagram, админка |
| `worker.py` | Очередь: скачивание → расшифровка → выбор моментов → монтаж; публикация постов по расписанию |
| `pipeline/transcribe.py` | Whisper через Groq (дёшево и быстро) или OpenAI, таймкоды каждого слова |
| `pipeline/ai.py` | Claude выбирает моменты под запрос клиента, пишет заголовки, подписи, хэштеги, переводит субтитры |
| `pipeline/render.py` | ffmpeg: 9:16 («кадр целиком» с размытым фоном или кроп), ASS-субтитры, подсветка текущего слова |
| `pipeline/instagram.py` | Instagram Login, публикация Reels (контейнер → обработка → публикация) |
| `payments.py` | Payme (Merchant API) и Click (SHOP API), начисление минут |
| `storage.py` | Файлы в бакете Railway (S3) или в локальной папке |

Тарифы по умолчанию: при регистрации 10 минут бесплатно, «Старт» 99 000 сум за 60 минут, «Про» 199 000 сум за 150 минут. Срок 30 дней, остаток минут не сгорает. Минута — это минута исходного видео. Если обработка не удалась, минуты возвращаются автоматически.

## Запуск на Railway

1. Создай проект и добавь в него **PostgreSQL** и **Bucket** (хранилище файлов).
2. Добавь сервис из этого репозитория и назови его `web`. Railway соберёт его по `Dockerfile` (внутри ffmpeg и шрифты).
3. Добавь второй сервис из того же репозитория и назови его `worker`. Задай ему переменную `SERVICE_ROLE=worker`.
4. Обоим сервисам задай переменные из таблицы ниже. Удобнее всего сделать их общими (Shared Variables).
5. Для `web` включи публичный домен и пропиши его в `BASE_URL`.

| Переменная | Значение |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` |
| `BUCKET_ENDPOINT`, `BUCKET_NAME`, `BUCKET_ACCESS_KEY_ID`, `BUCKET_SECRET_ACCESS_KEY`, `BUCKET_REGION` | ссылки на переменные бакета, `${{Bucket.…}}` |
| `SECRET_KEY` | длинная случайная строка |
| `BASE_URL` | `https://твой-домен` |
| `ADMIN_EMAILS` | твой email (админка по адресу `/admin`) |
| `GROQ_API_KEY` | ключ с console.groq.com: расшифровка речи |
| `ANTHROPIC_API_KEY` | ключ Claude: выбор моментов и подписи |
| `SUPPORT_TELEGRAM` | `@твой_юзернейм` для поддержки |
| `PAYME_MERCHANT_ID`, `PAYME_KEY` | из кабинета Payme Business. `PAYME_TEST=1` для тестовой кассы |
| `CLICK_SERVICE_ID`, `CLICK_MERCHANT_ID`, `CLICK_SECRET_KEY` | из кабинета merchant.click.uz |
| `IG_APP_ID`, `IG_APP_SECRET` | из приложения Meta (см. ниже) |

Если бакет не принимает загрузку прямо из браузера, разреши в нём CORS для `PUT` с твоего домена. Без бакета файлы хранятся в локальной папке: так можно только для разработки, на Railway такие файлы пропадут при перезапуске.

## Оплата

- **Payme:** в кабинете кассы укажи адрес `https://твой-домен/pay/payme` и поле счёта `order_id` (тип: строка/число).
- **Click:** в кабинете сервиса укажи Prepare URL `https://твой-домен/pay/click/prepare` и Complete URL `https://твой-домен/pay/click/complete`.

Пока договоров с Payme и Click нет, тариф можно выдавать вручную в админке: кнопка «Выдать тариф».

## Instagram

1. На developers.facebook.com создай приложение и добавь продукт **Instagram** (вариант «API setup with Instagram login»).
2. В настройках Instagram Login добавь Redirect URL `https://твой-домен/instagram/callback`.
3. Разрешения: `instagram_business_basic` и `instagram_business_content_publish`.
4. Пока приложение в режиме разработки, публикация работает для аккаунтов, добавленных в роли приложения (твой и тестовые).
5. Чтобы подключались клиенты, нужны **Business Verification** (подходит ИП) и **App Review** на Advanced Access для `instagram_business_content_publish`. Проверка может занять несколько недель. Пока она идёт, клиенты скачивают клипы и публикуют их сами.

Подключить можно только аккаунты Business или Creator.

## YouTube

По умолчанию выключен: YouTube блокирует скачивание с серверов дата-центров. Чтобы включить, нужен «домашний» (residential) прокси: `YOUTUBE_ENABLED=1` и `YTDLP_PROXY=http://user:pass@host:port`.

## Локально

```bash
pip install -r requirements.txt
# нужен ffmpeg с libass и шрифт Montserrat
python app.py          # сайт на http://localhost:5000
python worker.py       # воркер в соседнем окне
python -I tests/test_e2e.py   # тесты (нужен PostgreSQL, см. TEST_DATABASE_URL)
```
