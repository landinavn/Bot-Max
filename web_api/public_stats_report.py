"""Owner report served on a root-only Unix socket via SSH forwarding."""

from datetime import date, timedelta
from html import escape
import os
import sqlite3

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse
from starlette.routing import Route

from .public_stats import PublicStats, keep_since, moscow_today


PERIODS = {'day': 'По дням', 'week': 'По неделям', 'month': 'По месяцам'}
HOST_HEADERS = (['127.0.0.1:4189'], ['localhost:4189'], ['localhost'])
SECTIONS = {'periods': 'По времени', 'services': 'Страницы услуг', 'sources': 'Источники',
            'campaigns': 'Рекламные кампании', 'destinations': 'Переходы по услугам со всех страниц'}
LABELS = {'postcards': 'Открытки', 'vision-board': 'Карты желаний', 'photosessions': 'Фотосессии',
          'photosessions-new-year': 'Новогодние фотосессии', 'musical-postcards': 'Музыкальные открытки',
          'songs': 'Песни', 'animation': 'Оживление фото', 'cartoons': 'Мульт-открытки', 'ded-moroz': 'Дед Мороз',
          'multstudio': 'Мультстудия', 'custom-order': 'Индивидуальный заказ', 'general': 'Открыть бота',
          'yandex_paid': 'Реклама Яндекса', 'yandex_organic': 'Поиск Яндекса', 'google_paid': 'Реклама Google',
          'google_organic': 'Поиск Google', 'other_paid': 'Другая платная реклама', 'social': 'Соцсети и мессенджеры',
          'email': 'Рассылки', 'other_campaign': 'Другие UTM-метки', 'referral': 'Другие сайты',
          'internal': 'Внутренние переходы', 'direct': 'Без метки и реферера', 'none': 'Без метки кампании',
          'other': 'Прочие кампании'}
HEADERS = {'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex, nofollow', 'X-Content-Type-Options': 'nosniff',
           'Referrer-Policy': 'no-referrer', 'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; "
           "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"}
STYLE = """
body{font:1rem/1.5 system-ui,sans-serif;color:#231c23;background:#fffaf6;margin:0 auto;padding:1rem;max-width:65rem}
form{display:flex;flex-wrap:wrap;gap:.8rem;align-items:end}label{display:grid;gap:.25rem}
input,select,button{font:inherit;padding:.45rem;background:white;border:1px solid #736574;border-radius:.4rem}
button{cursor:pointer;background:#402540;color:white}.table{overflow-x:auto}table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:.45rem;border-bottom:1px solid #dfd6dc}td{white-space:nowrap}h1{font-size:clamp(1.6rem,4vw,2.4rem)}
"""


def rate(value):
    return '—' if value is None else f'{value * 100:.1f}'.replace('.', ',') + ' %'


def breakdown(title, rows, clicks_only):
    if not rows:
        return ''
    columns = '<th>Переходы в MAX</th>' if clicks_only else '<th>Открытия</th><th>Переходы в MAX</th><th>Переходы / открытия</th>'
    lines = []
    for row in rows:
        key = escape(LABELS.get(row['key'], row['key']))
        clicks = f'<td>{row["max_clicks"]}</td>'
        values = clicks if clicks_only else f'<td>{row["opens"]}</td>{clicks}<td>{rate(row["click_rate"])}</td>'
        lines.append(f'<tr><th scope="row">{key}</th>{values}</tr>')
    return f'<h2>{title}</h2><div class="table"><table><thead><tr><th>Категория</th>{columns}</tr></thead><tbody>{"".join(lines)}</tbody></table></div>'


def html(report=None, message='', status=200):
    body = f'<p role="alert">{message}</p>' if message else ''
    if report:
        start, end, period = (report[key] for key in ('start', 'end', 'period'))
        options = ''.join(f'<option value="{key}"{" selected" if key == period else ""}>{label}</option>' for key, label in PERIODS.items())
        total = report['total']
        body = f'''<form method="get"><label>С<input type="date" name="start" value="{start}" required></label>
<label>По<input type="date" name="end" value="{end}" required></label><label>Группировка<select name="period">{options}</select></label>
<button>Показать</button></form><p><strong>{total['opens']}</strong> открытий · <strong>{total['max_clicks']}</strong> переходов в MAX ·
переходы / открытия — <strong>{rate(total['click_rate'])}</strong></p><p>Московское время. События включают повторные открытия и клики.</p>'''
        body += ''.join(breakdown(title, report[key], key == 'destinations') for key, title in SECTIONS.items())
    return HTMLResponse(f'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Статистика сайта</title><style>{STYLE}</style></head><body><main><h1>Статистика app.wish-bot.ru</h1>{body}</main></body></html>''',
                        status_code=status, headers=HEADERS)


def create_report(path=None):
    store = PublicStats(path or os.environ['WISH_PUBLIC_STATS_DATABASE'])

    async def report(request):
        if (request.headers.getlist('host') not in HOST_HEADERS
                or request.headers.get('sec-fetch-site') == 'cross-site'):
            return html(message='Доступ через локальный SSH-туннель.', status=403)
        query = request.query_params
        keys = [key for key, _ in query.multi_items()]
        if set(keys) - {'start', 'end', 'period'} or len(keys) != len(set(keys)) or len(request.scope['query_string']) > 150:
            return html(message='Некорректные параметры отчёта.', status=400)
        today = moscow_today()
        try:
            start = date.fromisoformat(query['start']) if 'start' in query else max(keep_since(today), today - timedelta(days=29))
            end = date.fromisoformat(query['end']) if 'end' in query else today
            data = await run_in_threadpool(store.report, start, end, query.get('period', 'day'))
        except ValueError:
            return html(message='Выберите период в пределах последних 180 дней.', status=422)
        except sqlite3.Error:
            return html(message='База статистики пока недоступна.', status=503)
        return html(report=data)

    return Starlette(routes=[Route('/', report, methods=['GET'])])
