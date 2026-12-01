# MAX — меню и поэтапное возобновление услуг

База — установленный `0d6f5c9957c160664dc9334f7a876426b23d12f9` из PR №299. Включён PR №298 на `c4c12c883d1cd5478d775c84a2fb5daa7eec1bcd`. Кандидат предназначен для согласованного окна. Бакеты остаются закрытыми. Рабочие ключи, данные, платежи и платные запросы при подготовке не использовались.

## 1. Разделить отказ MAX и аварию хранения

В установленном SHA `EmergencyHoldMiddleware` стоит первым перед `MediaScopeMiddleware`. Он перехватывает `/start` и `bot_started` до обычного приветствия. Ожидается сообщение о паузе. `MessageCreated.get_ids()[1]` берёт ID отправителя, `BotStarted` — ID `event.user`, callback — ID `callback.user`. При отсутствии ID вход прекращается. Для исходящего сообщения используются тот же `Bot`, токен, TLS и `MAX_API_URL`, что и в основном приложении. Пауза не меняет подпись, авторизацию или адрес API. Плохое состояние S3 не участвует в отправке этой текстовой реплики.

`active` и HTTP 200 на `/me` подтверждают процесс и чтение профиля. Они не подтверждают доставку обновлений или право на `/messages`. Прямой `403 access.denied` до установки паузы и при запросе вне приложения не может быть вызван middleware. Причина отказа остаётся у MAX либо в доступе конкретного бота/диалога. Кандидат фиксирует отдельные этапы `hold_message`, `hold_bot_started`, `hold_ack`, `hold_notice` и HTTP-статус. При отказе callback ни один альтернативный запрос не отправляется. Групповые сообщения не инициируют личную отправку.

SDK maxapi 1.2.3 при старте проверяет `/subscriptions` и `/me`, затем обрабатывает `/updates`. Второй consumer может мешать получению обновлений. MAX документирует несовместимость webhook и polling, а также ограничения применения polling в production. В рамках аварии не менять адрес, токен, тип получателя и схему получения событий в попытке пройти `403`. При существующей подписке сначала выяснить её владельца и назначение. [Подписки MAX](https://dev.max.ru/docs-api/methods/GET/subscriptions) · [Polling MAX](https://dev.max.ru/docs-api/methods/GET/updates) · [Отправка MAX](https://dev.max.ru/docs-api/methods/POST/messages)

На VPS сверить только несекретные свойства и установленные версии:

```bash
cd /root/Bot-Max
git rev-parse HEAD
systemctl show botmax -p MainPID -p ActiveState -p SubState -p NRestarts
venv/bin/python -B - <<'PY'
from importlib.metadata import version
for package in ('maxapi', 'aiohttp'):
    print(package, version(package))
PY
```

При необходимости оператор может сделать один read-only `GET /subscriptions` на **текущий настроенный** HTTPS endpoint. Команда берёт окружение работающего процесса и штатный `.env`, выводит только статус и число подписок. Не запускать второй `/updates` параллельно с ботом. Скрипт работает из штатного checkout под пользователем службы:

```bash
cd /root/Bot-Max
venv/bin/python -B - <<'PY'
import json, os, subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from dotenv import load_dotenv
from config import MAX_API_URL

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

try:
    pid = int(subprocess.check_output(['systemctl','show','botmax','-p','MainPID','--value'],
              text=True, timeout=5).strip())
    if pid <= 0 or Path(f'/proc/{pid}/cwd').resolve() != Path.cwd():
        raise ValueError
    entries = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    os.environ.clear()
    os.environ.update(dict(os.fsdecode(item).split('=',1) for item in entries if b'=' in item))
    load_dotenv(Path.cwd()/'.env', override=False)
    token = os.environ.get('MAX_BOT_TOKEN','').strip()
    if not token:
        raise ValueError
    req = Request(MAX_API_URL + '/subscriptions')
    req.add_unredirected_header('Authorization', token)
    with build_opener(NoRedirect()).open(req, timeout=12) as response:
        subscriptions = json.load(response)['subscriptions']
        print(json.dumps({'http_status':response.status, 'subscriptions':len(subscriptions)}))
except HTTPError as error:
    print(json.dumps({'http_status':error.code}))
except Exception:
    print('{"status":"diagnostic_unavailable"}')
PY
```

В согласованном окне проверки отправить `/start` в своём личном чате один раз и записать время. На действующем SHA сбой SDK в журнале может быть обезличен до `external_diagnostic`. На кандидате по записи `hold_message`/`recovery_menu` видно, что событие дошло, а `hold_notice`/`recovery_menu` с `403` локализует отказ отправки. Отсутствие событий требует проверки подписок и доставки обновлений. Для поддержки MAX передать время, HTTP-метод и `access.denied` через закрытый канал. Секреты, содержимое update и ссылки не нужны.

## 2. Что можно возобновить при закрытом бакете

| Сценарий | Допуск |
| --- | --- |
| Главное меню, помощь, приём существующих оплат | Меню не требует S3. Вебхук Prodamus работает как прежде. Отправка любого меню зависит от MAX. |
| Приватные сохранённые результаты | Действующие кнопки скачивания проверяют владельца. `/postcards_saved` в режиме восстановления показывает последние 10 результатов указанному владельцу. Выдача использует MAX. |
| Статические открытки и пакеты изображений | Первая услуга к восстановлению. Четыре простых существующих шаблона и три сюжета PR №298. Один собственный портрет совершеннолетнего в первой очереди. Новые продажи стандартных пакетов и действующая скидка на три генерации доступны после допуска открыток. Старые счета всех типов сохраняются. |
| Песни | Полный трек может существовать у провайдера отдельно. Старый маршрут выдаёт URL, а превью зависит от legacy-хранилища. Разрешить отдельным этапом после проверки приватного чтения и выдачи существующей задачи. Несохранённые отправки не повторять. |
| Фотосессии, карта желаний, музыкальные открытки, оживление, мультфильмы, Дед Мороз, студия и ручные услуги | Оставить входы видимыми с уведомлением о временной недоступности. Новые оплачиваемые действия и фоновые воркеры этих продуктов остаются приостановлены. Выполненные приватные материалы выдаются по существующему праву. |

Первый допуск открыток ограничен одним собственным фото. Штатные групповые сценарии PR №298 остаются в коде. Перед их возобновлением отдельно утвердить подтверждение полномочий для детей и согласия третьих лиц. Не выдавать заявления пользователя о правах за документальную проверку полномочий.

## 3. Установить кандидат с прежней паузой

Снять защищённый снимок SQLite вместе с очередями и согласованной копией реестра, если он уже используется. Сверить sidecars, `.required`, RAM FSM по журналу оператора, исходные материалы и provider task IDs. Сохранить исходные `.env` и `EnvironmentFile`. Проверить текущий `WorkingDirectory=/root/Bot-Max` и владение файлами без вывода переменных среды. До согласования только `git fetch` безопасен. После согласования временное окно перезапуска отслеживать по [процедуре PR №299](private-media-emergency-transition.md). Не изменять Prodamus и его текущие подписи или вебхук.

```bash
cd /root/Bot-Max
read -r -p 'Проверенный SHA из Draft PR: ' candidate_sha
(
  set -euo pipefail
  [[ "$candidate_sha" =~ ^[0-9a-f]{40}$ ]]
  test "$(git rev-parse HEAD)" = 0d6f5c9957c160664dc9334f7a876426b23d12f9
  git diff --quiet && git diff --cached --quiet || exit 1
  git fetch --no-tags origin refs/heads/release/max-private-postcards
  test "$(git rev-parse FETCH_HEAD)" = "$candidate_sha"
  git merge-base --is-ancestor HEAD "$candidate_sha"
  git switch --detach "$candidate_sha"
  systemctl restart botmax
  systemctl is-active botmax
)
```

Флаги предыдущего этапа на этом рестарте остаются в силе. Сверить SHA, `hold_message`/`hold_notice` и локальный webhook с пустой неподписанной нагрузкой по PR №299. Успех нового меню подтверждается ответом MAX после исправления доступа. Не использовать переключение как тест обхода внешнего отказа.

## 4. Снять общую паузу с ограниченным меню

После подтверждения обычного ответа MAX подготовить последний `EnvironmentFile`. Команды рассчитаны на `/etc/botmax` и drop-in PR №299. При другой установке сначала сверить безопасно текущие пути и порядок файлов, включая сторонние drop-in. Они не должны переопределять флаги ниже. Вначале список услуг пуст. Переключение обоих флагов происходит одним рестартом. Заказов и генераций этот этап не запускает.

```bash
(
  set -euo pipefail
  umask 077
  set -o noclobber
  cat > /etc/botmax/selective-recovery.env <<'ENV'
BOTMAX_EMERGENCY_HOLD=false
BOTMAX_EMERGENCY_POSTCARD_PILOT=false
BOTMAX_SELECTIVE_RECOVERY=true
BOTMAX_RECOVERY_PRODUCTS=
BOTMAX_POSTCARDS_MAX_DELIVERY_VERIFIED=false
BOTMAX_POSTCARDS_PROVIDER_APPROVED=false
ENV
  cat > /etc/systemd/system/botmax.service.d/99-selective-recovery.conf <<'UNIT'
[Service]
EnvironmentFile=/etc/botmax/selective-recovery.env
UNIT
  systemctl daemon-reload
  systemctl restart botmax
  systemctl is-active botmax
)
```

Проверить обычное меню, уведомление у недоступных услуг, собственную уже выданную кнопку скачивания и локальный webhook. `403` следует передать оператору MAX. В этом состоянии заявки и платный AI закрыты и пакет нельзя купить. Уже выданная ссылка Prodamus по своим условиям может быть оплачена. Уведомление об оплате будет обработано один раз без запуска генерации.

## 5. Подготовить фотографии-референсы и разрешить postcards

Нужен оригинальный ZIP владельца по защищённому пути на VPS. Изображения в Git отсутствуют. Установщик сверяет все три SHA-256, создаёт PNG без преобразования, отказывается заменять другой существующий файл. Для используемого в предыдущей инструкции пользователя root:

```bash
cd /root/Bot-Max
install -d -m 0700 /var/lib/botmax-private/newyear-card-references
read -r -p 'Абсолютный путь к оригинальному ZIP: ' original_zip
venv/bin/python -B -m install_newyear_references "$original_zip" \
  --directory /var/lib/botmax-private/newyear-card-references
```

В защищённой конфигурации владельца убедиться, что есть отдельный рабочий реестр, проверенные существующие credentials и Yandex policy из PR №299. Сохранить `PRIVATE_MEDIA_ENABLED=false`. Перед допуском нужно подтвердить точную рабочую доставку MAX обычными средствами, фактические HTTPS-хосты вложений MAX, обработчика и договорные условия маршрута OpenAI с действующим `OPENAI_PROXY_URL`, локализацию/допустимость международной передачи, срок хранения, разрешение на передачу оригинальных референсов провайдеру и текст отдельного согласия. Публичный URL согласия должен содержать полный одобренный текст, контакты, сведения о посредниках и порядок отзыва. Не считать устное согласование или эту инструкцию готовым юридическим документом. При `403` доставка не подтверждена.

Только после этих подтверждений защищённым редактором обновить `/etc/botmax/selective-recovery.env`:

```dotenv
BOTMAX_EMERGENCY_HOLD=false
BOTMAX_EMERGENCY_POSTCARD_PILOT=false
BOTMAX_SELECTIVE_RECOVERY=true
BOTMAX_RECOVERY_PRODUCTS=postcards
BOTMAX_POSTCARDS_MAX_DELIVERY_VERIFIED=true
BOTMAX_POSTCARDS_PROVIDER_APPROVED=true
BOTMAX_POSTCARDS_CONSENT_URL=<утверждённый_https_URL_отдельного_согласия>
BOTMAX_POSTCARDS_CONSENT_VERSION=<версия_утверждённого_текста>
BOTMAX_POSTCARDS_MAX_MEDIA_HOSTS=<точные_проверенные_имена_хостов_MAX_через_запятую>
NEWYEAR_CARD_REFERENCES_DIR=/var/lib/botmax-private/newyear-card-references
PRIVATE_MEDIA_ENABLED=false
PRIVATE_MEDIA_PRODUCTS=postcards
PRIVATE_MEDIA_READ_ONLY=false
```

Выставление `STORE_VERIFIED` и `Yandex controls verified` выполняется существующей процедурой, имена настроек `PRIVATE_MEDIA_STORAGE_VERIFIED` и `PRIVATE_MEDIA_YANDEX_CONTROLS_VERIFIED`. Сначала оставить привязку `PRIVATE_MEDIA_PILOT_USER_ID` к администратору, если используется операторский допуск. Убирать это ограничение для клиентов можно отдельным согласованным решением после проверки, а не случайным удалением флага. Применить настройки `systemctl restart botmax && systemctl is-active botmax`. Платный запрос ради репетиции этого PR не выполнялся. Пользоваться уже проверенными результатами хранения PR №299, повторяя только затронутые изменениями условия.

Вход через «Открытки» или `/postcards`. Разовое согласие проверяется до загрузки файла из MAX, фиксируются владелец, версия, URL и время. Фото поступает только с утверждённого HTTPS-хоста MAX, сохраняется в закрытом S3, передаётся разрешённому OpenAI как байты. Подпись рисуется локально. PNG из ZIP читается локально и передаётся как последняя стилёвая ссылка в Multipart без перекодирования. Для пути восстановления требуется ответ OpenAI с inline-изображением. Публичные URL и сторонние редиректы для результата исключены. Повторная выдача опирается на private ref и штатную проверку владельца.

Кредит списывается после сохранения результата, атомарно с регистрацией готовой открытки. При MAX `403` до подтверждения сообщения о запуске фото не читается. При отказе после фиксации результата пользователь может получить ту же открытку через `/postcards_saved`, когда MAX восстановит доступ. Новая платная попытка не запускается для операции с неопределённым исходом. Реестр попыток связывает данные с прежним владельцем, но не содержит исходного URL, текста поздравления или байтов фото. Отзыв `/postcards_revoke` запрещает дальнейшее использование данного согласия. Заявления об удалении уже сохранённых копий обрабатываются отдельно по действующему порядку поддержки.

## 6. Восстановление существующих заказов и откат записи

- **Оплаченная фотосессия.** Сохранить исходные `paid`/`queued`, ссылку и стиль. Проверить доступность исходника через разрешённый MAX-маршрут. При уже сохранённом кадре работать с ним по процедуре PR №299. Повторно запросить исходное фото у владельца, только если ссылка истекла и защищённый маршрут приёма уже разрешён. Продолжить только в рамках прежнего заказа и после проверки пути `photosession` через private S3 и MAX.
- **Ручной мультфильм.** Сохранить FSM, исходный заказ, архивы кадров и все `provider_id`/`task_id`/`job_id`. Сверить сохранённые ID с провайдером только чтением. При потерянном ответе без ID сначала сверить историю и признаки `submitting`. Новый платный POST и сброс статуса вручную исключить. HeyGen/PiAPI/Kling остаются закрыты до подтверждения приватного маршрута, срока доступа, полномочий и восстановления копий.
- **Приватный результат готов, а отправка отказана.** Результат и debit сохраняются. Следующая попытка выдачи выполняется владельцем штатной кнопкой после восстановления доступа MAX. Никаких альтернативных доменов, аккаунтов или адресатов.
- **Остановка отдельных открыток.** В последнем EnvironmentFile очистить `BOTMAX_RECOVERY_PRODUCTS`, выставить `BOTMAX_POSTCARDS_MAX_DELIVERY_VERIFIED=false`, `PRIVATE_MEDIA_PRODUCTS=` и `PRIVATE_MEDIA_READ_ONLY=true`. Оставить `BOTMAX_SELECTIVE_RECOVERY=true`, пустой список и выполнить один согласованный рестарт. Меню и читатель остаются на кандидате, если MAX доступен. `BOTMAX_EMERGENCY_HOLD=true` сохраняется как резервное полное ограничение по отдельному решению. Откат только к коду PR №299 требует такого флага, поскольку тот код не знает о выборочном режиме. Реестр, `.required`, SQLite sidecars, рабочую БД, настройки S3 и существующие private refs сохранить.
