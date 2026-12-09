# Обновление MAX после PR №312

Команды внедрения предназначены владельцу для согласованного окна. Коммерческий Web в этой процедуре не запускается. Обычная работа MAX, тарифы, оплаты и права остаются в рабочей БД. Постоянное удаление и новый срок следует включать отдельно для подтверждённых маршрутов.

## Актуальный исторический снимок

Сначала получить из GitHub точный проверенный коммит PR №313 в отдельный каталог `/root/botmax313-src`. Для ещё не созданного каталога используйте команды ниже. Подставьте полный опубликованный SHA из отчёта. Команды инвентаризации и подготовки обновления используют этот же каталог.

```bash
git clone --branch release/web-commercial-platform --single-branch https://github.com/landinavn/Bot-Max.git /root/botmax313-src
cd /root/botmax313-src
read -r -p 'Проверенный SHA PR 313: ' reviewed
git checkout --detach "$reviewed"
```

Блок инвентаризации читает рабочую SQLite, защищённый журнал, живую сводку FSM через локальный сокет и перечень объектов основного бакета. В базу и бакет записей нет. Изменяются только файлы аудита и служебный снимок FSM в его штатном каталоге. В консоли выводятся агрегаты и имена неполных источников. Списки ключей остаются в закрытом каталоге.

```bash
(
  set -euo pipefail
  umask 077
  cd /root/botmax313-src
  state=/var/lib/botmax-media-lifecycle
  report=$(mktemp -d /root/botmax-archive-readonly.XXXXXX)
  pid=$(systemctl show botmax.service --property=MainPID --value)
  [[ "$pid" =~ ^[1-9][0-9]*$ ]]
  args=(--db /root/Bot-Max/database.sqlite3 --ledger "$state/retention.sqlite"
        --fsm "$state/fsm.json" --pid "$pid" --output "$report")
  [[ ! -f "$state/archive-review.json" ]] || args+=(--review "$state/archive-review.json")
  [[ ! -f "$state/archive-attestations.json" ]] || args+=(--attestations "$state/archive-attestations.json")
  /root/Bot-Max/venv/bin/python -B -c 'from dotenv import load_dotenv; from runpy import run_module; load_dotenv("/root/Bot-Max/.env", override=False); run_module("media_archive_snapshot", run_name="__main__")' "${args[@]}"
  printf 'Закрытый каталог отчёта — %s\n' "$report"
)
```

Система автоматически извлекает наблюдаемые связи из БД, включая задачи провайдеров, ручные заказы, студийные проекты, повторную выдачу и удержания журнала. Полнота внешних источников отдельно учитывается по свежему подтверждению. Если снимок FSM, журнал или операторское подтверждение недоступны, соответствующие источники остаются неполными. `reviewable` относится к отдельной защищённой проверке и не разрешает удаление.

## Подготовка отдельного обновления MAX

Для обновления только медиа используйте проверенный снимок до добавления
воронки «Сайт → MAX». Установку воронки выполняют с полным проверенным
кандидатом MAX, чтобы маршруты, миграция и справочник меток вышли вместе.

Укажите SHA проверенного коммита PR и полный SHA, который владелец сверил в рабочем checkout. Скрипт проверяет происхождение от PR №312, требует чистое дерево отслеживаемых production-файлов и применяет только разрешённый набор изменений в отдельном каталоге. При конфликте остановится. Код Web, платежи, настройки и рабочая БД в патч не входят.

```bash
cd /root/botmax313-src
read -r -p 'Проверенный SHA PR 313: ' reviewed
read -r -p 'Проверенный текущий SHA MAX: ' current
stage=$(mktemp -d /root/botmax-max-update.XXXXXX)/checkout
./ops/media-lifecycle/prepare-max-update.sh /root/Bot-Max "$current" "$reviewed" "$stage"
git -C "$stage" diff --stat "$current" HEAD
```

### Проверки и резервирование

В той же оболочке проверьте рабочую службу, зависимости и SQLite. Команды ниже ничего не записывают в рабочую БД. Для резервирования потребуется свободное место и на томе с архивом, и на томе с карантином восстановления.

```bash
(
  set -euo pipefail
  prod=/root/Bot-Max
  [[ $(git -C "$prod" rev-parse HEAD) == "$current" ]]
  [[ $(git -C "$stage" rev-parse HEAD^) == "$current" ]]
  systemctl is-active --quiet botmax.service
  [[ $(systemctl show botmax.service -p WorkingDirectory --value) == "$prod" ]]
  "$prod/venv/bin/python" -B - <<'PY'
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
import sqlite3

if version('aiohttp') != '3.14.5':
    raise SystemExit('Unexpected aiohttp version')
with closing(sqlite3.connect(Path('/root/Bot-Max/database.sqlite3').as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
    if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
        raise SystemExit('SQLite quick_check failed')
PY
  df -h "$prod" /var/backups
)
```

Выполните [штатное зашифрованное резервирование и проверку восстановления PR №312](max-media-production-lifecycle.md#5-резервные-копии-восстановление-и-откат). Возьмите актуальные журнал и контрольную точку из защищённого каталога независимо от архива, а не из старой копии. Для копии SQLite журнала используйте SQLite Backup API с учётом WAL. Проверьте расшифровку и `restore-prepare` вне рабочего каталога. Перед переключением требуется повторно сверить отсутствие локальных изменений и предусловия безопасности. Для отката кода рабочую БД из снимка подставлять не требуется.

В согласованное окно оставить постоянное удаление выключенным. Убедиться, что в настройках планировщика отсутствуют `BOTMAX_WEB_MEDIA_DB`, `BOTMAX_WEB_MEDIA_REGISTRY`, `BOTMAX_WEB_MEDIA_FILES` и `BOTMAX_WEB_MEDIA_INPUTS`. Оставить новый cutover и уведомления отключёнными. Поставить на паузу job очистки, дождаться его завершения и затем переключить код:

```bash
set -euo pipefail
prod=/root/Bot-Max
state=/var/lib/botmax-media-lifecycle
prepared=$(git -C "$stage" rev-parse HEAD)
[[ $(git -C "$prod" rev-parse HEAD) == "$current" ]]
[[ $(git -C "$stage" rev-parse HEAD^) == "$current" ]]
[[ -z $(git -C "$prod" status --porcelain --untracked-files=no) ]]
config=/etc/botmax/media-lifecycle.env
[[ -r "$config" ]]
[[ $(grep -Ec '^[[:space:]]*BOTMAX_MEDIA_PERMANENT_DELETE[[:space:]]*=' "$config") == 1 ]]
grep -qx 'BOTMAX_MEDIA_PERMANENT_DELETE=false' "$config"
if grep -Eq '^[[:space:]]*(BOTMAX_WEB_MEDIA_(DB|REGISTRY|FILES|INPUTS)|BOTMAX_MINIMAL_MEDIA_START_UTC|BOTMAX_MEDIA_ALERTS)[[:space:]]*=' "$config"; then
  printf '%s\n' 'Проверьте, что Web, новая политика и уведомления отключены в настройках служб.' >&2
  exit 2
fi
install -m 0600 /dev/null "$state/pause"
systemctl stop botmax-media-lifecycle.timer
if systemctl is-active --quiet botmax-media-lifecycle.service; then
  printf '%s\n' 'Планировщик ещё завершает операцию. Дождитесь окончания и повторите блок.' >&2
  exit 2
fi
git -C "$prod" fetch --no-tags "$stage" "$prepared"
git -C "$prod" merge --ff-only "$prepared"
systemctl restart botmax.service
systemctl is-active botmax.service
"$prod/venv/bin/python" -B "$prod/media_dependency_inventory.py" --request-fsm "$state/fsm.json.sock"
systemctl start botmax-media-lifecycle.service
journalctl -u botmax-media-lifecycle.service -n 25 --no-pager
```

Пауза защищает от удаления. После успешной проверки сервиса, FSM и отчёта наблюдения возобновите расписание командой `systemctl start botmax-media-lifecycle.timer`, оставив маркер паузы на месте и постоянное удаление выключенным. Ссылок на старые результаты в MAX, оплаты и баланс этот блок не меняет. Повторять ранее успешные живые проверки вложений и основного бакета не требуется.

## Откат к наблюдению

До активации новой политики или постоянного удаления откат выполняется обратным коммитом поверх подготовленного обновления. Пауза очистки и зашифрованный снимок остаются. БД, актуальные журнал и контрольная точка остаются на месте. После начала постоянной очистки нужен отдельный совместимый с журналом откат, без помещения в рабочую систему файлов из старых архивов.

```bash
set -euo pipefail
prod=/root/Bot-Max
install -m 0600 /dev/null /var/lib/botmax-media-lifecycle/pause
systemctl stop botmax-media-lifecycle.timer
[[ $(git -C "$prod" rev-parse HEAD) == "$prepared" ]]
[[ -z $(git -C "$prod" status --porcelain --untracked-files=no) ]]
git -C "$prod" revert --no-edit "$prepared"
systemctl restart botmax.service
systemctl is-active botmax.service
```

## Локальные файлы Web и обращения

Общий планировщик принимает отдельные канонические каталоги через повторяемый параметр `--web-files`, только вместе с `--web-db` и `--web-media-registry`. Служба передаёт `BOTMAX_WEB_MEDIA_FILES` для готовых файлов и `BOTMAX_WEB_MEDIA_INPUTS` для пользовательских загрузок. Каталоги не должны пересекаться друг с другом и с каталогом студии. Режим приложения должен обеспечивать общий межпроцессный барьер для всех писателей. Локальный идентификатор связывает точный каталог, файл, хеш, inode и владельца. Старые незарегистрированные или неопределённые файлы подлежат отдельной инвентаризации. При истёкшем черновике допускаются к очистке только связанные материалы новой политики без счёта, резерва, задания или активной ссылки. Невыясненный платёж удерживает данные. Связанная ранее доступная работа может использоваться только внутри конкретной оплаченной сборки. Открытая загрузка файла после срока недоступна.

Новые черновики песен и музыкальных открыток без выставленного счёта истекают после семи суток без изменений. После истечения нельзя выставить счёт или продолжить обработку этого черновика. При штатном включении очистки планировщик удаляет введённый текст и освобождает подтверждённые зависимости. Выставленный счёт, зарезервированное право и запись задания исключают автоматическую очистку черновика. В Web 24 часа для готовой работы считаются с фиксации уведомления в кабинете. Прочтение, отправка письма и удаление у стороннего исполнителя проверяются отдельно.

Для обращений оператор использует `python -m media_lifecycle_manual receive|review-request|record-local-outcome --db ... --record /закрытый/путь/case.json`. После проверки личности и полномочий в защищённой записи указываются `case` (UUID), `owner`, `identity_verified: true`, на этапе приёма массив `references`, для пересмотра `review_at` в UTC Unix. Журнал не содержит исходных ссылок. Проверенный локальный исход фиксируется лишь по доказанному физическому удалению всех зарегистрированных объектов из обращения. Запись об отсутствии объекта, непроверенные системы, MAX и внешние контрагенты не входят в это подтверждение. Автоматический ответ субъекту и приём запросов в публичном кабинете требуют отдельной операционной интеграции.

`BOTMAX_MEDIA_ALERTS=true` включает отправку сводки единственному указанному администратору после запуска утверждённого режима очистки. Уведомление содержит число просроченных объектов, без ключей и данных клиентов. Известная просрочка считается после часа сверх срока, отправка ограничена одним уведомлением раз в шесть часов. Режим наблюдения сообщений не отправляет.
