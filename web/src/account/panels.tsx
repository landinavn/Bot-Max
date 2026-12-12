import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { errorMessage } from "./api.ts";
import type { AccountApi } from "./api.ts";
import { legalTitles } from "../site.ts";
import { requestLabels } from "./fixtures.ts";
import type { RequestFixture } from "./fixtures.ts";
import { orderStates, rightSources, unitLabels, workContent, workStates, workTypes } from "./data.ts";
import type { Entitlements, Order, Product, Right, Work } from "./data.ts";
import { DataQuery } from "./query.tsx";
import type { Navigate } from "./preview.tsx";

export function Notice({ children }: { children: React.ReactNode }) {
  return <p className="account-note">{children}</p>;
}

export function Status({ children }: { children: React.ReactNode }) {
  return <span className="account-status">{children}</span>;
}

export type PaymentLink = {
  state: string;
  payment_flow: "prodamus" | "prodamus_mock";
  payment_url: string | null;
};

export function ProdamusLink({ checkout }: { checkout: PaymentLink }) {
  if (checkout.payment_flow !== "prodamus" || checkout.state !== "pending" || !checkout.payment_url) return null;
  let url: URL;
  try { url = new URL(checkout.payment_url); }
  catch { return null; }
  if (url.protocol !== "https:" || url.username || url.password) return null;
  return <a className="button" href={url.href} rel="noreferrer" referrerPolicy="no-referrer">Перейти к оплате</a>;
}

export function SectionTitle({ title, link, label, navigate }: { title: string; link?: string; label?: string; navigate?: Navigate }) {
  return <div className="account-section-title"><h2>{title}</h2>
    {link && <a className="text-link" href={link} onClick={navigate?.(link)}>{label}</a>}
  </div>;
}

function useMediaTime(deadline: Work["available_until"]) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!deadline || deadline * 1000 <= Date.now()) return;
    const timer = window.setInterval(() => {
      const observed = Date.now();
      setNow(observed);
      if (observed >= deadline * 1000) window.clearInterval(timer);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [deadline]);
  return deadline ? Math.max(0, Math.ceil((deadline * 1000 - Math.max(now, Date.now())) / 1000)) : null;
}

const moscowTime = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", dateStyle: "medium", timeStyle: "short",
});

function WorkTile({ work, onOpen }: { work: Work; onOpen: (work: Work) => void }) {
  const [broken, setBroken] = useState(false);
  const seconds = useMediaTime(work.available_until);
  const available = work.content_available && seconds !== 0;
  return <article className="account-work">
    {work.kind === "image" && available && !broken
      ? <img className="account-work-cover" src={workContent(work.id)} alt="" width="480" height="300" loading="lazy"
          referrerPolicy="no-referrer" onError={() => setBroken(true)} />
      : <div className="account-work-cover account-work-placeholder" aria-hidden="true">✧</div>}
    <div className="account-work-copy">
      <small>{workTypes[work.type]}</small>
      <h3>{work.title}</h3>
      <Status>{seconds === 0 ? "Срок скачивания истёк" : workStates[work.state]}</Status>
      {available && work.available_until && <small>
        Скачать до {moscowTime.format(work.available_until * 1000)} МСК
      </small>}
      <button className="text-link" onClick={() => onOpen(work)} aria-label={`Открыть работу «${work.title}»`}>Открыть</button>
    </div>
  </article>;
}

function WorkMedia({ work }: { work: Work }) {
  const [play, setPlay] = useState(false);
  const [failed, setFailed] = useState(false);
  const player = useRef<HTMLMediaElement | null>(null);
  const seconds = useMediaTime(work.available_until);
  useEffect(() => {
    const active = player.current;
    return () => {
      if (!active) return;
      active.pause();
      active.removeAttribute("src");
      active.load();
    };
  }, [play, seconds === 0]);
  if (seconds === 0) return <Notice>Срок скачивания этой работы истёк. Если вы сохранили её, можно загрузить файл повторно.</Notice>;
  if (!work.content_available || failed) return <Notice>Материал сейчас недоступен.</Notice>;
  const source = workContent(work.id);
  if (work.kind === "image") {
    return <>
      <img src={source} alt={`Тестовая иллюстрация «${work.title}»`}
        referrerPolicy="no-referrer" onError={() => setFailed(true)} />
      <a className="text-link" href={source.replace(/\/content$/, "/download")}
        download>{work.type === "postcards" ? "Скачать открытку" : "Скачать изображение"}</a>
    </>;
  }
  if (!play) return <div className="account-actions">
    <button className="button secondary" onClick={() => setPlay(true)}>
      {work.kind === "audio" ? "Открыть аудиоплеер" : "Открыть видеоплеер"}
    </button>
    <a className="text-link" href={source.replace(/\/content$/, "/download")} download>
      {work.kind === "audio" ? "Скачать песню" : "Скачать видео"}
    </a>
  </div>;
  const properties = {
    ref: (node: HTMLMediaElement | null) => { if (node) player.current = node; },
    controls: true, preload: "none", src: source, onError: () => setFailed(true),
  };
  return work.kind === "audio"
    ? <audio {...properties} aria-label="Тестовое аудио" />
    : <video {...properties} aria-label="Тестовое видео" />;
}

function WorkAvailability({ work }: { work: Work }) {
  const seconds = useMediaTime(work.available_until);
  if (!work.content_available || !work.available_until || !seconds) return null;
  const remaining = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
  return <p>Скачайте и сохраните работу до {moscowTime.format(work.available_until * 1000)} МСК.
    Осталось <span role="timer">{remaining.map(part => String(part).padStart(2, "0")).join(":")}</span>.</p>;
}

function WorkDialog({ api, preview, close }: { api: AccountApi; preview: Work; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const load = useCallback(() => api.work(preview.id), [api, preview.id]);
  useEffect(() => {
    const prev = document.activeElement;
    const element = dialog.current;
    element?.showModal();
    return () => {
      element?.close();
      if (prev instanceof HTMLElement && prev.isConnected) prev.focus();
    };
  }, []);
  return <dialog className="account-dialog" ref={dialog} onClose={close} aria-labelledby="work-title">
    <div className="account-section-title">
      <h2 id="work-title">{preview.title}</h2>
      <button type="button" onClick={close} className="text-link">Закрыть просмотр</button>
    </div>
    <DataQuery load={load}>{work => <><WorkAvailability work={work} /><WorkMedia work={work} /></>}</DataQuery>
  </dialog>;
}

export function WorkList({ api, works, filtered = false }: { api: AccountApi; works: readonly Work[]; filtered?: boolean }) {
  const [open, setOpen] = useState<Work>();
  return <>
    {works.length > 0 ? <div className="account-work-grid">
      {works.map(work => <WorkTile key={work.id} work={work} onOpen={setOpen} />)}
    </div> : <Notice>{filtered ? "Работ этого типа пока нет." : "В галерее пока нет работ."}</Notice>}
    {open && <WorkDialog api={api} preview={open} close={() => setOpen(undefined)} />}
  </>;
}

const orderDetails: Record<Order["state"], string> = {
  awaiting_payment: "Оплата пока не подтверждена.", paid: "Оплата подтверждена.",
  queued: "Заказ ожидает начала обработки.", running: "Обработка началась.",
  ready: "Результат подготовлен.", delivered: "Доставка подтверждена.",
  failed: "Запрос генерации не был отправлен.",
  needs_review: "Состояние заказа требует ручной сверки.", cancelled: "Заказ отменён.",
};

function OrderItem({ api, order, working, readOnly }: { api: AccountApi; order: Order; working: boolean; readOnly: boolean }) {
  const accountUrl = working ? "/account?" : "/account?test=postcard&";
  const [expanded, setExpanded] = useState(false);
  const load = useCallback(() => api.order(order.id), [api, order.id]);
  const date = order.created_at ? new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "long", timeZone: "UTC" })
    .format(new Date(order.created_at)) : "";
  return <details className="account-order" onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary><span><strong>{order.title}</strong><small>{date}</small></span><Status>{orderStates[order.state]}</Status></summary>
    {expanded && <div><DataQuery load={load}>{details => <>
      <p>{workTypes[details.product]} · {orderDetails[details.state]}</p>
      {!readOnly && details.resume_service && <a className="text-link"
        href={`${accountUrl}service=order&draft=${encodeURIComponent(details.id)}`}>Открыть заказ</a>}
      {!readOnly && details.resume_fulfillment && <a className="text-link"
        href={`${accountUrl}fulfillment=${encodeURIComponent(details.id)}`}>Продолжить заказ</a>}
      {!readOnly && details.resume_image && <a className="text-link"
        href={`${accountUrl}image=${encodeURIComponent(details.id)}&product=${details.product === "vision-board" ? "vision_board" : "postcard"}`}>{details.state === "needs_review" ? "Открыть сверку" : "Открыть в редакторе"}</a>}
    </>}</DataQuery></div>}
  </details>;
}

export function OrderList({ api, orders, working = false, readOnly = false }: { api: AccountApi; orders: readonly Order[]; working?: boolean; readOnly?: boolean }) {
  if (!orders.length) return <Notice>В кабинете пока нет заказов.</Notice>;
  return <div className="account-orders">
    {orders.map(order => <OrderItem key={order.id} api={api} order={order} working={working} readOnly={readOnly} />)}
  </div>;
}

function RightsGrid({ rights }: { rights: Right[] }) {
  if (!rights.length) return <Notice>Права на генерации пока отсутствуют.</Notice>;
  return <div className="account-grants">
    {rights.map((right, index) =>
      <article key={index} className="account-card account-grant">
        <p>{rightSources[right.source]}</p>
        <strong>{right.available ?? "—"}</strong>
        <h3>{unitLabels[right.unit]}</h3>
        <small>{right.products.map(product => workTypes[product]).join(" · ")}</small>
        {!!right.reserved && <small>Резерв: {right.reserved}</small>}
        {right.state === "needs_review" && <small>Требуется сверка. Доступный остаток не подтверждён.</small>}
        {right.state === "reference_only" && <small>Справочно для MAX</small>}
      </article>
    )}
  </div>;
}

export function Grants({ entitlements, showMax = false }: { entitlements: Entitlements; showMax?: boolean }) {
  const { rights, max_reference: max } = entitlements;
  return <>
    {entitlements.shared_images != null && <section className="account-card account-grant">
      <h3>Общий доступный остаток MAX и Web</h3>
      <strong>{entitlements.shared_images}</strong>
      <small>Генерации открыток и карт желаний</small>
    </section>}
    <RightsGrid rights={rights} />
    {showMax && max && entitlements.shared_images == null && <section className="account-stack" aria-label="Справка по правам MAX">
      <h2>MAX · справочно</h2>
      <Notice>Права MAX показаны отдельно. Бесплатное право {max.trial_granted ? "выдавалось" : "не выдавалось"}.</Notice>
      <RightsGrid rights={max.rights} />
    </section>}
  </>;
}

function Pager({ back, next }: { back?: () => void; next?: () => void }) {
  if (!back && !next) return null;
  return <div className="account-actions">
    {back && <button type="button" className="button secondary" onClick={back}>Предыдущая страница</button>}
    {next && <button type="button" className="button secondary" onClick={next}>Следующая страница</button>}
  </div>;
}

export function OrdersPanel({ api, working = false, readOnly = false, empty }: { api: AccountApi; working?: boolean; readOnly?: boolean; empty?: ReactNode }) {
  const [pages, setPages] = useState<string[]>([]);
  const cursor = pages.at(-1);
  const load = useCallback(() => api.orders(cursor), [api, cursor]);
  return <DataQuery load={load}>{page => <div className="account-stack">
    {!page.items.length && empty ? empty : <OrderList api={api} orders={page.items} working={working} readOnly={readOnly} />}
    <Pager back={cursor ? () => setPages(pages.slice(0, -1)) : undefined}
      next={page.next_cursor ? () => setPages([...pages, page.next_cursor!]) : undefined} />
  </div>}</DataQuery>;
}

export function WorksPanel({ api, showNotice = true, empty }: {
  api: AccountApi; showNotice?: boolean; empty?: (filtered: boolean) => ReactNode;
}) {
  const [pages, setPages] = useState<string[]>([]);
  const [product, setProduct] = useState<Product>();
  const cursor = pages.at(-1);
  const load = useCallback(() => api.works(cursor, product), [api, cursor, product]);
  return <div className="account-stack">
    {showNotice && <Notice>В галерее видны работы с подтверждённой связью с заказом. У части прежних работ такой связи нет.</Notice>}
    <label className="account-field account-filter">Тип работы
      <select value={product ?? ""} onChange={event => {
        setProduct(event.target.value as Product || undefined);
        setPages([]);
      }}>
        <option value="">Все работы</option>
        {Object.entries(workTypes).map(([key, name]) => <option value={key} key={key}>{name}</option>)}
      </select>
    </label>
    <DataQuery load={load}>{page => <>
      {!page.items.length && empty ? empty(Boolean(product)) : <WorkList api={api} works={page.items} filtered={Boolean(product)} />}
      <Pager back={cursor ? () => setPages(pages.slice(0, -1)) : undefined}
        next={page.next_cursor ? () => setPages([...pages, page.next_cursor!]) : undefined} />
    </>}</DataQuery>
  </div>;
}

const requestStates = {
  received: "Принят в TEST", reviewing: "На рассмотрении",
  retained_exception: "Есть основание для сохранения", external_pending: "Ожидает внешней проверки",
} as const;

export function DataRequests({ api, works, requests, add }: {
  api: AccountApi; works: readonly Work[];
  requests: readonly RequestFixture[]; add: (request: RequestFixture) => void;
}) {
  const [kind, setKind] = useState<RequestFixture["kind"]>("information");
  const [workId, setWorkId] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [message, setMessage] = useState("");
  const [infoBusy, setInfoBusy] = useState(false);
  const [info, setInfo] = useState("");
  async function showInfo() {
    setInfoBusy(true);
    try {
      setInfo((await api.deletionInfo()).message);
    } catch (error) {
      setInfo(errorMessage(error));
    } finally {
      setInfoBusy(false);
    }
  }
  return <div className="account-stack">
    <Notice>Запросы этого прототипа хранятся в памяти вкладки и не удаляют реальные данные. Статусы не подтверждают удаление копий у поставщиков.</Notice>
    <details className="account-card account-data-summary">
      <summary>Какие сведения есть в этом TEST-кабинете</summary>
      <ul>
        <li>Тестовая учётная запись Web и её настройки разрешений.</li>
        <li>Сведения о подтверждённых работах и заказах из TEST-сервера.</li>
        <li>История тестовых запросов в этой вкладке.</li>
      </ul>
    </details>
    <form className="account-card account-form" onSubmit={event => {
      event.preventDefault();
      if (!confirmed || (kind === "work" && !works.some(work => work.id === workId))) return;
      const id = "TEST-DATA-" + String(requests.length + 1).padStart(2, "0");
      add({ id, kind, ...(kind === "work" && { workId }), state: "received" });
      setConfirmed(false);
      setMessage(`Тестовый запрос ${id} добавлен.`);
    }}>
      <h2>Новый тестовый запрос</h2>
      <label className="account-field">Что вы хотите запросить?
        <select value={kind} onChange={event => {
          setKind(event.target.value as RequestFixture["kind"]); setWorkId(""); setConfirmed(false); setMessage("");
        }}>
          {Object.entries(requestLabels).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
        </select>
      </label>
      {kind === "work" && <label className="account-field"><span id="selected-work-label">Работа</span>
        <select aria-labelledby="selected-work-label" required value={workId} onChange={event => { setWorkId(event.target.value); setConfirmed(false); }}>
          <option value="">{works.length ? "Выберите работу" : "Работ нет"}</option>
          {works.map(work => <option value={work.id} key={work.id}>{work.title}</option>)}
        </select>
      </label>}
      <label className="account-checkbox"><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />Подтверждаю тестовое действие</label>
      <button className="button" disabled={!confirmed || (kind === "work" && !workId)}>Добавить тестовый запрос</button>
      {message && <p role="status">{message}</p>}
    </form>
    <section className="account-card account-stack">
      <h2>Статусы запросов</h2>
      {requests.length ? requests.map(request =>
        <div className="account-line" key={request.id}>
          <span>{requestLabels[request.kind]}<small>{request.id}{request.workId && " · " + works.find(work => work.id === request.workId)?.title}</small></span>
          <Status>{requestStates[request.state]}</Status>
        </div>) : <p>Запросов пока нет.</p>}
    </section>
    <div>
      <button className="text-link" disabled={infoBusy} type="button" onClick={showInfo}>Посмотреть справку о запросах данных</button>
      {info && <p role="status">{info}</p>}
    </div>
  </div>;
}

interface LegalDocument {
  title: string; version: string; approvedAt: string | null; effectiveAt: string | null;
  operator: string | null; contact: string | null; status: "test" | "approved" | "unavailable"; text: string;
}

const legalExamples: Record<keyof typeof legalTitles, string> = {
  "/legal/offer": "В утверждённой версии здесь будут условия оформления и исполнения заказа. В этом примере сделка не оформляется.",
  "/legal/privacy": "Здесь будет описание целей обработки, категорий данных и порядка обращения. Условия обработки этим текстом не устанавливаются.",
  "/legal/consent": "Здесь будет точный текст отдельного согласия и порядок его отзыва. Просмотр не регистрирует согласие.",
  "/legal/photo-rules": "Здесь будут правила работы с исходными фотографиями и изображения третьих лиц. Формы загрузки в прототипе нет.",
  "/legal/cookies": "Здесь будет перечень используемых cookie и порядок выбора необязательных настроек. Этот экран ничего не включает.",
  "/contacts": "Здесь появятся согласованные сведения об операторе и канал для обращений.",
};

function DocumentPage({ document }: { document: LegalDocument }) {
  return <section className="container account-legal">
    <a href="/account/settings" className="text-link">← Настройки кабинета</a>
    <div className="account-card account-stack">
      <Status>{document.status === "test" ? "Тестовый документ" : document.status === "approved" ? "Утверждён" : "Недоступен"}</Status>
      <h1>{document.title}</h1>
      <p>{document.text}</p>
      <dl className="account-definition">
        <div><dt>Версия</dt><dd>{document.version}</dd></div>
        <div><dt>Дата утверждения</dt><dd>{document.approvedAt ?? "Не утверждён"}</dd></div>
        <div><dt>Вступление в силу</dt><dd>{document.effectiveAt ?? "Дата не назначена"}</dd></div>
        <div><dt>Оператор</dt><dd>{document.operator ?? "Сведения не опубликованы"}</dd></div>
        <div><dt>Контакт для обращений</dt><dd>{document.contact ?? "Не опубликован"}</dd></div>
      </dl>
    </div>
  </section>;
}

export function LegalPreview({ path }: { path: keyof typeof legalTitles }) {
  return <DocumentPage document={{
    title: legalTitles[path], version: "TEST-1", approvedAt: null, effectiveAt: null,
    operator: null, contact: null, status: "test", text: legalExamples[path],
  }} />;
}
