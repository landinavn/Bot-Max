# MAX API2 и проверка транспорта на VPS

База кандидата `862806d7ed8d157b11e13968848f629b6c246d8c`. MAX требует `platform-api2.max.ru` с 19 июля 2026 года. SDK maxapi 1.2.3 уже задаёт этот домен по умолчанию. Bot-Max переопределял его старым адресом через `set_api_url`. Меняем общий адрес клиента для `/me`, `/subscriptions`, `/updates`, отправки, ответов на callback и получения адресов загрузки. Загрузка использует HTTPS URL из ответа MAX и проходит через тот же TLS-коннектор. Фоновые обработчики используют общий экземпляр `Bot`. Отдельные клиенты выдачи изображений и операторской доставки создаются той же фабрикой. Публичный `max.ru` для перехода в бот сохранился. [Официальный changelog MAX](https://dev.max.ru/docs-api/changelog-api/)

Проверка TLS и hostname обязательна. Если актуальной системной цепочки доверия достаточно, `MAX_API_CA_FILE` оставляют пустым. Если проверка на VPS выявит отсутствие нужного CA, сначала подтвердить его происхождение и отпечаток по официальному источнику, затем установить PEM в путь, доступный службе для чтения и управляемый root, и задать путь в `MAX_API_CA_FILE` для `botmax`. CA добавляется к системным для сессии MAX. Ошибка загрузки CA останавливает запуск соединения. [Сертификаты Минцифры](https://www.gosuslugi.ru/landing/crt)

## Проверка до обновления

Скопировать полный SHA из Draft PR с обновлением. Выполнять блок на VPS только после согласования окна. Он сделает fetch, проверит текущую ревизию и чистоту отслеживаемых файлов, затем выполнит один авторизованный GET `/me` с кодом кандидата из временного каталога. Блок не останавливает сервис и не читает очередь MAX. Токен берётся из окружения процесса или его `.env`, в выводе только итог. Если для службы настроен отдельный пользователь или proxy, сперва сверить, что проверка воспроизводит окружение и пути службы.

```bash
cd /root/Bot-Max && (
  set -euo pipefail
  umask 077
  expected=862806d7ed8d157b11e13968848f629b6c246d8c
  read -r -p 'Полный SHA кандидата из Draft PR: ' candidate
  [[ "$candidate" =~ ^[0-9a-f]{40}$ ]]
  git fetch origin fix/max-api2-transport
  test "$(git rev-parse FETCH_HEAD)" = "$candidate"
  test "$(git rev-parse HEAD)" = "$expected"
  test -z "$(git status --porcelain --untracked-files=no)"
  git merge-base --is-ancestor "$expected" "$candidate"
  tmp=$(mktemp -d)
  trap 'rm -rf -- "$tmp"' EXIT
  git archive "$candidate" config.py max_client.py safe_logging.py | tar -xf - -C "$tmp"
  test -x /root/Bot-Max/venv/bin/python
  cd "$tmp"
  /root/Bot-Max/venv/bin/python - <<'PY'
import asyncio
import os
import subprocess
from pathlib import Path

from dotenv import dotenv_values
from max_client import create_max_bot

async def probe():
    pid = int(subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', 'botmax'], text=True))
    if pid <= 0:
        raise RuntimeError('No service process')
    active = dict(entry.split(b'=', 1) for entry in Path(f'/proc/{pid}/environ').read_bytes().split(b'\0') if b'=' in entry)
    settings = dotenv_values('/root/Bot-Max/.env', interpolate=False)
    for key in ('MAX_API_CA_FILE', 'HTTPS_PROXY', 'https_proxy', 'NO_PROXY', 'no_proxy', 'SSL_CERT_FILE', 'SSL_CERT_DIR'):
        value = active[key.encode()].decode() if key.encode() in active else settings.get(key)
        if value is not None:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)
    token = active.get(b'MAX_BOT_TOKEN', b'').decode() or settings.get('MAX_BOT_TOKEN')
    if not token:
        raise RuntimeError('No token')
    async with create_max_bot(token.strip(), auto_requests=False) as bot:
        me = await asyncio.wait_for(bot.get_me(), timeout=20)
    return getattr(me, 'username', None) == 'se14596751_1_bot'

try:
    matched = asyncio.run(probe())
except Exception as error:
    print('MAX_API2_PREFLIGHT_FAILED', type(error).__name__)
    raise SystemExit(1) from None
if not matched:
    print('MAX_API2_BOT_MISMATCH_OR_NO_RESPONSE')
    raise SystemExit(1)
print('MAX_API2_TLS_AND_BOT_OK')
PY
)
```

## Установка и откат владельцем

После `MAX_API2_TLS_AND_BOT_OK`, только в согласованное окно. Если `git switch` опасается перезаписи неотслеживаемого файла, остановиться и проверить его отдельно. Режимы работы, платежи, БД и настройки бакетов не переключать. Сохранить записанный исходный SHA для технического отката. На время перезапуска webhook недоступен. После перезапуска проверить службу и обычную доставку через `/start` в своём личном чате.

```bash
cd /root/Bot-Max && (
  set -euo pipefail
  expected=862806d7ed8d157b11e13968848f629b6c246d8c
  read -r -p 'Полный SHA кандидата, прошедшего проверку: ' candidate
  [[ "$candidate" =~ ^[0-9a-f]{40}$ ]]
  test "$(git rev-parse HEAD)" = "$expected"
  test -z "$(git status --porcelain --untracked-files=no)"
  test "$(git rev-parse FETCH_HEAD)" = "$candidate"
  git merge-base --is-ancestor "$expected" "$candidate"
  git switch --detach "$candidate"
  systemctl restart botmax
  systemctl is-active botmax
  git rev-parse HEAD
)
```

Если кандидат не запускается, согласованный технический откат возвращает прежний код и прежний API-адрес. Проверить чистоту checkout, откатить также отдельно внесённую настройку CA, если она мешает запуску, и проверить службу. Если прежний адрес уже перестал обслуживаться MAX, этот откат сам по себе доставку не восстановит.

```bash
cd /root/Bot-Max && (
  set -euo pipefail
  test -z "$(git status --porcelain --untracked-files=no)"
  git switch --detach 862806d7ed8d157b11e13968848f629b6c246d8c
  systemctl restart botmax
  systemctl is-active botmax
)
```

`GET /me` не проверяет разрешение на `POST /messages`. В тесте реальный SDK сохраняет `403` на новом домене. Если `/start` дошёл, но ответ снова получил `access.denied`, передать поддержке MAX метод, время по МСК и код отказа. Не менять получателя, токен или адрес для обхода отказа. Синтетическая проверка касается TLS, polling, ответов, upload URL и ошибки SDK. Она не устанавливает состояние разрешений рабочего бота.
