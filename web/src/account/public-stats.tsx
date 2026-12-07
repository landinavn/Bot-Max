import { useEffect, useState } from "react";
import { products } from "../catalog.ts";
import { ApiError, errorMessage } from "./api.ts";
import type { AccountApi } from "./api.ts";

type Period = "day" | "week" | "month";
type Counts = { opens: number; max_clicks: number; click_rate: number | null };
type Group = Counts & { key: string };
type Report = {
  start: string; end: string; period: Period; total: Counts;
  periods: Group[]; services: Group[]; sources: Group[]; campaigns: Group[]; destinations: Group[];
};

const serviceNames: Record<string, string> = {
  ...Object.fromEntries(products.map(product => [product.id, product.name])),
  "photosessions-new-year": "Новогодние фотосессии", general: "Открыть бота",
};
const sourceNames: Record<string, string> = {
  yandex_paid: "Реклама Яндекса", google_paid: "Реклама Google", other_paid: "Другая платная реклама",
  yandex_organic: "Поиск Яндекса", google_organic: "Поиск Google", social: "Соцсети и мессенджеры",
  email: "Рассылки", referral: "Другие сайты", internal: "Внутренние переходы", direct: "Без метки и реферера",
  other_campaign: "Другие UTM-метки",
};
const campaignNames: Record<string, string> = { none: "Без метки кампании", other: "Прочие кампании" };
const number = new Intl.NumberFormat("ru-RU");
const percent = new Intl.NumberFormat("ru-RU", { style: "percent", maximumFractionDigits: 1 });
const rate = (value: number | null) => value === null ? "—" : percent.format(value);
const dateLabel = (iso: string) => iso.split("-").reverse().join(".");

function Breakdown({ title, rows, label, clicksOnly = false }: {
  title: string; rows: Group[]; label: (key: string) => string; clicksOnly?: boolean;
}) {
  if (!rows.length) return null;
  return <section className="account-stack"><h3>{title}</h3>
    <div className="site-stats-scroll" role="region" aria-label={title} tabIndex={0}>
      <table className="site-stats-table">
        <thead><tr><th scope="col">Строка отчёта</th>{!clicksOnly && <th scope="col">Открытия</th>}
          <th scope="col">Переходы в MAX</th>{!clicksOnly && <th scope="col">Переходы / открытия</th>}</tr></thead>
        <tbody>{rows.map(row => <tr key={row.key}><th scope="row">{label(row.key)}</th>
          {!clicksOnly && <td>{number.format(row.opens)}</td>}
          <td>{number.format(row.max_clicks)}</td>{!clicksOnly && <td>{rate(row.click_rate)}</td>}</tr>)}</tbody>
      </table>
    </div>
  </section>;
}

export function PublicStatsPanel({ api }: { api: AccountApi }) {
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [period, setPeriod] = useState<Period>("day");
  const [data, setData] = useState<Report>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let mounted = true;
    api.siteStats<Report>().then(report => { if (mounted) setData(report); }).catch(failure => {
      if (mounted && (!(failure instanceof ApiError) || ![401, 404].includes(failure.status ?? 0))) {
        setError("Статистика сайта недоступна.");
      }
    });
    return () => { mounted = false; };
  }, [api]);
  if (!data && !error) return null;

  async function load() {
    setBusy(true);
    setError("");
    try {
      const params = new URLSearchParams({ period });
      if (start) params.set("start", start);
      if (end) params.set("end", end);
      setData(await api.siteStats<Report>(params.toString()));
    } catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }

  return <section className="account-card account-stack" aria-label="Статистика сайта">
    <h2>Статистика сайта</h2>
    <p>Открытия страниц и переходы в MAX. Периоды указаны по Москве.</p>
    <form className="site-stats-filters" onSubmit={event => { event.preventDefault(); void load(); }}>
      <label className="account-field">С<input type="date" value={start} onChange={event => setStart(event.target.value)} /></label>
      <label className="account-field">По<input type="date" value={end} min={start || undefined} onChange={event => setEnd(event.target.value)} /></label>
      <label className="account-field">Группировка<select value={period} onChange={event => setPeriod(event.target.value as Period)}>
        <option value="day">По дням</option><option value="week">По неделям</option><option value="month">По месяцам</option>
      </select></label>
      <button className="button" disabled={busy || Boolean(start) !== Boolean(end)}>Обновить</button>
    </form>
    {error && <p role="alert" className="account-error">{error}</p>}
    {data && <>
      <p>{dateLabel(data.start)} — {dateLabel(data.end)} · Открытия — <strong>{number.format(data.total.opens)}</strong> ·
        Переходы в MAX — <strong>{number.format(data.total.max_clicks)}</strong> · Отношение — <strong>{rate(data.total.click_rate)}</strong>.</p>
      <p className="small-note">Учитываются события, в том числе повторные открытия и клики. Один экран может дать несколько переходов в MAX.</p>
      <Breakdown title="По времени" rows={data.periods} label={dateLabel} />
      <Breakdown title="Страницы услуг" rows={data.services} label={key => serviceNames[key] ?? key} />
      <Breakdown title="Источники" rows={data.sources} label={key => sourceNames[key] ?? key} />
      <Breakdown title="Кампании" rows={data.campaigns} label={key => campaignNames[key] ?? key} />
      <Breakdown title="Переходы по услугам со всех страниц" rows={data.destinations} clicksOnly label={key => serviceNames[key] ?? key} />
    </>}
  </section>;
}
