# Privacy 1.0C — Web Consent API

Префикс `/api/v1/account/privacy`. API использует Privacy Core и действующую сессию Web Auth. В этом этапе маршруты работают только с явно внедрёнными синтетическими данными. [OpenAPI 1.0C](privacy-web-openapi.json)

| Метод и путь | Действие |
| --- | --- |
| `GET /status` | Собственные статусы восьми категорий, доступность изменения, применимый scope и ссылка на версию для отзыва |
| `GET /documents` | Метаданные активных версий на русском языке |
| `GET /documents/{document_id}` | Точный текст, SHA-256, версия и статус. Ушедшая версия доступна при наличии события этого аккаунта. Draft и approved скрыты |
| `POST /challenge` | До 180 секунд на явное действие для точных `id`, `version` и `sha256` документа |
| `POST /decision` | Потребление challenge с подтверждением или отказом. Ответ включает историческую квитанцию и актуальный статус |
| `POST /withdraw` | Потребление challenge с действием `revoke` по приоритетной очереди |
| `GET /history` | Собственные Web-события от новых к старым. `limit` от 1 до 50, по умолчанию 20. `before` содержит `next_before` из предыдущего ответа |
| `GET /deletion-info` | Информация для обращения в поддержку. Создание и исполнение заявки относятся к Privacy 1.1 |

## Авторизация и изоляция

Субъект берётся из `current_account` и строится по внутреннему UUID Web-аккаунта. Тело, query и заголовки не выбирают субъекта. Указание посторонних полей в теле или параметрах отклоняется. Query открыт только для пагинации истории, повторяющиеся ключи отклоняются. Курсор — непрозрачная квитанция из истории того же субъекта. UUID другого аккаунта даёт отказ. Ответы не содержат session cookie, MAX ID, email или внутренний SQLite номер события.

Для чтения проверяется действующая сессия и точный `Origin`, если браузер его передал. Для POST требуются точный `Origin`, `Content-Type: application/json` и `X-CSRF-Token`, полученный через обычный Web Auth для текущей сессии. Общее middleware ограничивает размер тела и отклоняет повторяющиеся защищённые cookies. Атрибуты cookie наследуются от Web Auth, в том числе `HttpOnly`, `Secure` в production, `SameSite=Lax`. Все ответы API помечены `Cache-Control: no-store`.

Для изменений сессия проверяется при входе в маршруте и при начале queued job перед доступом к SQLite Privacy. Проверка и commit выполняются в отдельных базах. Отзыв сессии после последней успешной проверки может пересекаться с уже принятой командой. Термины, документы и токены не записываются в диагностику. При включении маршрутов применяется общий безопасный фильтр структурированных логов.

## Категории и пример запроса

Глобальные Web-изменения доступны для персональных данных, оферты, рекламных сообщений и аналитики браузера. Для оферты используются `accept` и `decline`. Отзыв оферты не поддерживается. Для остальных трёх используются `grant`, `decline` и `revoke`.

Фото пользователя, разрешение другого взрослого, полномочия представителя ребёнка и публикация портфолио имеют статусы и документы. Изменения возвращают `access_denied`, пока не появится доверенная проверка Web order/material ownership. Сервер сам выбирает `global/general` или `global/browser_analytics`. Ввод scope и ID материалов в запросах запрещён. Офлайн-конверсии MAX имеют отдельный purpose и отдельного субъекта.

1. Получить метаданные и точный текст через `/documents`. Интерфейс показывает возвращённый текст целиком. Получение документа не создаёт решения. API не устанавливает, читал ли пользователь текст.
2. Запросить challenge после явного выбора действия. Ниже тело запроса для рекламного согласия.

```json
{
  "permission": "marketing_messages",
  "action": "grant",
  "document": {
    "id": "9d5ed15b-e7e8-4815-be6e-268df87a17c9",
    "version": "TEST-1",
    "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
}
```

3. Передать токен из ответа в `POST /decision` телом `{"challenge":"<uuid из ответа>"}`. После потери ответа повторить эту же команду с тем же токеном. `replayed` отличает историческую квитанцию, а `current` отражает действующее разрешение на момент ответа.

```json
{
  "receipt": {
    "id": "bf552375-bac3-49f5-9d14-4f8935ed2ef1",
    "permission": "marketing_messages",
    "scope": {"kind":"global","purpose":"general"},
    "action": "grant",
    "document": {
      "id": "9d5ed15b-e7e8-4815-be6e-268df87a17c9",
      "version": "TEST-1",
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    "occurred_at": "2026-11-28T18:00:00Z",
    "channel": "web"
  },
  "replayed": true,
  "current": {
    "permission": "marketing_messages",
    "scope": {"kind":"global","purpose":"general"},
    "state": "withdrawn",
    "allowed": false,
    "can_decide": true,
    "last_action": "revoke",
    "withdraw_document": {
      "permission": "marketing_messages",
      "id": "9d5ed15b-e7e8-4815-be6e-268df87a17c9",
      "version": "TEST-1",
      "language": "ru",
      "status": "active",
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  }
}
```

4. Для отзыва получить `withdraw_document` из своего статуса, показать принадлежавшую аккаунту версию, создать challenge с `action: "revoke"` и передать его в `POST /withdraw`. Историческая версия принимается по правилам Privacy Core. Истёкший неиспользованный, вытесненный новым решением или ссылающийся на сменившуюся версию challenge не даёт нового разрешения. Известная квитанция повторяется после перезапуска, пока существует запись challenge. После штатной очистки старых challenge актуальное состояние доступно через статус и историю.

Аккаунт, вход, покупка и MAX Linking не создают consent-событий. Linking оставляет субъекты и историю раздельными. Web-отзыв не регистрирует MAX-отзыв и не меняет entitlement.

## Ошибки

Формат `{"error":{"code":"…"}}`. Общие ограничения Web Auth также могут возвращать `body_too_large`, `json_required`, `host_denied` и ошибку хранилища сессий.

| Код | HTTP | Смысл |
| --- | ---: | --- |
| `unauthenticated` | 401 | Сессия отсутствует, истекла или отозвана |
| `origin_denied`, `csrf_denied` | 403 | Запрос отклонён общей защитой браузера |
| `invalid_request` | 400, 422 | Нарушение контракта данных или защищённых cookies |
| `access_denied` | 403, 404 | Чужой challenge, недоступный scope, более новое решение или закрытая версия |
| `challenge_expired`, `document_changed` | 409 | Повторно показать актуальные данные и получить новый challenge |
| `rate_limited` | 429 | Лимит challenge или переполненная обычная очередь |
| `privacy_unavailable` | 503 | Backend отсутствует, целостность или доступность не подтверждена |
| `withdrawal_unconfirmed` | 503 | Отзыв не подтверждён. Сверить статус и историю, при необходимости повторить тот же токен или обратиться в поддержку |

Контракт экспортируется без SQLite и SMTP командой `python -m web_api.openapi --privacy docs/privacy-web-openapi.json`. [Будущая страница](privacy-web-ux.md) · [Граница рабочего владельца](privacy-web-owner-contract.md)
