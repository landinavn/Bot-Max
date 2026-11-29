import { useEffect, useRef, useState } from "react";
import { errorMessage } from "./api.ts";
import type { AccountApi } from "./api.ts";
import { legalTitles } from "../site.ts";
import { orderStates, requestLabels, workStates, workTypes } from "./fixtures.ts";
import type { FixtureData, Order, RequestFixture, Work } from "./fixtures.ts";
import type { Navigate } from "./preview.tsx";

export function Notice({ children }: { children: React.ReactNode }) {
  return <p className="account-note">{children}</p>;
}

export function Status({ children }: { children: React.ReactNode }) {
  return <span className="account-status">{children}</span>;
}

export function SectionTitle({ title, link, label, navigate }: { title: string; link?: string; label?: string; navigate?: Navigate }) {
  return <div className="account-section-title"><h2>{title}</h2>
    {link && <a className="text-link" href={link} onClick={navigate?.(link)}>{label}</a>}
  </div>;
}

function WorkTile({ work, onOpen }: { work: Work; onOpen: (work: Work) => void }) {
  return <article className="account-work">
    {work.cover
      ? <img className="account-work-cover" src={work.cover} alt="" width="480" height="300" loading="lazy" />
      : <div className="account-work-cover account-work-placeholder" aria-hidden="true">✧</div>}
    <div className="account-work-copy">
      <small>{workTypes[work.type]}</small>
      <h3>{work.title}</h3>
      <Status>{workStates[work.state]}</Status>
      {work.state === "ready" &&
        <button className="text-link" onClick={() => onOpen(work)} aria-label={`Открыть работу «${work.title}»`}>Открыть</button>}
    </div>
  </article>;
}

function WorkDialog({ work, close }: { work: Work; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [play, setPlay] = useState(false);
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
      <h2 id="work-title">{work.title}</h2>
      <button type="button" onClick={close} className="text-link">Закрыть просмотр</button>
    </div>
    <p>Синтетический пример из тестового кабинета.</p>
    {(work.kind === "image" || !play) && work.cover && <img src={work.cover} alt={`Тестовая иллюстрация «${work.title}»`} />}
    {work.source && !play && <button className="button secondary" onClick={() => setPlay(true)}>
      {work.kind === "audio" ? "Открыть аудиоплеер" : "Открыть видеоплеер"}
    </button>}
    {play && work.source && (work.kind === "audio"
      ? <audio aria-label="Тестовое аудио" controls preload="none" src={work.source} />
      : <video aria-label="Тестовое видео" controls preload="none" src={work.source} poster={work.cover} />)}
  </dialog>;
}

export function WorkList({ works, showFilter = false }: { works: readonly Work[]; showFilter?: boolean }) {
  const [filter, setFilter] = useState("all");
  const [open, setOpen] = useState<Work>();
  const visible = works.filter(work => filter === "all" || work.type === filter);
  return <>
    {showFilter && <label className="account-field account-filter">Тип работы
      <select value={filter} onChange={event => setFilter(event.target.value)}>
        <option value="all">Все работы</option>
        {Object.entries(workTypes).map(([key, name]) => <option value={key} key={key}>{name}</option>)}
      </select>
    </label>}
    {visible.length > 0 ? <div className="account-work-grid">
      {visible.map(work => <WorkTile key={work.id} work={work} onOpen={setOpen} />)}
    </div> : <Notice>{works.length === 0 ? "В галерее пока нет работ." : "Работ этого типа пока нет."}</Notice>}
    {open && <WorkDialog work={open} close={() => setOpen(undefined)} />}
  </>;
}

export function OrderList({ orders }: { orders: readonly Order[] }) {
  if (!orders.length) return <Notice>В кабинете пока нет заказов.</Notice>;
  return <div className="account-orders">
    {orders.map(order =>
      <details key={order.id} className="account-order">
        <summary><span><strong>{order.title}</strong><small>{order.id} · {order.date}</small></span><Status>{orderStates[order.state]}</Status></summary>
        <div><p>{workTypes[order.product]} · {order.detail}</p></div>
      </details>
    )}
  </div>;
}

export function Grants({ grants }: { grants: FixtureData["grants"] }) {
  if (grants === null) return <Notice>Данные о правах недоступны.</Notice>;
  return <div className="account-grants">
    {grants.map(grant =>
      <article key={grant.kind} className="account-card account-grant">
        <p>{grant.label}</p>
        <strong>{grant.quantity}</strong>
        <h3>{grant.unit}</h3>
        <small>{grant.note}</small>
      </article>
    )}
  </div>;
}

const requestStates = {
  received: "Принят в TEST", reviewing: "На рассмотрении",
  retained_exception: "Есть основание для сохранения", external_pending: "Ожидает внешней проверки",
} as const;

export function DataRequests({ api, works, ordersCount, requests, add }: {
  api: AccountApi; works: readonly Work[]; ordersCount: number;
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
        <li>Работы и заказы в фикстуре — {works.length} и {ordersCount}.</li>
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
