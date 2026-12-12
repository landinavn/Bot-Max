import { useCallback, useEffect, useState } from "react";
import { site } from "../config.ts";
import { ApiError, errorMessage } from "./api.ts";
import type { AccountApi, LinkOperation, LinkStart, LinkStatus } from "./api.ts";
import { Notice, Status } from "./panels.tsx";

const statusText: Record<LinkOperation["status"], string> = {
  pending: "Ждём подтверждения в MAX", max_confirmed: "Подтверждено в MAX",
  completed: "MAX привязан", cancelled: "Операция отменена", expired: "Срок кода истёк",
  conflict: "Привязка недоступна из-за конфликта",
};

export function Linking({ api, linked, refreshIdentity, signInAgain }: {
  api: AccountApi; linked: boolean; refreshIdentity: () => Promise<void>; signInAgain?: () => void;
}) {
  const fixture = import.meta.env.DEV && import.meta.env.MODE === "account-test";
  const [operation, setOperation] = useState<LinkOperation | null>();
  const [terms, setTerms] = useState<LinkStatus["terms"]>();
  const [started, setStarted] = useState<LinkStart>();
  const [error, setError] = useState("");
  const [freshAuthRequired, requireFreshAuth] = useState(false);
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    const result = await api.linkStatus();
    setOperation(result.operation);
    setTerms(result.terms);
    setError("");
  }, [api]);
  useEffect(() => { if (!linked) load().catch(failure => setError(errorMessage(failure))); }, [load, linked]);
  useEffect(() => {
    if (busy || operation?.status !== "pending") return;
    const id = window.setInterval(() => load().catch(failure => setError(errorMessage(failure))), 3000);
    return () => window.clearInterval(id);
  }, [load, operation?.status, busy]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    requireFreshAuth(false);
    try { await action(); }
    catch (failure) {
      if (failure instanceof ApiError && failure.code === "link_terms_changed") {
        await load().catch(() => setTerms(undefined));
      }
      setError(errorMessage(failure));
      requireFreshAuth(failure instanceof ApiError && failure.code === "fresh_auth_required");
    }
    finally { setBusy(false); }
  }

  const pending = operation?.status === "pending" || operation?.status === "max_confirmed";
  const shownCode = operation?.status === "pending" && started?.operation?.operation_id === operation.operation_id ? started : undefined;
  return <div className="account-stack">
    <Notice>{fixture
      ? "Тестовая привязка проходит в два шага. Согласия, работы и права остаются раздельными. Сообщения в MAX не отправляются."
      : linked ? "Привязка подтверждена в MAX и на сайте."
      : "Привязка добровольна. Подтвердите её в личном диалоге с ботом, затем в кабинете."}</Notice>
    <section className="account-card account-stack">
      <h2>{linked ? "Профиль MAX связан" : "Привязать MAX"}</h2>
      {operation && <div aria-live="polite"><Status>{statusText[operation.status]}</Status></div>}
      {error && <p role="alert" className="account-error">{error}</p>}
      {freshAuthRequired && signInAgain && <button className="button secondary" onClick={signInAgain}>Войти заново</button>}
      {operation === undefined && !linked && !error && <p role="status">Проверяем состояние привязки…</p>}
      {operation === null && !linked && <p>Запросите одноразовый код и отправьте его боту MAX в личном диалоге.</p>}
      {operation?.status === "conflict" && <p>Один из профилей уже связан с другим аккаунтом. Существующая связь сохранена.</p>}
      {shownCode && <div className="account-confirm">
        <p>Откройте бота и введите команду <code>{shownCode.command}</code>, затем код отдельным сообщением.</p>
        <output className="account-link-code">{shownCode.code}</output>
        <p>Действует до {new Date(operation!.expires_at * 1000).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })}.</p>
        <div className="account-actions">
          <p>Код предназначен только для личного чата с ботом. Никому его не пересылайте.</p>
          <a className="button secondary" href={site.maxUrl} rel="noopener noreferrer" target="_blank">Открыть бота MAX</a>
          {fixture && <button className="button" disabled={busy} onClick={() => run(async () => {
            await api.fixtureMax(shownCode.code, operation!.operation_id);
            setStarted(undefined);
            await load();
          })}>Подтвердить в TEST MAX</button>}
        </div>
      </div>}
      {operation?.status === "pending" && !shownCode && <p>Код можно посмотреть только при выдаче. Отмените операцию, чтобы получить новый код.</p>}
      {operation?.status === "max_confirmed" && <div className="account-confirm">
        <p>MAX подтвердил профиль{operation.max_hint ? " " + operation.max_hint : ""}. Подтвердите привязку в кабинете.</p>
        {terms ? <details open>
          <summary>Условия привязки, редакция {terms.version}</summary>
          <div style={{ whiteSpace: "pre-wrap" }}>{terms.text}</div>
        </details> : !fixture && <p>Условия привязки пока недоступны.</p>}
        <button className="button" disabled={busy || (!terms && !fixture)} onClick={() => run(async () => {
          const accepted = terms ? { id: terms.id, version: terms.version, sha256: terms.sha256 } : undefined;
          setOperation((await api.confirmLink(operation.operation_id, accepted)).operation);
          await refreshIdentity();
        })}>{terms ? "Принять условия и привязать MAX" : "Подтвердить в Web"}</button>
      </div>}
      <div className="account-actions">
        {!pending && !linked && <button className="button" disabled={busy || operation === undefined} onClick={() => run(async () => {
          const next = await api.startLink();
          setOperation(next.operation);
          setStarted(next);
        })}>Получить код привязки</button>}
        {operation && pending && <button className="text-link" disabled={busy} onClick={() => run(async () => {
          setOperation((await api.cancelLink(operation.operation_id)).operation);
          setStarted(undefined);
        })}>Отменить привязку</button>}
        {!linked && <button className="text-link" disabled={busy} onClick={() => run(async () => {
          await load();
          await refreshIdentity();
        })}>Проверить состояние</button>}
      </div>
    </section>
  </div>;
}
