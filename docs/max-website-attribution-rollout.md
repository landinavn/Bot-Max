# Внедрение аналитики «Сайт → MAX → покупка»

Выполняет владелец в согласованное окно. Сначала MAX, затем витрина. Подготовка
использует фактический MAX `cecfdad…` с деревом
`9966e0bd6469663f3ad40015d2a1668838585fef` и опубликованную витрину
`0fe4d5b8cf5cab85ee343df588bf0f576dd3dfa9`. При другом дереве MAX сверка
останавливается. Патч не переносит коммерческий кабинет и прочие изменения PR.

## Как считать продажи

При первом сохранении платёжного заказа триггер SQLite фиксирует для него
последний уже записанный запуск с сайта за 30 дней. Время запуска проверяется с
точностью до миллисекунды. Повторный запуск в той же секунде, повторная выдача
ссылки Prodamus или запоздавшее событие MAX не меняют источник заказа.
Атрибуция старых счетов и исторических продаж в прежнем `/stats` сохраняется.
Старая покупка без зафиксированного источника в новую воронку не зачисляется.

Учтены пакеты изображений, фотосессии, песни, музыкальные открытки, мульт-открытки,
оживление и оба варианта Деда Мороза. Подтверждение читается из семи действующих
платёжных таблиц. Для покупок нужен подтверждённый идентификатор Prodamus и
время оплаты. Повторы идентификатора считаются один раз по первой подтверждённой
дате, включая повторы из другого периода. Конфликт владельца, суммы или
категории выводит запись из атрибуции. Бесплатные бонусы и тесты исключены.
Ручные заявки без зарегистрированной оплаты Prodamus остаются заявками.

## 1. Подготовить MAX на VPS

Откройте root-сеанс. Скачайте именно итоговый SHA PR №313 в отдельный каталог.
Проверяемый MAX хранит SQLite рядом с `database.py`. Рабочие настройки
сервиса и ключи в комплект не копируются.

```bash
set -euo pipefail
umask 077
prod=/root/Bot-Max
db="$prod/database.sqlite3"
counts=/var/lib/wish-app-public-stats/counts.sqlite3
src=/root/botmax313-attribution-src
read -r -p 'Итоговый SHA PR №313: ' reviewed
[[ "$reviewed" =~ ^[0-9a-f]{40}$ ]]
git clone --branch release/web-commercial-platform --single-branch https://github.com/landinavn/Bot-Max.git "$src"
git -C "$src" switch --detach "$reviewed"
before=$(git -C "$prod" rev-parse HEAD)
state=$(mktemp -d /root/max-attribution.XXXXXX)
bash "$src/ops/max-attribution/prepare.sh" "$prod" "$before" "$reviewed" "$state/stage" | tee "$state/prepared.txt"
prepared=$(git -C "$state/stage" rev-parse HEAD)
[[ "$(git -C "$state/stage" rev-parse 'HEAD^{tree}')" == 245b5ffcfeaef8c96e8ce3e3e2ad7c1377db5ad8 ]]
git -C "$prod" fetch --no-tags "$state/stage" "$prepared"
git -C "$prod" diff --stat "$before" "$prepared"
[[ "$(systemctl show botmax.service -p WorkingDirectory --value)" == "$prod" ]]
bot_user=$(systemctl show botmax.service -p User --value)
runuser -u "${bot_user:-root}" -- test -r "$counts"
runuser -u "${bot_user:-root}" -- test -w "$db"
runuser -u "${bot_user:-root}" -- test -r "$src/max_web_attribution.py"
systemctl is-active --quiet botmax.service
printf '%s\n' "$before" > "$state/before"
printf '%s\n' "$prepared" > "$state/release"
```

Сверьте четыре файла из `diff --stat`. Сделайте штатную зашифрованную резервную
копию по процедуре PR №312. В консоли сохраните путь `$state`. Продолжите в той
же оболочке в согласованное окно. Конфигурация добавляет только путь для чтения
сводной статистики сайта. При занятости файла drop-in сначала сверяют уже
существующие настройки.

```bash
drop=/etc/systemd/system/botmax.service.d/90-site-attribution.conf
[[ ! -e "$drop" && ! -L "$drop" ]]
[[ "$(git -C "$prod" rev-parse HEAD)" == "$before" ]]
[[ "$(git -C "$prod" rev-parse "$prepared^")" == "$before" ]]
[[ -z "$(git -C "$prod" status --porcelain --untracked-files=no)" ]]
rollback_max() {
  set +e
  systemctl stop botmax.service || return 1
  (cd "$src" && runuser -u "${bot_user:-root}" -- "$prod/venv/bin/python" -B -m max_web_attribution disable "$db") || return 1
  git -C "$prod" switch --detach "$before" || return 1
  rm -f -- "$drop"
  systemctl daemon-reload && systemctl start botmax.service
}
systemctl stop botmax.service
if ! (
  set -e
  mkdir -p -- "$(dirname "$drop")" &&
  printf '[Service]\nEnvironment=WISH_PUBLIC_STATS_DATABASE=%s\n' "$counts" > "$drop" &&
  chmod 0644 "$drop" &&
  git -C "$prod" switch --detach "$prepared" &&
  systemctl daemon-reload &&
  systemctl start botmax.service &&
  for attempt in 1 2 3 4 5; do
    if systemctl is-active --quiet botmax.service &&
       (cd "$src" && runuser -u "${bot_user:-root}" -- "$prod/venv/bin/python" -B -m max_web_attribution check "$db"); then
      exit 0
    fi
    sleep 2
  done &&
  exit 1
); then
  rollback_max || printf '%s\n' 'Проверьте состояние службы и рабочий HEAD вручную.' >&2
  exit 1
fi
```

В действующем MAX проверьте под администратором старую ссылку `start=ded_moroz`,
новую `start=site_other--ded-moroz`, семейную
`start=site_other--ded-moroz-family` и `/stats`. Раздел «Сайт → MAX» должен
отобразить открытия и переходы из существующего счётчика. Администратор
исключён из показателей MAX. Проверку можно выполнить без выставления счёта.

## 2. Собрать и переключить только витрину

На машине сборки используйте чистый PR с тем же `$reviewed`. В отдельной копии
возьмите последнюю установленную витрину и перенесите семь файлов переходов.
`config` указывает на внешний JSON с финальными утверждёнными текстами и
прежними настройками индексации, Метрики, дат видео и статистики. Хеш
`approved_config_sha` сверяется с редакцией, которую утвердил владелец.

```bash
set -euo pipefail
src=/absolute/path/to/clean-pr313-checkout
reviewed=$(git -C "$src" rev-parse HEAD)
webstage=/absolute/path/to/new-attribution-storefront
bundle=/absolute/path/to/new-attribution-bundle
config=/absolute/path/to/approved-public-release.json
read -r -p 'SHA-256 утверждённой конфигурации: ' approved_config_sha
printf '%s  %s\n' "$approved_config_sha" "$config" | sha256sum -c -
git -C "$src" worktree add --detach "$webstage" 0fe4d5b8cf5cab85ee343df588bf0f576dd3dfa9
git -C "$webstage" checkout "$reviewed" -- web/content/max-attribution.json web/src/App.tsx \
  web/src/analytics.ts web/src/components.tsx web/src/entry.tsx web/src/public-stats.ts web/src/traffic-source.ts
git -C "$webstage" commit -m 'Update public MAX attribution links'
(
  cd "$webstage/web"
  npm ci
  export WEB_BUILD_MODE=production WISH_INDEXING_APPROVED=true WISH_PUBLIC_STATS_APPROVED=true WISH_ENABLE_ANALYTICS=true
  export WISH_RELEASE_CONFIG="$config" WISH_APPROVED_PUBLIC_CONFIG_SHA256="$approved_config_sha"
  npm run build
  npm run package:production -- "$bundle"
)
cp "$src/web/deploy/deploy-public.py" "$bundle/"
(cd "$bundle" && sha256sum deploy-public.py wish-app-production-metadata.json wish-app-production.tar.gz > SHA256SUMS)
read -r -p 'SSH-адрес действующего VPS: ' vps
scp -r "$bundle" "root@$vps:/root/"
```

На VPS зайдите в загруженный каталог `/root/<имя каталога bundle>`.
Сверьте полученные контрольные суммы с копией с машины сборки. После проверки
действующего хоста текущее назначение ссылки и конфигурация Nginx фиксируются
в новом плане. Сценарий переключает только ссылку текущей сборки. Проверка
счётчика отправляет пустой аналитический запрос, который отклоняется без записи.

```bash
umask 077
sha256sum -c SHA256SUMS
vhost=/etc/nginx/sites-available/wish-app
current=/var/www/wish-app/current
test -L "$current"
cp -- "$vhost" active-wish-app.conf
python3 - "$current" <<'PY'
import hashlib, json, sys
from pathlib import Path
config = hashlib.sha256(Path('active-wish-app.conf').read_bytes()).hexdigest()
target = str(Path(sys.argv[1]).resolve(strict=True))
Path('attribution-plan.json').write_text(json.dumps({
    'schema': 1, 'host': 'app.wish-bot.ru', 'reviewed_private_and_acme': True,
    'current_vhost_sha256': config, 'candidate_vhost_sha256': config,
    'current_link_resolved_target': target, 'public_stats': True,
}))
PY
python3 deploy-public.py --keep-vhost \
  --archive wish-app-production.tar.gz --metadata wish-app-production-metadata.json \
  --metadata-sha256 "$(sha256sum wish-app-production-metadata.json | awk '{print $1}')" \
  --plan attribution-plan.json --plan-sha256 "$(sha256sum attribution-plan.json | awk '{print $1}')" \
  --candidate-vhost active-wish-app.conf
```

В приватном браузере проверьте страницу Деда Мороза с меткой
`?utm_source=yandex_direct&utm_medium=cpc`. Без согласия параметр `start`
должен содержать `site_yandex_paid--ded-moroz` без идентификатора клика.
Проверьте семейную кнопку и отчёт через существующий SSH-туннель. Для
проверки живой оплаты нужно отдельное разрешение.

## Откат

Сначала откатить витрину из того же каталога. Подставить путь, который скрипт
напечатал после установки. Запуск сверяет текущую ссылку и прежний HTML.
Служба счётчика, Nginx и его конфигурация остаются без изменений.

```bash
read -r -p 'Путь rollback state: ' rollback_state
python3 deploy-public.py --rollback-static "$rollback_state"
```

Затем в исходной root-оболочке с подготовленными переменными проверить HEAD
и выполнить откат кода MAX. Если оболочка закрыта, восстанавливаются переменные
из первого блока, `$state/before` и `$state/release`. Функция
`rollback_max` приведена во втором блоке. Она снимает триггеры аналитики и
оставляет добавленные таблицы, подтверждённые платежи, права и рабочую SQLite.

```bash
[[ "$(git -C "$prod" rev-parse HEAD)" == "$(cat "$state/release")" ]]
before=$(cat "$state/before")
rollback_max
systemctl is-active --quiet botmax.service
[[ "$(git -C "$prod" rev-parse HEAD)" == "$before" ]]
```

## Повторить проверку нагрузки

Запускается на копии из `prepare.sh --rehearsal` или при штатной локальной
репетиции сборки, с доступными тестовыми зависимостями. Скрипт сам создаёт
временную синтетическую SQLite и удаляет её по окончании. В аргументах
нет пути к рабочей базе.

```bash
PYTHONPATH="$state/stage" python3 "$src/ops/max-attribution/rehearse-sqlite.py"
```
