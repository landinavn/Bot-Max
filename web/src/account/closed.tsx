import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { ApiError, createAccountApi, errorMessage } from "./api.ts";
import type { Account, EmailChallenge } from "./api.ts";
import { ArticleEditor } from "./articles.tsx";
import type { ArticleCatalog } from "./articles.tsx";
import { Linking } from "./linking.tsx";
import { Permissions } from "./permissions.tsx";
import { PublicStatsPanel } from "./public-stats.tsx";
import { Commerce } from "./commerce.tsx";
import { Grants, OrdersPanel, WorksPanel } from "./panels.tsx";
import { DataQuery } from "./query.tsx";
import { AdminReport } from "./admin.tsx";
import { OwnerStudio, StudioLoginFrame } from "./owner-studio.tsx";
import "./commerce.css";
import "../styles.css";
import "./account.css";
import "./owner-studio.css";
import "../editorial.css";
import "./editorial-studio.css";

function Cabinet() {
  const [session, setSession] = useState<Account>();
  const [booting, setBooting] = useState(true);
  const [articleCatalog, setArticleCatalog] = useState<ArticleCatalog>();
  const [linked, setLinked] = useState<boolean>();
  const [imageBalance, setImageBalance] = useState<number | "Безлимит" | null>();
  const [working, setWorking] = useState(false);
  const [operator, setOperator] = useState(false);
  const [ownerMode, setOwnerMode] = useState<{ admin: boolean; max_linking?: boolean; image_commerce?: boolean } | null>();
  const [roleError, setRoleError] = useState("");
  const [roleAttempt, setRoleAttempt] = useState(0);
  const noticeDialog = useRef<HTMLDialogElement>(null);
  const codeInput = useRef<HTMLInputElement>(null);
  const [notice, setNotice] = useState<{ version: string; text: string }>();
  const accountMode = location.pathname.replace(/\/$/, "");
  const navigate = () => () => {};

  const [email, setEmail] = useState("");
  const [challenge, setChallenge] = useState<EmailChallenge>();
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  function reset() {
    setSession(undefined);
    setArticleCatalog(undefined);
    setLinked(undefined);
    setImageBalance(undefined);
    setWorking(false);
    setOperator(false);
    setOwnerMode(undefined);
    setRoleError("");
    setNotice(undefined);
    setChallenge(undefined);
    setCode("");
  }
  const [api] = useState(() => createAccountApi(reset, reset));

  async function refreshIdentity() {
    const { identities } = await api.identities();
    setLinked(identities.some(item => item.provider === "max" && item.verified));
  }
  useEffect(() => {
    let present = true;
    api.me().then(account => { if (present) setSession(account); })
      .catch(failure => {
        if (present && (!(failure instanceof ApiError) || failure.status !== 401)) setError(errorMessage(failure));
      }).finally(() => { if (present) setBooting(false); });
    return () => { present = false; api.clear(); };
  }, [api]);
  useEffect(() => {
    if (!session || ownerMode !== null) return;
    let present = true;
    api.identities().then(({ identities }) => {
      if (present) setLinked(identities.some(item => item.provider === "max" && item.verified));
    }).catch(() => { if (present) setLinked(undefined); });
    return () => { present = false; };
  }, [api, session, ownerMode]);

  useEffect(() => {
    if (!session || ownerMode !== null) return;
    let present = true;
    api.articleDashboard<ArticleCatalog>().then(value => {
      if (present) setArticleCatalog(value);
    }).catch(() => { /* An account without the editor role has no article controls. */ });
    return () => { present = false; };
  }, [api, session, ownerMode]);

  useEffect(() => {
    if (!session || ownerMode !== null) return;
    let present = true;
    api.imageBalance().then(({ available, unlimited }) => {
      if (present) setImageBalance(unlimited ? "Безлимит" : available);
    }).catch(failure => {
      if (present) setImageBalance(failure instanceof ApiError && failure.status === 404 ? undefined : null);
    });
    return () => { present = false; };
  }, [api, session, linked, ownerMode]);

  useEffect(() => {
    if (!session || ownerMode !== null) return;
    let present = true;
    api.commerceGet<{ mode: string; can_report: boolean }>("/packages").then(result => {
      if (present) {
        setWorking(result.mode === "working");
        setOperator(result.can_report);
      }
    }).catch(() => { if (present) { setWorking(false); setOperator(false); } });
    return () => { present = false; };
  }, [api, session, ownerMode]);

  useEffect(() => {
    if (!session) return;
    let active = true;
    setRoleError("");
    api.ownerMode().then(value => {
      if (active) setOwnerMode(value);
    }).catch(failure => {
      if (!active) return;
      if (failure instanceof ApiError && failure.status === 404) setOwnerMode(null);
      else if (!(failure instanceof ApiError && failure.status === 401)) setRoleError(errorMessage(failure));
    });
    return () => { active = false; };
  }, [api, session, roleAttempt]);

  useEffect(() => { if (challenge) codeInput.current?.focus(); }, [challenge]);
  useEffect(() => { if (notice) noticeDialog.current?.showModal(); }, [notice]);

  async function signOut(all: boolean) {
    await (all ? api.logoutAll() : api.logout());
    api.clear();
    reset();
  }

  async function perform(action: () => Promise<void>) {
    if (busy) return;
    setError("");
    setBusy(true);
    try { await action(); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }

  if (ownerMode && session) return <OwnerStudio api={api} path={accountMode} admin={ownerMode.admin}
    linkingEnabled={ownerMode.max_linking === true} imageCommerce={ownerMode.image_commerce === true} busy={busy} error={error}
    signOut={all => void perform(() => signOut(all))} />;

  if (booting || (session && ownerMode === undefined)) return <StudioLoginFrame>
    <h1 id="studio-login-title">Личный кабинет</h1>
    {roleError ? <>
      <p className="studio-error" role="alert">{roleError}</p>
      <button className="studio-button" type="button" onClick={() => setRoleAttempt(value => value + 1)}>Повторить загрузку</button>
    </> : <p role="status">Проверяем вход…</p>}
  </StudioLoginFrame>;

  if (!session) return <StudioLoginFrame>
    <h1 id="studio-login-title">{challenge ? "Введите код" : "Вход в кабинет"}</h1>
    <p>{challenge ? "Если адрес разрешён, код для входа придёт на " + email.trim() + "." :
      "Укажите электронную почту, чтобы получить код для входа."}</p>
    {error && <p className="studio-error" role="alert">{error}</p>}
    <form className="studio-auth-form" onSubmit={event => {
      event.preventDefault();
      void perform(async () => {
        if (challenge) {
          setSession(await api.verify(challenge.challenge_id, code));
          setCode("");
          setChallenge(undefined);
        } else {
          setChallenge(await api.requestCode(email.trim()));
        }
      });
    }}>
      {challenge ? <label className="studio-field">Код из письма
        <input ref={codeInput} autoComplete="one-time-code" inputMode="numeric" pattern="[0-9]{6}" maxLength={6} required
          value={code} disabled={busy} onChange={event => setCode(event.target.value)} />
      </label> : <label className="studio-field">Электронная почта
        <input autoComplete="email" type="email" maxLength={254} required
          value={email} placeholder="name@example.com" disabled={busy} onChange={event => setEmail(event.target.value)} />
      </label>}
      <button className="studio-button" disabled={busy}>
        {busy ? "Подождите…" : challenge ? "Войти" : "Получить код"} <span aria-hidden="true">→</span>
      </button>
      {challenge && <button type="button" className="studio-inline" disabled={busy} onClick={() => {
        setChallenge(undefined); setCode(""); setError("");
      }}>Изменить адрес или запросить новый код</button>}
    </form>
    <button className="studio-inline studio-auth-privacy" type="button" disabled={busy} onClick={() => void perform(async () => {
      setNotice(await api.accessPrivacy());
    })}>Обработка данных при входе</button>
    {notice && <dialog className="studio-dialog studio-privacy-dialog" ref={noticeDialog}
      aria-labelledby="studio-auth-privacy-title" onClose={() => setNotice(undefined)}>
      <div className="studio-dialog-body">
        <h2 id="studio-auth-privacy-title">Обработка данных</h2>
        <p>Редакция {notice.version}</p>
        <div className="account-doc">{notice.text}</div>
        <button className="studio-button studio-button--line" type="button" autoFocus
          onClick={() => noticeDialog.current?.close()}>Закрыть документ</button>
      </div>
    </dialog>}
  </StudioLoginFrame>;

  return <main className="section container account-stack">
    <a className="text-link" href="/">Нейрофото · Главная</a>
    <h1>Личный кабинет</h1>
    {error && <p className="account-error" role="alert">{error}</p>}
    <div className="account-actions">
      <button className="text-link" type="button" disabled={busy}
        onClick={() => void perform(() => signOut(false))}>Выйти</button>
      <button className="text-link" type="button" disabled={busy}
        onClick={() => void perform(() => signOut(true))}>Выйти на всех устройствах</button>
    </div>
    {imageBalance !== undefined && <section className="account-card">
      <h2>Генерации изображений</h2>
      <p>{imageBalance === null ? "Баланс временно недоступен." :
        `Доступно для открыток и карт желаний — ${imageBalance}.`}</p>
    </section>}
    {working && <>
      <nav className="account-actions" aria-label="Разделы кабинета">
        <a className="text-link" href="/account">Услуги</a>
        <a className="text-link" href="/account/orders">Заказы</a>
        <a className="text-link" href="/account/works">Мои работы</a>
        <a className="text-link" href="/account/balance">Баланс и права</a>
        {operator && <a className="text-link" href="/account/admin">Продажи и заказы</a>}
      </nav>
      {accountMode === "/account/admin" && operator ? <AdminReport api={api} />
        : accountMode === "/account/orders" ? <OrdersPanel api={api} working />
        : accountMode === "/account/works" ? <WorksPanel api={api} />
        : accountMode === "/account/balance" ? <DataQuery load={api.entitlements}>{entitlements =>
          <Grants entitlements={entitlements} />}</DataQuery>
        : <Commerce api={api} navigate={navigate} />}
    </>}
    {articleCatalog && <ArticleEditor api={api} initial={articleCatalog} />}
    {accountMode !== "/account/admin" && <PublicStatsPanel api={api} key={session.id} />}
    <Permissions api={api} />
    {linked !== undefined && <Linking api={api} linked={linked} refreshIdentity={refreshIdentity} />}
  </main>;
}

createRoot(document.getElementById("root")!).render(<Cabinet />);
