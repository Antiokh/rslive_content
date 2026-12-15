# RSLive Heritage Geocoder v2 — восстановленная версия

Восстановлена 15.12.2026 по действующей схеме Supabase и журналу [Issue #526](https://github.com/Antiokh/rslive_content/issues/526), в частности [описанию v2](https://github.com/Antiokh/rslive_content/issues/526#issuecomment-7730623934). Это новая реализация согласованного контракта, не побайтовая копия потерянного исходника. Не запускайте старый воркер одновременно: точное имя его advisory lock неизвестно.

## Что делает

- При каждом запуске пополняет существующую очередь для missing/research/nonpublic, не дублируя place_id; обновляет только неиспользованные snapshots. Обработанные устаревшие snapshots пропускает, не сбрасывает результаты.
- Работает с `public.data_russian_heritage_geocode_queue` и `public.data_russian_heritage_geocode_usage`; основной реестр читает, но не меняет. Не меняет схему, RLS, assessment, review_status или публикацию. Не запускает миграции и не трогает cron очистки.
- Для каждого провайдера отдельный размер клиентской пачки (число объектов), пауза между запросами, пауза между пачками, количество пачек за запуск, лимит запросов за запуск и за сутки UTC. Пачки выполняются round-robin одним процессом, **не параллельными HTTP-запросами**; длинная пачка одного провайдера временно задерживает остальные. Пауза между пачками действует внутри запуска, внешний timer задаёт паузу между запусками. Пауза между HTTP-запросами учитывает сохранённый `last_request_at` даже после рестарта. RGZ не расходует API-бюджет, для него run cap — число локальных поисков.
- `*_RUN_CAP`/`*_DAILY_CAP` — реальные HTTP-вызовы, не объекты; до MAX_QUERIES_PER_PLACE (по умолчанию 4) разных запросов на объект. Запросы формируются из существующих queries, адреса и названий на разных языках, с удалением повторов. Уникальные запросы повторно используются в рамках текущего запуска с исходным TTL, включая пустые ответы; между запусками частичные ответы конкретного объекта сохраняются.
- Счётчик резервируется атомарно до HTTP-вызова, поэтому авария может привести к консервативному завышению счётчика, но не к неучтённому запросу. Это локальный бюджет данного воркера, не полный счётчик аккаунта провайдера.
- Session advisory lock на один запуск; атомарный claim одной строки FOR UPDATE SKIP LOCKED; аренда 1 час, UUID, heartbeat перед запросом/после ответа, optimistic updated_at, проверка свежести карточки. Нормальное завершение снимает собственную аренду, при kill -9 она истекает через час. Не удерживает транзакцию во время HTTP.
- Ответ каждого завершённого запроса сохраняется сразу. При исчерпании лимита сохраняет частичный прогресс и продолжает со следующего запроса в новом запуске. При 429 учитывает Retry-After; при проблемах авторизации/сети временно прекращает работу этого провайдера, не блокируя остальные. Cooldown сохраняется в queue; при обнаружении старого нераспознанного формата raw остановит соответствующую обработку с failed, не сотрёт данные. `*_attempts` — попытки обработки объекта (успех или ошибка), а не счётчик HTTP-вызовов.
- RGZ — уже предоставленный SQLite `rgz_geocoder.sqlite` из `rgz_geocoder.zip`; поиск по точному адресу с нормализацией кириллицы/латиницы, учётом населённого пункта, муниципалитета, номера/литеры, сохранением всех совпадений и established. Не строит индекс заново, не делает нечёткий поиск. Если адрес не формализован как улица + номер, RGZ выдаёт пустой результат с note; это не утверждение об отсутствии адреса в реестре. Кандидаты с established=0 остаются в raw для оценки. Адресная точка не является доказательством исторической идентичности.

## Первоначальная установка (Linux, Python 3.10+)

Распакуйте этот архив и `rgz_geocoder.zip` в один каталог (SQLite должен лежать рядом с Python-файлом либо укажите абсолютный путь RGZ_DB). Не требуется архив оригинального GPKG. Для интерактивного первого запуска:

```bash
cd /path/to/geocoder
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
# Отредактируйте .env локально.
.venv/bin/python geocode_worker.py --check
.venv/bin/python geocode_worker.py --only rgz
```

`DATABASE_URL` берётся из Supabase Dashboard → Connect для project ref `uxrlparxzmihnilktspp`: direct (если доступен IPv6) или Session pooler (порт 5432), не Transaction pooler (6543). Требуется роль с SELECT по основному реестру и SELECT/INSERT/UPDATE по очереди и usage. Используйте уже разрешённую серверную роль, не меняйте RLS/права без отдельного согласования. TLS как минимум `sslmode=require`; предпочтительно `verify-full` с подходящим корневым сертификатом. URL-encode пароль в URI. Не передавайте ключи и пароль в чате или Issue.

`--check` читает статистику БД и проверяет доступность SQLite, не пишет в БД и не отправляет HTTP. Это не тест прав на запись. `.env.example` включает только RGZ, 10 объектов за запуск. После первого запуска убедитесь через `status.sql` или MCP, что RGZ status/response заполнены, review_status pending, аренды сняты, основной реестр не изменён воркером. Увеличьте RGZ_CHUNK_SIZE/RGZ_RUN_CAP при необходимости. Для отдельной диагностики можно указать `--only geoapify` и т.д. (провайдер должен быть включён).

## Настройка внешних провайдеров

Включайте соответствующий `*_ENABLED=true`, заполните ключ и установите `*_TERMS_CONFIRMED=true` только после проверки применимых разрешений. У Nominatim нужен разрешённый HTTPS endpoint `/search`, `NOMINATIM_AUTHORIZED_ENDPOINT=true` и идентифицируемый `GEOCODER_USER_AGENT`. Публичный nominatim.openstreetmap.org заблокирован для расписания. Radar оставлен выключенным до подтверждения применимых условий создания базы объектов. Никаких реальных ключей в архиве нет. Примерные локальные бюджеты в конфиге — настройки, не подтверждённые лимиты тарифов.

| Provider | Chunk objects | Request delay s | Chunk delay s | Max chunks | Run cap | Daily cap | Raw TTL h |
|---|---:|---:|---:|---:|---:|---:|---:|
| RGZ (first run) | 10 | 0 | 0 | 1 | 10 | — | 720 |
| Geoapify | 20 | 1 | 20 | 4 | 200 | 500 | 720 |
| LocationIQ | 20 | 1 | 20 | 4 | 200 | 500 | 24 |
| Nominatim | 10 | 2 | 30 | 3 | 90 | 200 | 720 |
| Radar | 10 | 1 | 30 | 3 | 90 | 200 | 168 |

При настройке тарифов учитывайте также запросы других приложений. Raw TTL ограничен 36h у LocationIQ и 696h у Radar, у остальных 720h; указанные максимумы — прежний проектный контракт, а не гарантия разрешённого хранения. При необходимости ставьте меньшие значения. Очистку делает существующая `heritage_geocode_purge_raw()`, используя `expires_at`/`fetched_at` каждого элемента. Не храните сырые ответы в дополнительных логах/assessment. Не используйте Radar/другие данные для собственной POI-базы без соответствующих прав.

## Расписание systemd (пример для Linux)

После успешного ручного теста разместите файлы и SQLite в `/opt/rslive-geocoder` (папка и код доступны на чтение сервисному пользователю, root владеет кодом), создайте venv **в этом каталоге**, установите зависимости. Создайте сервисного пользователя при его отсутствии (`sudo useradd --system --no-create-home --shell /usr/sbin/nologin rslive-geocoder`, путь nologin может зависеть от ОС). Установите `/etc/rslive-geocoder.env` из настроенного .env с владельцем root и правами 600, используйте абсолютный RGZ_DB. При systemd env-файл читает менеджер, не сам сервисный пользователь. Не оставляйте копий секретов в /opt.

```bash
sudo install -m 644 heritage-geocoder.service heritage-geocoder.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start heritage-geocoder.service
sudo journalctl -u heritage-geocoder.service -n 100 --no-pager
sudo systemctl enable --now heritage-geocoder.timer
systemctl list-timers heritage-geocoder.timer
```

Сервис oneshot; timer запускает каждые 5 мин после завершения (первый запуск после boot — 2 мин). `MAX_RUN_SECONDS=240` — мягкий предел: уже выполняющийся запрос и операции БД могут выйти за него. `TimeoutStartSec=10min` — жёсткий предел для сервиса; при увеличении MAX_RUN_SECONDS скорректировать его. Остановка: `sudo systemctl disable --now heritage-geocoder.timer`; если необходимо остановить текущий запуск — `sudo systemctl stop heritage-geocoder.service` (аренда при принудительной остановке может остаться до истечения).

## Формат raw

Каждый `*_response` — JSONB-массив записей вида `{provider, query, fetched_at, expires_at, candidates, response, note?}`. `candidates` — массив вариантов провайдера, `response` — ответ (без credential-полей). `done` — хотя бы один кандидат, `empty` — все запросы выполнены без кандидатов, `retry` — временная ошибка, `failed` — исчерпаны попытки или нужна ручная оценка. RGZ результаты сохраняют original IDs, координаты, административные названия, номер дома, участок, established. Редактор должен проверять источник и историческую идентичность; raw не означает принятую координату. Воркер никогда не переводит очередь в reviewed.

## Проверки

```bash
TEST_RGZ_DB=/path/to/rgz_geocoder.sqlite python -m unittest -v
```

25 тестов пройдены при восстановлении (19 логических/моковых, 6 на реальном RGZ). Синтаксис Python проверен, пять основных SQL-операций проверены через EXPLAIN на действующей БД без исполнения. Реальная psycopg-сессия и реальные HTTP-вызовы не тестировались: в среде подготовки нет psycopg и серверных credentials. Установка зависимостей, systemd и первый integration smoke test выполняются на сервере владельца. SQL миграции в архив не включены: уже применены. Никаких новых таблиц.

Документация: [Supabase connect](https://supabase.com/docs/guides/database/connecting-to-postgres), [Geoapify](https://apidocs.geoapify.com/docs/geocoding/forward-geocoding/), [LocationIQ](https://docs.locationiq.com/reference/search), [Radar](https://docs.radar.com/api), [Nominatim policy](https://operations.osmfoundation.org/policies/nominatim/), [RGZ](https://data.gov.rs/sr/datasets/adresni-registar/).
