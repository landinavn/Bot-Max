import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, errorMessage, permissions } from "./api.ts";
import type { AccountApi, Action, DocumentDetail, DocumentRef, DocumentSummary, Permission, PermissionStatus, PrivacyChallenge, Receipt } from "./api.ts";
import { Notice, Status } from "./panels.tsx";

const names: Record<Permission, string> = {
  personal_data_processing: "Обработка персональных данных", terms_acceptance: "Условия сервиса",
  photo_processing: "Обработка фотографий", third_party_photo_authorization: "Разрешение на фото другого человека",
  child_data_representative_confirmation: "Данные ребёнка", marketing_messages: "Рекламные уведомления",
  analytics: "Аналитика браузера", portfolio_publication: "Публикация в портфолио",
};
const stateLabels: Record<PermissionStatus["state"], string> = {
  not_provided: "Не предоставлено", provided: "Предоставлено", declined: "Отклонено",
  withdrawn: "Отозвано", reconfirmation_required: "Нужно новое подтверждение",
  documents_unavailable: "Документ недоступен", scope_unavailable: "В настройках доступно чтение",
};
const specificPermissions: Partial<Record<Permission, string>> = {
  photo_processing: "Для заказов с фотографиями",
  third_party_photo_authorization: "Для фото другого человека",
  child_data_representative_confirmation: "Подтверждение законного представителя",
  portfolio_publication: "Разрешение на публикацию конкретной работы",
};
const actionLabels: Record<Action, string> = {
  grant: "Предоставить согласие", accept: "Принять условия", attest: "Подтвердить полномочия",
  decline: "Отказаться", revoke: "Отозвать согласие",
};

const sameDocument = (first: DocumentRef, second: DocumentRef) =>
  first.id === second.id && first.version === second.version && first.sha256 === second.sha256;

async function exactText(api: AccountApi, expected: DocumentRef) {
  const document = await api.document(expected.id);
  if (!sameDocument(expected, document) || typeof document.text !== "string") throw new ApiError("document_changed");
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(document.text));
  const hash = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  if (hash !== document.sha256) throw new ApiError("document_changed");
  return document;
}

export function Permissions({ api }: { api: AccountApi }) {
  const [status, setStatus] = useState<PermissionStatus[]>();
  const [documents, setDocuments] = useState<DocumentSummary[]>([]);
  const [selected, setSelected] = useState<DocumentDetail>();
  const [challenge, setChallenge] = useState<PrivacyChallenge>();
  const [events, setEvents] = useState<Receipt[]>([]);
  const [before, setBefore] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [result, setResult] = useState("");
  const [busy, setBusy] = useState(false);
  const documentHeading = useRef<HTMLHeadingElement>(null);
  const documentTrigger = useRef<HTMLElement>(null);
  useEffect(() => { if (selected) documentHeading.current?.focus(); }, [selected]);

  const refresh = useCallback(async () => {
    const [current, catalogue, history] = await Promise.all([api.status(), api.documents(), api.history()]);
    if (!Array.isArray(current.permissions) || !Array.isArray(catalogue.documents) || !Array.isArray(history.events)) {
      throw new ApiError("privacy_unavailable");
    }
    setStatus(current.permissions);
    setDocuments(catalogue.documents);
    setEvents(history.events);
    setBefore(history.next_before);
  }, [api]);

  useEffect(() => {
    let alive = true;
    refresh().catch(failure => { if (alive) setError(errorMessage(failure)); });
    return () => { alive = false; };
  }, [refresh]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setResult("");
    try { await action(); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }

  const show = (doc: DocumentRef) => run(async () => {
    if (document.activeElement instanceof HTMLElement) documentTrigger.current = document.activeElement;
    setSelected(undefined);
    setChallenge(undefined);
    setSelected(await exactText(api, doc));
  });
  const begin = (doc: DocumentDetail, action: Action) => run(async () => {
    setChallenge(undefined);
    const next = await api.challenge(doc.permission, action, doc);
    if (!sameDocument(doc, next.document) || next.action !== action || next.permission !== doc.permission ||
        next.scope.kind !== "global" ||
        next.scope.purpose !== (doc.permission === "analytics" ? "browser_analytics" : "general")) {
      throw new ApiError("document_changed");
    }
    setChallenge(next);
  });

  const finish = (pending: PrivacyChallenge) => run(async () => {
    try {
      const response = await api.decision(pending.challenge, pending.action);
      if (response.current?.permission !== pending.permission || !Object.hasOwn(stateLabels, response.current.state)) {
        throw new ApiError(pending.action === "revoke" ? "withdrawal_unconfirmed" : "privacy_unavailable");
      }
      setChallenge(undefined);
      setSelected(undefined);
      setStatus(items => items?.map(item => item.permission === pending.permission ? response.current : item));
      setResult(response.replayed
        ? `Получена ранее выданная квитанция. Текущий статус — «${stateLabels[response.current.state]}».`
        : `Текущий статус — «${stateLabels[response.current.state]}».`);
    } catch (failure) {
      if (failure instanceof ApiError && ["challenge_expired", "document_changed", "access_denied"].includes(failure.code)) {
        setChallenge(undefined);
        setSelected(undefined);
        await refresh().catch(() => setStatus(undefined));
      }
      if (pending.action === "revoke" && failure instanceof ApiError && (failure.code === "withdrawal_unconfirmed" || failure.status === 0)) {
        // A read can establish the current state, but cannot confirm the attempted write.
        await refresh().catch(() => setStatus(undefined));
        throw new ApiError("withdrawal_unconfirmed");
      }
      throw failure;
    }
    try {
      const history = await api.history();
      setEvents(history.events);
      setBefore(history.next_before);
    } catch (failure) { setError(errorMessage(failure)); }
  });

  const selectedStatus = status?.find(item => item.permission === selected?.permission);
  const selectedScope = selectedStatus?.scope;
  const canUseScope = selectedScope?.kind === "global" &&
    selectedScope.purpose === (selected?.permission === "analytics" ? "browser_analytics" : "general");
  const canDecide = selected && selectedStatus?.can_decide && canUseScope && documents.some(item => sameDocument(item, selected));
  const withdrawalDoc = selectedStatus?.withdraw_document;
  const canWithdraw = selected && canUseScope && Boolean(withdrawalDoc && sameDocument(withdrawalDoc, selected));

  return <div className="account-stack">
    <Notice>Разрешения Web и MAX управляются раздельно. Отказ от рекламы не влияет на оплаченные работы и поддержку.</Notice>
    {error && <p className="account-error" role="alert">{error}</p>}
    {result && <p className="account-note" role="status">{result}</p>}
    {!status && !error && <p role="status">Загружаем разрешения…</p>}
    <div className="account-preferences">
      {status && permissions.map(permission => {
        const item = status.find(entry => entry.permission === permission);
        const document = documents.find(doc => doc.permission === permission && doc.status === "active");
        const withdraw = item?.withdraw_document;
        if (!item) return null;
        return <article key={permission} className="account-card account-pref">
          <h2>{names[permission]}</h2>
          <Status>{item.state === "scope_unavailable"
            ? specificPermissions[permission] ?? stateLabels[item.state]
            : stateLabels[item.state]}</Status>
          <div className="account-actions">
            {document && <button className="text-link" onClick={() => show(document)} disabled={busy} aria-label={"Документ · " + names[permission]}>Читать документ</button>}
            {withdraw && !document && <button className="text-link" onClick={() => show(withdraw)} disabled={busy} aria-label={"Документ для отзыва · " + names[permission]}>Документ для отзыва</button>}
            {withdraw && document && !sameDocument(withdraw, document) &&
              <button className="text-link" onClick={() => show(withdraw)} disabled={busy}>Версия для отзыва</button>}
          </div>
        </article>;
      })}
    </div>
    <section className="account-card account-stack" aria-label="Точный текст документа">
      {selected ? <>
        <div className="account-section-title"><h2 ref={documentHeading} tabIndex={-1}>{names[selected.permission]}</h2>
          <button className="text-link" onClick={() => {
            setSelected(undefined); setChallenge(undefined); documentTrigger.current?.focus();
          }} disabled={busy}>Закрыть документ</button>
        </div>
        <p className="account-muted">Точная версия {selected.version} · {selected.language}</p>
        <div className="account-doc">{selected.text}</div>
        {!challenge && <div className="account-actions">
          {canDecide && <>
            <button className="button" disabled={busy} onClick={() => begin(selected, selected.permission === "terms_acceptance" ? "accept" : "grant")}>
              {selected.permission === "terms_acceptance" ? actionLabels.accept : actionLabels.grant}
            </button>
            <button className="button secondary" disabled={busy} onClick={() => begin(selected, "decline")}>{actionLabels.decline}</button>
          </>}
          {canWithdraw && <button className="button secondary" disabled={busy} onClick={() => begin(selected, "revoke")}>{actionLabels.revoke}</button>}
        </div>}
        {challenge && <div className="account-confirm">
          <p>Подтвердите выбранное действие для версии {challenge.document.version}. Действие применяется только в Web.</p>
          <div className="account-actions">
            <button className="button" disabled={busy} onClick={() => finish(challenge)}>Подтвердить · {actionLabels[challenge.action]}</button>
            <button className="text-link" disabled={busy} onClick={() => setChallenge(undefined)}>Отмена</button>
          </div>
        </div>}
      </> : <>
        <h2>Точный текст документа</h2>
        <p>Выберите доступный документ, чтобы прочитать версию целиком.</p>
      </>}
    </section>
    <section className="account-card account-stack account-permission-history" aria-labelledby="account-permission-history-title">
      <h2 id="account-permission-history-title">История разрешений</h2>
      {events.length ? events.map(event => <div className="account-line" key={event.id}>
        <span className="account-permission-event">
          <strong>{names[event.permission]}</strong>
          <small>{actionLabels[event.action]} · {new Date(event.occurred_at).toLocaleString("ru-RU")}</small>
        </span>
        <button className="text-link" disabled={busy} onClick={() => show(event.document)}>Версия {event.document.version}</button>
      </div>) : <p>Действий пока нет.</p>}
      {before && <button className="text-link" disabled={busy} onClick={() => run(async () => {
        const next = await api.history(before);
        setEvents(items => [...items, ...next.events.filter(item => !items.some(old => old.id === item.id))]);
        setBefore(next.next_before);
      })}>Загрузить ещё</button>}
    </section>
  </div>;
}
