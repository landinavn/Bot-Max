# Информационный релиз app.wish-bot.ru

База — согласованный Frontend 1.3.1, PR №257, `8de200eda7db4684c3b589f97d7290af124db635`. Сверена информационная часть PR №295. Новый релиз использует исходные логотип, дизайн, сезонный блок и 65 зарегистрированных файлов медиа. Для развёртывания нужны только файлы из `dist`. Архив не содержит кабинета, API, репозитория и конфигурации сервера.

## Тарифы и посадочные страницы

Базовые суммы сверены с ревизией MAX Security 1.1.3 `302213a166a7684c011021f8a3f315e8581e1ca9`. Финальную стоимость, персональные скидки и доступность сюжета сообщает бот. На VPS не проверялись флаги, настройки и индивидуальные предложения. Контрольные страницы кампании:

| Страница | Что сверять |
| --- | --- |
| `/ded-moroz` | В декабре 2026 года вариант для одного ребёнка и вариант для 2–6 детей стоят 1 990 ₽. Источник — `ded_moroz_sales.py:price_at/family_price_at`. Ноябрьская скидка завершилась |
| `/photosessions/new-year` | От 490 ₽ за 3 фото. Пакет из 5 фото за 690 ₽ доступен для отдельных сюжетов. Источник — `database.py:PHOTO_TARIFFS`, списки новогодних шаблонов в `handlers.py` |
| `/postcards` | Первая открытка бесплатна, если пробная генерация ещё доступна. Одна платная генерация 99 ₽, пакеты из 3, 5 и 15 генераций — 199, 299 и 799 ₽. Источник — `prodamus.py:PACKAGES` |

Цены — информационные. Оформление заказа происходит только в [MAX](https://max.ru/se14596751_1_bot). Витрина использует опубликованные условия декабря 2026 года. Перед продлением кампании сверить сезонный тариф и доступность поздравлений Деда Мороза.

## Метрика и рекламные метки

Используется счётчик **114800673** «Нейрофото — сайт и MAX» для `app.wish-bot.ru`. В нём нужны цели типа «JavaScript-событие» с условием «совпадает»:

| Страница | Идентификатор |
| --- | --- |
| Любой переход в MAX | `max_click` |
| `/ded-moroz` | `max_click_ded_moroz` |
| `/photosessions/new-year` | `max_click_photosessions_new_year` |
| `/postcards` | `max_click_postcards` |
| `/photosessions` | `max_click_photosessions` |
| `/vision-board` | `max_click_vision_board` |
| `/musical-postcards` | `max_click_musical_postcards` |
| `/songs` | `max_click_songs` |
| `/animation` | `max_click_animation` |
| `/cartoons` | `max_click_cartoons` |
| `/custom-order` | `max_click_custom_order` |

Каждый переход с разрешённой аналитикой отправляет `max_click` один раз. Продуктовый переход дополнительно отправляет свою цель. На странице цен кнопка тарифа использует цель продукта. В `preview` и `production` счётчик загружается только после согласия. Выбор можно изменить на `/legal/cookies`. При отказе, без JavaScript и при сбое загрузки скрипта ссылка на бота работает.

Вебвизор, электронная коммерция, карта кликов и автоматическое отслеживание ссылок выключены при инициализации. Тег-менеджер отключён через `disableYtm`. В кабинете счётчика проверьте, что переключатель «Автоматические цели» выключен. Это настройка счётчика. Перед приёмкой проверьте, что в списке есть все 11 ручных целей. Проверка приложения использует заглушку, без отправки тестовых визитов в рабочий счётчик. [Инициализация счётчика](https://yandex.ru/support/metrica/ru/code/counter-initialize.html) · [Автоматические цели](https://yandex.ru/support/metrica/ru/general/auto-goals.html)

Для разрешивших аналитику сайт хранит UTM и допустимый числовой `yclid` в рамках вкладки. Метки Директа сводятся к уже поддерживаемому ботом `start=yandex_ads` или URL-кодированному `start=yandex_ads?yclid=<значение>`. Ссылка без рекламных меток на странице Деда Мороза использует действующий `start=ded_moroz`. По рекламной ссылке бот получает рекламный payload, поэтому пользователю может открыться его основное меню. Цель клика измеряет переход, а существующая цель `bot_generation` — генерацию, если она настроена в боте. Перед расходом рекламного бюджета сверить запись целей реального счётчика и передачу `start` с Android, iOS и десктопа. [Документация MAX](https://dev.max.ru/help/deeplinks) · [Цели Метрики](https://yandex.ru/support/metrica/ru/objects/reachgoal) · [Сопоставление по yclid](https://yandex.ru/support/metrica/ru/data/yclid)

## Сборка архивов

Для сборки нужны Node.js 24 LTS, GNU tar и gzip. На Windows используйте Bash в WSL. Чтобы воспроизвести конкретный архив, в чистом checkout выберите SHA из его метаданных или отчёта PR.

```bash
git clone --branch release/wish-information-site --single-branch https://github.com/landinavn/Bot-Max.git Bot-Max-information
cd Bot-Max-information/web
npm ci
unset WISH_RELEASE_CONFIG
export WEB_BUILD_MODE=preview
npm run build
npm test
archive_dir="$PWD/../../wish-archives"
npm run package:preview -- "$archive_dir"
(cd "$archive_dir" && sha256sum -c wish-app-preview.tar.gz.sha256)
unset WEB_BUILD_MODE
```

Архив называется `wish-app-preview.tar.gz`. Рядом создаются `.sha256`, `-files.txt` и `-metadata.json` с коммитом, размером и SHA-256 каждого файла. Повторный запуск с тем же чистым коммитом и теми же входами даёт тот же архив.

Утверждённые публичные документы и контакт задаются вне репозитория. `offer` и `privacy` принимают по одному полю: `url` с HTTPS-ссылкой на утверждённый документ или `text` с утверждённым текстом. `operator` — имя или наименование исполнителя, `contactEmail` или `contactUrl` — действующий email или HTTPS-ссылка для обращений. Для публичной сборки обязательны исполнитель, контакт, оферта и политика. ID счётчика уже указан в конфигурации релиза. В файл входят только сведения, предназначенные для публикации. OAuth-токен не используется. Пример структуры, значения заменить перед сборкой:

```json
{
  "operator": "",
  "contactEmail": "",
  "offer": { "url": "" },
  "privacy": { "text": "" }
}
```

```bash
export WISH_RELEASE_CONFIG=/absolute/path/to/approved-release.json
export WEB_BUILD_MODE=production
npm run build
npm run package:preview -- /absolute/path/to/archives
unset WEB_BUILD_MODE WISH_RELEASE_CONFIG
```

Публичный архив называется `wish-app-public.tar.gz`. Его sitemap содержит индексируемые страницы каталога, галерею, цены и контакты. Служебные и юридические страницы без необходимости индексации остаются с `noindex`. Пустой блог исключён до появления материалов.

## Размещение под паролем после согласования

Выполнять на VPS после отдельного согласования изменения vhost. Базовая процедура и требования к TLS/ACME описаны в [preview-release.md](preview-release.md). Ниже ветка публикации для уже существующего HTTPS vhost. Сначала сверить его вручную. При отличии путей или наличии другого `root` / `alias`, который может раздавать staging или releases, остановить размещение до согласования путей. Прежняя конфигурация `wish-bot.ru`, `smalltalk.wish-bot.ru`, вебхука и server port 80 сохраняется.

Передайте в закрытый каталог `/root/wish-preview-upload` четыре файла архива и два Nginx-сниппета из этого коммита. На VPS в отдельной Bash-сессии под root:

```bash
set -euo pipefail
umask 077
inbox=/root/wish-preview-upload
root=/var/www/wish-app
vhost=/etc/nginx/sites-available/wish-app
work=$(mktemp -d /var/lib/wish-app-deploy.XXXXXXXX)
test -f "$vhost"
nginx -T > "$work/nginx-before.txt" 2>&1
cp -p -- "$vhost" "$work/vhost.before"
printf 'Рабочий каталог и резервная копия: %s\n' "$work"
```

Проверьте в сохранённом выводе, что файл обслуживает только нужный поддомен. Выпишите текущий root и используемый файл паролей. Используйте существующий `auth_basic_user_file`. Если его действительно нет, процедура создания описана в [preview-release.md](preview-release.md). В `$work` храните исходный vhost, текущую цель симлинка и сведения о каждом релизе. Каталог остаётся закрытым.

Используйте функцию ниже для каждого архива. Она сверяет контрольную сумму и список, разрешает только обычные файлы с безопасными путями и извлекает сначала в закрытый рабочий каталог. Сверьте полный commit и SHA-256 архива с отчётом команды сборки до переноса.

```bash
stage_release() {
    local mode=$1 stem="wish-app-$1" commit target
    case "$mode" in preview|public) ;; *) return 2 ;; esac
    (cd "$inbox"; sha256sum --strict -c "$stem.tar.gz.sha256")
    commit=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sourceCommit"])' \
        "$inbox/$stem-metadata.json")
    [[ $commit =~ ^[0-9a-f]{40}$ ]]
    target="$work/$mode-$commit"
    mkdir -m 0755 "$target"
    python3 - "$inbox/$stem.tar.gz" "$inbox/$stem-files.txt" "$target" <<'PY'
from pathlib import Path, PurePosixPath
import sys
import tarfile
archive, manifest, target = sys.argv[1:]
expected = Path(manifest).read_text().splitlines()
with tarfile.open(archive, "r:gz") as data:
    members = data.getmembers()
    names = [entry.name for entry in members]
    if sorted(names) != sorted(expected) or len(set(names)) != len(names):
        raise SystemExit("Archive inventory mismatch")
    for entry in members:
        if not entry.isfile() or not all(p and p not in {".", ".."} and not p.startswith(".")
                                         for p in entry.name.split("/")):
            raise SystemExit("Unexpected archive member: " + entry.name)
        destination = Path(target).joinpath(*PurePosixPath(entry.name).parts)
        destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        with destination.open("xb") as output:
            from shutil import copyfileobj
            copyfileobj(data.extractfile(entry), output)
        destination.chmod(0o644)
for directory in Path(target).rglob("*"):
    if directory.is_dir():
        directory.chmod(0o755)
PY
    printf '%s\n' "$mode-$commit" > "$work/$mode.id"
}

stage_release preview
```

Если `current` уже существует и используется, сохраните его цель. Если он отсутствует, подготовьте holding-релиз из **конкретных файлов действующей временной страницы**, как указано в [preview-release.md](preview-release.md). Исторический root целиком не копируется. После подготовки:

```bash
test -d "$root/releases"
test -L "$root/current"
readlink -- "$root/current" > "$work/current.before"
install -m 0644 "$inbox/wish-app-static.inc" /etc/nginx/snippets/wish-app-information-preview.conf
install -m 0644 "$inbox/wish-app-public.inc" /etc/nginx/snippets/wish-app-information-public.conf
```

Редактором откройте только `$vhost`. В его блоке HTTPS для `app.wish-bot.ru` подключите строку:

```nginx
include /etc/nginx/snippets/wish-app-information-preview.conf;
```

Сопоставьте содержимое include с действующим vhost: уберите дублируемые строки `root`, `index`, `location /`, Basic Auth и его заголовки только в этом HTTPS server. В include подставьте уже действующий путь файла паролей, если он отличается от примера. Сохраните прочие security headers, listen, TLS и ACME. Проверьте вложенные location и уберите из этого поддомена старые proxy/upstream-правила кабинета или API, если они обнаружатся. Индексировать или отдавать такие пути не требуется. После `diff -u "$work/vhost.before" "$vhost"` и проверки ограниченного diff:

```bash
nginx -t && systemctl reload nginx
cp -p -- "$vhost" "$work/vhost.protected"
for route in / /robots.txt /media/works/mother-cartoon.mp4; do
    test "$(curl -sS -o /dev/null -w '%{http_code}' "https://app.wish-bot.ru$route")" = 401
done
```

После подтверждения, что действующий root указывает на `current` и требует пароль, выполните:

```bash
switch_release() {
    local target=$1
    target=${target#"$root"/}
    [[ $(realpath -e -- "$root/$target") == "$root/releases/"* ]]
    test -L "$root/current"
    test -f "$root/$target/index.html"
    ln -sT -- "$target" "$root/current.next"
    mv -Tf -- "$root/current.next" "$root/current"
}
release=$(cat "$work/preview.id")
test ! -e "$root/releases/$release"
mv -T -- "$work/$release" "$root/releases/$release"
switch_release "releases/$release"

curl --user owner -fLsSI https://app.wish-bot.ru/ded-moroz
curl --user owner -fsS https://app.wish-bot.ru/robots.txt
```

`owner` замените на действующее имя Basic Auth. Curl запросит пароль интерактивно. Ожидаются `200`, `X-Robots-Tag: noindex, nofollow`, `Cache-Control: private, no-store`, `Disallow: /`. Без входа ожидается `401`, после входа `/account`, `/login`, `/api/v1/health/ready` и неизвестный URL должны вернуть `404`. Сверьте все три рекламные страницы, актуальную цену, медиа и ссылки. Проверка не требует генерировать заказ.

Откат закрытой публикации:

```bash
switch_release "$(cat "$work/current.before")"
```

Если проблема в vhost, восстановите его копию и выполните `nginx -t && systemctl reload nginx`. Закрытый preview должен оставаться защищённым, пока доступна его директория. Сохраняйте предыдущий релиз и журнал проверки.

## Открытие после отдельного согласования

Соберите публичный архив и проверьте его на защищённом домене. В той же Bash-сессии, где заданы переменные и функции выше:

```bash
readlink -- "$root/current" > "$work/current.protected"
stage_release public
release=$(cat "$work/public.id")
test ! -e "$root/releases/$release"
mv -T -- "$work/$release" "$root/releases/$release"
switch_release "releases/$release"
```

Пока действует пароль, сверить sitemap, цены, ссылки и действующую Метрику вручную. Сайт ещё закрыт на уровне Nginx. После подтверждения готовности замените только строку include в HTTPS vhost. Убедитесь, что предыдущая защищённая конфигурация сохранена в `$work/vhost.protected`:

```bash
cp -p -- "$vhost" "$work/vhost.before-open"
test "$(grep -cF 'include /etc/nginx/snippets/wish-app-information-preview.conf;' "$vhost")" = 1
sed -i 's|include /etc/nginx/snippets/wish-app-information-preview.conf;|include /etc/nginx/snippets/wish-app-information-public.conf;|' "$vhost"
diff -u "$work/vhost.before-open" "$vhost" || test "$?" -eq 1
nginx -t && systemctl reload nginx
```

Публичный HTTPS должен отвечать `200` без пароля и без глобального noindex на рекламных страницах. Ниже проверки на публичной конфигурации:

```bash
for path in /ded-moroz /photosessions/new-year /postcards; do
    curl -fLsS "https://app.wish-bot.ru$path" -o "$work/page.html"
    grep -q '<meta name="robots" content="index,follow">' "$work/page.html"
    ! curl -fLsSI "https://app.wish-bot.ru$path" | grep -qi 'x-robots-tag:.*noindex'
done
curl -fsS https://app.wish-bot.ru/robots.txt
curl -fsS https://app.wish-bot.ru/sitemap.xml
for path in /account /login /api/v1/health/ready /__account-test/inbox /does-not-exist; do
    test "$(curl -sS -o /dev/null -w '%{http_code}' "https://app.wish-bot.ru$path")" = 404
done
```

Проверьте связь со счётчиком на трёх рекламных страницах. После этого передайте sitemap в Яндекс Вебмастер и используйте посадочные страницы в Директе.

Откат публичного запуска сначала возвращает пароль, затем статический preview:

```bash
cp -p -- "$work/vhost.protected" "$vhost"
nginx -t && systemctl reload nginx
test "$(curl -sS -o /dev/null -w '%{http_code}' https://app.wish-bot.ru/)" = 401
switch_release "$(cat "$work/current.protected")"
```

Состояния проверок на VPS и живой счётчик требуют отдельной приёмки. Эти команды подготовлены, на рабочем VPS они не запускались.
