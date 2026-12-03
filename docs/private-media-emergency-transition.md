# Аварийный переход MAX на приватное хранение

База кандидата — `302213a166a7684c011021f8a3f315e8581e1ca9` (Security 1.1.3, PR №289). Этот документ предназначен владельцу VPS. Изменения на сервере выполняются только после его согласования. Старый бакет остаётся закрытым. Продуктовый пилот ограничен одной синтетической открыткой для администратора.

## 1. Подготовить переход

- Зафиксировать ранее подтверждённые флаги, IAM, ACL и шесть повторных проверок. Контрольный SHA-256 политики приватного бакета — `341c807434991f14c4719c3f14a8fa4e77c84660e897ce1916974145f8afd879`. Использовать сохранённые результаты и точные субъекты из [runbook Yandex](private-media-yandex-smoke.md). При изменении policy, IAM, ключей, bucket или профиля проверить затронутую настройку заново.
- Зафиксировать в закрытой записи статусы, владельцев, сохранённые FSM, идентификаторы задач и признаки `submitting` оплаченной фотосессии, ручной мульт-открытки и двух черновиков Деда Мороза. Сверить очередь аудио, музыкальных открыток, оживления, `pending_videos`, Мультстудии и локальные файлы. Ноль `running=1` в проверенных таблицах не покрывает RAM FSM или запрос с потерянным ответом. При неизвестном исходе сохранить исходные задания и исключить повторы. БД не отражает RAM-сессии до их сохранения.
- Оставить действующие параметры Prodamus, тарифы, лимиты и приём `POST /prodamus/webhook`. Уже выданные ссылки могут быть оплачены на стороне Prodamus во время паузы. Вебхук проверит их по существующим правилам, сохранит оплату и начислит предусмотренный баланс один раз. Воркеры исполнения в паузе не запустятся. При коротком рестарте порт недоступен. Сверить оплаты за это окно с Prodamus по процедуре из [Security 1.1.3](private-media-deployment-runbook.md#7-future-update-window-и-оплаченные-заказы).
- Проверить актуальную защищённую резервную копию. При необходимости сделать свежую согласованную SQLite Backup API копию в закрытом каталоге. При обновлении сохранить БД с очередями, `.env`, локальные материалы и существующие Git-ветки. Не копировать тестовый реестр и не использовать `git clean`, `git reset --hard` или старую БД для отката.

Команды ниже рассчитаны на подтверждённую установку `/root/Bot-Max`, `botmax.service` с пользователем root и существующий `venv`. При другой топологии уточнить пути и владельца файлов перед продолжением. Следующая проверка выводит только несекретные свойства службы:

```bash
systemctl show botmax -p MainPID -p User -p WorkingDirectory
systemctl is-active botmax
cd /root/Bot-Max
git rev-parse HEAD
git diff --quiet && git diff --cached --quiet
```

Сверить HEAD с SHA базы. Пустое `User=` у системной службы означает root. Защитить созданные файлы режимами ниже. Использовать эту инструкцию по одному этапу.

Сделать закрытую сверку FSM и очередей. Команда для `/root/Bot-Max` использует существующую read-only проверку очередей и выводит только категории. Не трактовать `requires-review` как запущенную генерацию. Сохранить результат до перехода и повторить после него. Дополнительно сверить счётчики ранее выполненной проверки заказов и наличие provider ID в FSM через закрытую поддержку.

```bash
venv/bin/python -B - <<'PYCODE'
import json
from database import DATABASE_PATH
from private_media_migration import activity

try:
    wal = DATABASE_PATH.with_name(DATABASE_PATH.name + '-wal')
    shm = DATABASE_PATH.with_name(DATABASE_PATH.name + '-shm')
    if wal.exists() and not shm.exists():
        raise RuntimeError
    print(json.dumps({'queue_review': activity(DATABASE_PATH)}))
except Exception:
    print('queue_review_unavailable')
    raise SystemExit(1) from None
PYCODE
```

## 2. Запустить аварийную паузу с работающим вебхуком

`BOTMAX_EMERGENCY_HOLD=true` применяется при запуске. Детектор блокирует обычные сообщения, старые кнопки, ручные повторы и пользовательские/администраторские операции. Он пропускает существующий callback выдачи private media в штатную проверку права, а также может обработать отдельно включённый синтетический пилот. Все новые счета и оформление нового заказа блокируются и на уровне сервисного входа. На паузе не запускаются Мультстудия, Дед Мороз, аудио, музыкальные открытки, оживление, уведомления о подготовке фотосессий/мульт-открыток и промо-воркер. Обработка и сверка платежей продолжаются.

После согласования скачать ветку кандидата, ввести её подтверждённый SHA из Draft PR и провести короткое окно обновления. Команды не используют production GitHub credentials из окружения приложения. `WorkingDirectory` должен указывать на этот checkout.

```bash
cd /root/Bot-Max
read -r -p 'Подтверждённый SHA кандидата из PR: ' candidate_sha
(
  set -euo pipefail
  [[ "$candidate_sha" =~ ^[0-9a-f]{40}$ ]]
  test "$(git rev-parse HEAD)" = 302213a166a7684c011021f8a3f315e8581e1ca9
  git diff --quiet && git diff --cached --quiet || exit 1
  git fetch --no-tags origin refs/heads/fix/private-media-emergency-hold
  test "$(git rev-parse FETCH_HEAD)" = "$candidate_sha"
  git merge-base --is-ancestor HEAD "$candidate_sha"
  install -d -m 0700 /etc/botmax
  install -d -m 0755 /etc/systemd/system/botmax.service.d
  umask 077
  set -o noclobber
  test ! -e /etc/botmax/private-media-incident.env
  cat > /etc/botmax/emergency-hold.env <<'ENV'
BOTMAX_EMERGENCY_HOLD=true
BOTMAX_EMERGENCY_POSTCARD_PILOT=false
PRIVATE_MEDIA_ENABLED=false
PRIVATE_MEDIA_PRODUCTS=
PRIVATE_MEDIA_READ_ONLY=true
ENV
  cat > /etc/systemd/system/botmax.service.d/90-private-media-incident.conf <<'UNIT'
[Service]
EnvironmentFile=/etc/botmax/emergency-hold.env
EnvironmentFile=-/etc/botmax/private-media-incident.env
UNIT
  git switch --detach "$candidate_sha"
  systemctl daemon-reload
  systemctl restart botmax
  systemctl is-active botmax
)
```

Проверить `git rev-parse HEAD`, отсутствие второго polling consumer и статус локального webhook. Подставить фактический локальный порт из конфигурации, если он отличается от `8080`. Этот запрос содержит только пустой объект и ожидает `403`. При `000`, `404` или `5xx` сверить маршрут, порт, службу и время восстановления. После удобного для владельца окна проверить своё тестовое открытие меню MAX. Ожидается сообщение о паузе и ссылка поддержки.

```bash
curl -q --noproxy '*' -sS -o /dev/null -w 'webhook_http=%{http_code}\n' \
  --max-time 5 -H 'Content-Type: application/json' --data '{}' \
  http://127.0.0.1:8080/prodamus/webhook
```

Сверить суммы, статусы и idempotency по доступным учётным записям. Успешная проверка `403` проверяет только доступность endpoint и отказ неверной подписи. Реальные оплаты ради проверки не создавать. Старые ссылки и подписанные уведомления не воспроизводить вручную.

## 3. Создать новый рабочий реестр и перенести только настройки доступа

Создать отдельный каталог. Команда инициализирует новую схему 111 и её `.required` с правами `0600`. Существующий реестр, sidecar или marker блокирует инициализацию. Сохранять всё содержимое каталога после первых refs. После выбора пути не менять его при откате.

```bash
cd /root/Bot-Max
install -d -m 0700 /var/lib/botmax-private
venv/bin/python -B - <<'PY'
from pathlib import Path
from media_registry import initialize_fresh_registry
try:
    initialize_fresh_registry(Path('/var/lib/botmax-private/media.sqlite3'))
    print('private_registry_initialized')
except Exception:
    print('private_registry_initialization_stopped')
    raise SystemExit(1) from None
PY
```

Использовать существующий `private-credentials.json` с правами `0600` под root. Программа ниже принимает формат `yc` (`access_key.key_id` и `secret`), а также `access_key_id` и `secret_access_key`. При другом формате получить подтверждение структуры локально и адаптировать чтение. ID облачных субъектов взять из уже проверенной политики. Ввести один runtime и один дополнительный metadata-субъект из `Allow`, два субъекта из legacy `Deny` и ID каталога. ID админа должен совпадать с действующим `ADMIN_USER_ID`. Программа создаёт защищённый `EnvironmentFile` эксклюзивно, оставляет продукт пустым и не печатает значения.

```bash
cd /root/Bot-Max
venv/bin/python -B - <<'PY'
from getpass import getpass
import json
import os
from pathlib import Path
import re
import stat

def identity(prompt):
    value = getpass(prompt + ': ').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        raise ValueError
    return value

try:
    source = Path(getpass('Абсолютный путь private-credentials.json: ').strip())
    if not source.is_absolute():
        raise ValueError
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError
        keys = json.load(stream)
    yc_key = keys.get('access_key') or {}
    pairs = {(yc_key.get('key_id'), keys.get('secret')),
             (keys.get('access_key_id'), keys.get('secret_access_key'))}
    pairs.discard((None, None))
    if len(pairs) != 1:
        raise ValueError
    access_key, secret_key = pairs.pop()
    if not all(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_+/=.-]{1,256}', value)
               for value in (access_key, secret_key)):
        raise ValueError
    folder = identity('Yandex folder ID')
    runtime = identity('Private runtime principal')
    metadata = identity('Второй principal из metadata Allow')
    legacy1 = identity('Первый principal из legacy Deny')
    legacy2 = identity('Второй principal из legacy Deny')
    if len({folder, runtime, metadata, legacy1, legacy2}) != 5:
        raise ValueError
    admin = getpass('Действующий MAX ADMIN_USER_ID: ').strip()
    if not re.fullmatch(r'[1-9][0-9]{0,19}', admin):
        raise ValueError
    values = {
        'BOTMAX_EMERGENCY_POSTCARD_PILOT': 'false',
        'PRIVATE_MEDIA_ENABLED': 'false',
        'PRIVATE_MEDIA_PRODUCTS': '',
        'PRIVATE_MEDIA_READ_ONLY': 'true',
        'PRIVATE_MEDIA_PROFILE': 'yandex-v1',
        'PRIVATE_MEDIA_BUCKET': 'wish-bot-private-media',
        'PRIVATE_MEDIA_REGISTRY': '/var/lib/botmax-private/media.sqlite3',
        'PRIVATE_MEDIA_PILOT_USER_ID': admin,
        'PRIVATE_MEDIA_STORAGE_VERIFIED': 'false',
        'PRIVATE_MEDIA_YANDEX_CONTROLS_VERIFIED': 'true',
        'PRIVATE_MEDIA_YANDEX_FOLDER_ID': folder,
        'PRIVATE_MEDIA_RUNTIME_PRINCIPAL': runtime,
        'PRIVATE_MEDIA_PRINCIPALS': runtime + ',' + metadata,
        'PRIVATE_MEDIA_LEGACY_PRINCIPALS': legacy1 + ',' + legacy2,
        'PRIVATE_MEDIA_ACCESS_KEY_ID': access_key,
        'PRIVATE_MEDIA_SECRET_ACCESS_KEY': secret_key,
    }
    fd = os.open('/etc/botmax/private-media-incident.env', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.writelines(f'{name}={value}\n' for name, value in values.items())
        stream.flush()
        os.fsync(stream.fileno())
    print('private_environment_prepared')
except Exception:
    print('private_environment_preparation_stopped')
    raise SystemExit(1) from None
PY
```

Запуск сервиса с этим файлом без следующего этапа оставит запуск пилота заблокированным. `STORAGE_VERIFIED` — подтверждение оператора после необходимых синтетических storage/MAX smoke, а не следствие одного успешного `HEAD`. Использовать сохранённые результаты Security 1.1.3 и результат повторной проверки этого же bucket/profile/credentials. При недостаточных доказательствах согласовать отдельно только недостающий тест.

## 4. Включить один синтетический пилот для администратора

Пауза остаётся активна. Подтвердить готовность по предыдущему шагу и отдельно разрешить одну платную генерацию OpenAI. Пилот сам рисует исходное PNG без фотографии, принимает только точную команду в личном чате от настроенного администратора, использует обычный генератор открыток, приватный источник и приватный результат, и отправляет результат этому же администратору через MAX. Оплата заказа, баланс, промо и пользовательские фото в этот путь не входят. До первого запроса сохраняется marker попытки, сохраняющийся между рестартами. Тесты кандидата используют подменённый транспорт. На production команду отправляет только владелец после согласования.

Через защищённый редактор `sudoedit /etc/botmax/private-media-incident.env` выставить ровно эти значения, сохраняя остальные поля конфигурации:

```dotenv
BOTMAX_EMERGENCY_POSTCARD_PILOT=true
PRIVATE_MEDIA_ENABLED=false
PRIVATE_MEDIA_PRODUCTS=postcards
PRIVATE_MEDIA_READ_ONLY=false
PRIVATE_MEDIA_STORAGE_VERIFIED=true
```

```bash
stat -c '%a %U' /etc/botmax/private-media-incident.env
systemctl restart botmax
systemctl is-active botmax
```

Ожидаемый режим файла `600 root`. Сверить готовность вебхука как в этапе 2. После этого в личном чате **администратор** один раз вводит `/private_postcard_pilot`. Проверить вложение, кнопку скачивания и попадание результата в свой чат. Файл в S3 имеет закрытый ref, а файл до MAX передаётся по штатному авторизованному пути. При неопределённом исходе сохранить registry и marker, сверить результат существующей попытки. Маркер не удалять ради повторной генерации. После проверки закрыть запись пилота по разделу 7.

## 5. Проверить выдачу уже сохранённого legacy-результата

Оператор может проверить ранее доставленный кадр фотосессии связанного заказа. Команда проверяет оплату, сохранённый слот и владельца из БД, разрешает только штатный сгенерированный PNG из старого бакета и использует авторизованные `HEAD`/`GET` с существующими legacy-ключами. В стандартном режиме она проверяет подготовку изображения к MAX, печатает только результат, ничего не отправляет и не меняет выданные ссылки. Номер заказа вводится в SSH-терминале скрыто, без аргумента в истории. Для standalone-команды legacy-ключи читаются из штатного `.env` или защищённой среды, предоставленной оператором. Если site-specific systemd unit подаёт эти ключи только внутрь службы, предварительно подготовьте тот же защищённый источник конфигурации для команды.

```bash
cd /root/Bot-Max
venv/bin/python -B -m legacy_photo_recovery --slot 1
```

`authorized_legacy_read_ok` подтверждает авторизованное чтение и обработку выбранного файла. `legacy_photo_recovery_stopped` требует отдельной сверки доступа, MIME, сохранённого слота или текущей конфигурации. Это не перепроверка всех файлов.

Для отправки того же кадра владельцу требуется отдельное решение оператора. Подготовить закрытый каталог реестра, установить в командном окружении путь реестра и выполнить один раз:

```bash
cd /root/Bot-Max
PRIVATE_MEDIA_REGISTRY=/var/lib/botmax-private/media.sqlite3 \
  venv/bin/python -B -m legacy_photo_recovery --slot 1 --deliver
```

Запись доставки блокирует повтор при потере ответа. Инструмент не запускает polling, не читает произвольные URL, не создаёт платёж и не обновляет DB-доставку уже выданного кадра. Загрузка и отправка поддерживаются через существующий MAX-клиент с TLS. Исторический URL в старых сообщениях не становится приватной ссылкой. Отдельная миграция завершённых результатов выполняется по [регламенту исторической миграции](private-media-migration.md) и с проверкой владельца, хеша, читателей и consumer-совместимости.

## 6. Восстановить текущие заказы по сохранённому состоянию

| Сценарий | Что проверить и как продолжить |
| --- | --- |
| Оплаченная фотосессия `queued` | Сохранены исходная ссылка и выбранный стиль. В БД не найден готовый кадр для выдачи. Проверить доступность исходника через разрешённый MAX-маршрут и повторно связать с тем же заказом. Если срок исходной ссылки истёк, клиенту нужно только повторно приложить фото к этому же заказу, когда защищённый приём будет доступен. Оплату и `paid_at` сохранить. Для старого заказа с legacy policy подготовить отдельно проверенный путь сохранения/доставки приватного результата с сохранением владельца и слотов. Пилот `postcards` этого не переключает. До допуска маршрута заказ остаётся в очереди. |
| Мульт-открытка в `manual` | FSM сохранён, присутствует ссылка на старый бакет. В проверенных полях не найден сохранённый provider job ID или готовый файл. Проверить выбранный аватар, аудио, данные каждого кадра, архив версий FSM и признаки неизвестной отправки. Любой подтверждённый provider ID использовать только для чтения статуса/результата. При отсутствии сохранившегося ID сверить историю провайдера по закрытому каналу. После подтверждения владельца можно вернуть имеющийся результат или перенести разрешённые материалы в private; продолжение работы с HeyGen/PiAPI/Kling приостановлено до проверки соответствующего маршрута и отдельного решения по заказу. Менять `manual` на `paid` SQL-командой для запуска генерации не требуется. |
| Два Деда Мороза в `input` | Сохранить входной этап и привязку к оплате, если она есть. `input` сам по себе не означает отправку провайдеру. Возобновить приём/озвучку/рендер после допуска полной цепочки и сверки состояния. Не подавать повторно сохранённые ID или ключи idempotency. |
| Неоплаченные счета, созданные ранее | Сохранить. Приём подписанного `success` продолжает штатный webhook. Обработать пропущенные уведомления через сверку, сохраняя исходный payment ID и суммы. |

Уточнить наличие `running`, `submitting`, `lease_until`, `provider_id`/`task_id`/`job_id` и локальных результатов до и после окна. Точность восстановления RAM-only действий проверяет оператор. Синтетический тест перехода не доказывает, что сохранилась каждая память процесса. Сторонние команды оплаченной генерации и повторного запуска в окно паузы не применять.

Обычный OpenAI Images путь отправляет байты, TTAPI/Suno принимает текст, а SpeechKit/ElevenLabs — текст озвучки. Это не заменяет проверку основания передачи пользовательских материалов. URL-only HeyGen и PiAPI/Kling остаются закрыты для private input по [матрице провайдеров](private-media-storage.md#матрица-официальной-документации-провайдеров). Временно открывать старый бакет или увеличивать TTL для обхода ограничений не требуется. Для следующих продуктов использовать отдельный согласованный этап, включая проверку исторических ссылок, старых jobs, назначения получателя и повторной выдачи.

## 7. Остановить пилот с сохранением читателя и вебхука

В том же защищённом `/etc/botmax/private-media-incident.env` вернуть следующие значения. Не удалять файл среды, S3-ключи, verified policy/profile, runtime principals, реестр, `.required`, SQLite sidecars или маркеры попыток. Сохранить `BOTMAX_EMERGENCY_HOLD=true`.

```dotenv
BOTMAX_EMERGENCY_POSTCARD_PILOT=false
PRIVATE_MEDIA_ENABLED=false
PRIVATE_MEDIA_PRODUCTS=
PRIVATE_MEDIA_READ_ONLY=true
```

```bash
systemctl restart botmax
systemctl is-active botmax
```

Ожидается доступ к сохранённому приватному вложению через кнопку и штатный доступ владельца; новые заказы и генерации по-прежнему приостановлены. Вебхук проверяется как на этапе 2. Этот режим на текущем кандидате — основной reader-compatible rollback. Возврат к одному лишь SHA `302213a` вернёт старый читатель v111, но уберёт emergency hold и может запустить legacy обработчики. Применять кодовый откат только после отдельного решения с проверенной эквивалентной паузой. Старую БД не восстанавливать поверх новых оплат и объектов. Сохранить согласованную резервную копию реестра, `.required`, sidecars и бизнес-БД по [Security 1.1.3](private-media-deployment-runbook.md#8-проверяемый-reader-compatible-rollback).
