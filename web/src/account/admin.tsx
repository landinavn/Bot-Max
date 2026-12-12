import { useState } from "react";
import type { AccountApi } from "./api.ts";
import { errorMessage } from "./api.ts";
import { Notice } from "./panels.tsx";
import { OperatorFulfillment, productLabels } from "./fulfillment.tsx";
import { PublicStatsPanel } from "./public-stats.tsx";
import siteAttribution from "../../content/max-attribution.json" with { type: "json" };

type PurchaseSummary = {
  buyers: number;
  repeat_buyers: number;
  sales: number;
  amount_kopecks: number;
  average_kopecks: number | null;
};

type Report = {
  max_users: number;
  web_accounts: number;
  linked: number;
  can_fulfill: boolean;
  totals: PurchaseSummary;
  channels: ({ channel: string } & PurchaseSummary)[];
  sales: { channel: string; product: string; sales: number; buyers: number; amount_kopecks: number }[];
  service_jobs: { product: string; stage: string; count: number }[];
  max_orders: { product: string; stage: string; count: number }[];
  open_payment_reviews: { source: string; count: number }[];
  web_refunds: { pending: number; confirmed: number; amount_kopecks: number } | null;
  max_acquisition?: { source: string; sales: number; amount_kopecks: number }[];
  after_confirmed_refunds?: { channel: string; amount_kopecks: number }[];
  image_refunds?: { channel: string; pending: number; confirmed: number; amount_kopecks: number }[] | null;
  max_studio_costs: { jobs: number; reconciled: number; usd_micros: number | null } | null;
  media_lifecycle?: { files: number; deleted: number; manual_holds: number; errors: number; confirmed_freed_bytes: number;
    scheduler: { observed: number; mode: string; eligible: number; unsupported: number; main_verified: number; private_verified: number } | null } | null;
};

const labels: Record<string, string> = {
  credits: "Генерации изображений", postcards: "Пакеты открыток", photo: "Нейрофотосессии",
  audio: "Песни", musical: "Музыкальные открытки", cartoon: "Мульт-открытки", animation: "Оживление фото",
  ded_moroz: "Дед Мороз", song_short: "Короткие песни", song_full: "Песни в подарок",
  musical_direct: "Самостоятельные музыкальные открытки", musical_upsell: "Песни к готовым открыткам",
};
const stages: Record<string, string> = {
  review: "Подготовка текста", checkout: "Оформление", queued: "В очереди", submitting: "Отправка провайдеру",
  polling: "Проверка результата", held: "Требуется сверка", ready: "Готово", failed: "Ошибка провайдера",
  draft: "Черновик", pending: "Ожидает оплаты", paid: "Оплачено", manual: "Ручная обработка", completed: "Выполнено",
  cancelled: "Отменено", running: "В работе", unknown: "Результат уточняется", blocked: "Приостановлено", other: "Прочее",
};
const money = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB" });
const acquisitionLabels: Record<string, string> = {
  ...Object.fromEntries(Object.entries(siteAttribution.sources).map(([source, label]) => ["site_" + source, label])),
  vk_ads: "Реклама ВКонтакте", yandex_ads: "Реклама Яндекса", yandex_newyear: "Новогодняя реклама Яндекса",
  vk_posts: "Публикации ВКонтакте", dzen_posts: "Публикации Дзена", youtube: "YouTube",
  unmarked: "Вход без метки", unknown: "Источник неизвестен",
};

export function AdminReport({ api }: { api: AccountApi }) {
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [data, setData] = useState<Report>();
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function load() {
    setBusy(true); setData(undefined); setError("");
    try {
      const current = start && end ? new URLSearchParams({
        start: String(Date.parse(start + "T00:00:00+03:00") / 1000),
        end: String(Date.parse(end + "T00:00:00+03:00") / 1000 + 86400),
      }).toString() : "";
      setData(await api.adminGet<Report>(current));
      setQuery(current);
    } catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }
  return <div className="account-stack"><PublicStatsPanel api={api} /><section className="account-card account-stack">
    <h2>Продажи и заказы</h2>
    <form className="account-form" onSubmit={event => { event.preventDefault(); void load(); }}>
      <label className="account-field">С<input type="date" value={start} onChange={event => setStart(event.target.value)} /></label>
      <label className="account-field">По<input type="date" value={end} min={start || undefined} onChange={event => setEnd(event.target.value)} /></label>
      <button className="button" disabled={busy || Boolean(start) !== Boolean(end)}>Показать отчёт</button>
    </form>
    {error && <p role="alert" className="account-error">{error}</p>}
    {data && <>
      <p>Пользователи MAX — {data.max_users}. Аккаунты Web — {data.web_accounts}. Привязано — {data.linked}.</p>
      <h3>Подтверждённые продажи</h3>
      {data.sales.length ? <ul>
        {data.sales.map(row => <li key={row.channel + row.product}>
          {row.channel === "max" ? "MAX" : "Web"} · {labels[row.product] ?? row.product} · {row.sales} продаж · {money.format(row.amount_kopecks / 100)}
        </li>)}
      </ul> : <Notice>За этот период подтверждённых продаж нет.</Notice>}
      {data.totals.sales > 0 && <p>Всего — {data.totals.sales} продаж на {money.format(data.totals.amount_kopecks / 100)}.
        Покупателей — {data.totals.buyers}, повторно купили за период — {data.totals.repeat_buyers}.
        Средний чек — {money.format((data.totals.average_kopecks ?? 0) / 100)}.</p>}
      {data.channels.map(channel => <p key={channel.channel}>{channel.channel === "max" ? "MAX" : "Web"} ·
        Покупателей — {channel.buyers}, повторно купили за период — {channel.repeat_buyers}.
        Средний чек — {money.format((channel.average_kopecks ?? 0) / 100)}.</p>)}
      <a className="text-link" href={"/api/v1/admin/commerce.csv" + (query ? "?" + query : "")} download>Скачать CSV</a>
      {data.web_refunds && <><h3>Возвраты Web</h3>
        <p>Подтверждено за период — {data.web_refunds.confirmed} на {money.format(data.web_refunds.amount_kopecks / 100)}.
          Ожидают сверки — {data.web_refunds.pending}.</p></>}
      {!!data.image_refunds?.length && <><h3>Возвраты пакетов изображений</h3>
        {data.image_refunds.map(row => <p key={row.channel}>{row.channel === "max" ? "MAX" : "Web"} ·
          Подтверждено за период — {row.confirmed} на {money.format(row.amount_kopecks / 100)}.
          Ожидают сверки — {row.pending}.</p>)}</>}
      {!!data.after_confirmed_refunds?.length &&
        (data.totals.sales > 0 || data.after_confirmed_refunds.some(row => row.amount_kopecks !== 0)) && <>
        <h3>Продажи за вычетом подтверждённых возвратов</h3>
        {data.after_confirmed_refunds.map(row => <p key={row.channel}>{row.channel === "max" ? "MAX" : "Web"} ·
          {money.format(row.amount_kopecks / 100)}</p>)}
      </>}
      {!!data.max_acquisition?.length && <>
        <h3>Продажи MAX по источнику первого входа</h3>
        <ul>{data.max_acquisition.map(row => <li key={row.source}>{acquisitionLabels[row.source] ?? acquisitionLabels.unknown} ·
          {row.sales} · {money.format(row.amount_kopecks / 100)}</li>)}</ul>
      </>}
      {data.max_studio_costs && <><h3>Расходы Мультстудии MAX</h3>
        <p>Сверено заданий — {data.max_studio_costs.reconciled} из {data.max_studio_costs.jobs}.
          {data.max_studio_costs.usd_micros === null ? " Сумма пока не подтверждена." :
            ` По сверенным заданиям — ${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 6 }).format(data.max_studio_costs.usd_micros / 1e6)} USD.`}</p></>}
      <h3>Открытые платёжные сверки</h3>
      {data.open_payment_reviews.length ? <ul>{data.open_payment_reviews.map(entry => <li key={entry.source}>
        {entry.source === "unknown" ? "Канал уточняется" : entry.source === "max" ? "MAX" : "Web"} · {entry.count}
      </li>)}</ul> : <p>Открытых сверок нет.</p>}
      {data.media_lifecycle && <>
        <h3>Хранение медиа</h3>
        <p>В хранении — {data.media_lifecycle.files}. Подтверждённо удалено — {data.media_lifecycle.deleted}.</p>
        <p>Учтено освобождённых байт — {data.media_lifecycle.confirmed_freed_bytes}.
          Удержания — {data.media_lifecycle.manual_holds}. Сбои и повторы — {data.media_lifecycle.errors}.</p>
        {data.media_lifecycle.scheduler && <>
          <p>Очередь — {data.media_lifecycle.scheduler.eligible}. Без подтверждённого способа удаления — {data.media_lifecycle.scheduler.unsupported}.</p>
          <p>Последний сеанс — {data.media_lifecycle.scheduler.mode}.
            Основной бакет — {data.media_lifecycle.scheduler.main_verified ? "проверен" : "без подтверждения"}.
            Приватный бакет — {data.media_lifecycle.scheduler.private_verified ? "проверен" : "без подтверждения"}.</p>
        </>}
      </>}
      {data.service_jobs.length > 0 && <>
        <h3>Состояние Web-заказов</h3>
        <ul>{data.service_jobs.map(row => <li key={row.product + row.stage}>
          {labels[row.product] ?? productLabels[row.product] ?? row.product} · {stages[row.stage] ?? row.stage} · {row.count}
        </li>)}</ul>
      </>}
      {data.max_orders.length > 0 && <>
        <h3>Состояние MAX-заказов</h3>
        <ul>{data.max_orders.map(row => <li key={row.product + row.stage}>
          {labels[row.product] ?? row.product} · {stages[row.stage] ?? row.stage} · {row.count}
        </li>)}</ul>
      </>}
      {data.can_fulfill && <OperatorFulfillment api={api} />}
    </>}
  </section></div>;
}
