import { useEffect, useState } from "react";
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
import { products } from "../catalog.ts";
import "./commerce.css";
import "../styles.css";
import "./account.css";

function Cabinet() {
  const [session, setSession] = useState<Account>();
  const [booting, setBooting] = useState(true);
  const [articleCatalog, setArticleCatalog] = useState<ArticleCatalog>();
  const [linked, setLinked] = useState<boolean>();
  const [imageBalance, setImageBalance] = useState<number | null>();
  const [working, setWorking] = useState(false);
  const [operator, setOperator] = useState(false);
  const [ownerMode, setOwnerMode] = useState<{ admin: boolean }>();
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
    if (!session) return;
    let present = true;
    api.identities().then(({ identities }) => {
      if (present) setLinked(identities.some(item => item.provider === "max" && item.verified));
    }).catch(() => { if (present) setLinked(undefined); });
    return () => { present = false; };
  }, [api, session]);

  useEffect(() => {
    if (!session) return;
    let present = true;
    api.articleDashboard<ArticleCatalog>().then(value => {
      if (present) setArticleCatalog(value);
    }).catch(() => { /* An account without the editor role has no article controls. */ });
    return () => { present = false; };
  }, [api, session]);

  useEffect(() => {
    if (!session) return;
    let present = true;
    api.imageBalance().then(({ available }) => {
      if (present) setImageBalance(available);
    }).catch(failure => {
      if (present) setImageBalance(failure instanceof ApiError && failure.status === 404 ? undefined : null);
    });
    return () => { present = false; };
  }, [api, session, linked]);

  useEffect(() => {
    if (!session) return;
    let present = true;
    api.commerceGet<{ mode: string; can_report: boolean }>("/packages").then(result => {
      if (present) {
        setWorking(result.mode === "working");
        setOperator(result.can_report);
      }
    }).catch(() => { if (present) { setWorking(false); setOperator(false); } });
    return () => { present = false; };
  }, [api, session]);

  useEffect(() => {
    if (!session) return;
    let active = true;
    api.ownerMode().then(value => { if (active) setOwnerMode(value); }).catch(failure => {
      if (active && (!(failure instanceof ApiError) || failure.status !== 404)) setError(errorMessage(failure));
    });
    return () => { active = false; };
  }, [api, session]);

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

  return <main className="section container account-stack">
    <a className="text-link" href="/">Нейрофото · Главная</a>
    <h1>Личный кабинет</h1>
    {error && <p className="account-error" role="alert">{error}</p>}
    {booting ? <p role="status">Проверяем вход…</p> : session
      ? <>
        <div className="account-actions">
          <button className="text-link" type="button" disabled={busy}
            onClick={() => void perform(() => signOut(false))}>Выйти</button>
          <button className="text-link" type="button" disabled={busy}
            onClick={() => void perform(() => signOut(true))}>Выйти на всех устройствах</button>
        </div>
        {ownerMode && <OwnerSections api={api} path={accountMode} admin={ownerMode.admin} linked={linked} />}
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
        {!ownerMode && linked !== undefined && <Linking api={api} linked={linked} refreshIdentity={refreshIdentity} />}
      </>
      : <section className="account-card account-login">
        <p>Вход доступен по адресам, которые подтвердил владелец сайта.</p>
        <button type="button" className="text-link" disabled={busy} onClick={() => void perform(async () => {
          setNotice(notice ? undefined : await api.accessPrivacy());
        })}>{notice ? "Закрыть документ" : "Обработка данных при входе"}</button>
        {notice && <section><h2>Обработка данных</h2><p>Редакция {notice.version}</p>
          <div className="legal-text">{notice.text}</div></section>}
        <form className="account-form" onSubmit={event => {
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
          {challenge
            ? <>
              <label className="account-field">Код из письма
                <input autoComplete="one-time-code" inputMode="numeric" pattern="[0-9]{6}" maxLength={6} required
                  value={code} disabled={busy} onChange={event => setCode(event.target.value)} />
              </label>
              <button type="button" className="text-link" disabled={busy} onClick={() => {
                setChallenge(undefined); setCode(""); setError("");
              }}>Запросить новый код</button>
            </>
            : <label className="account-field">Электронная почта
              <input autoComplete="email" type="email" maxLength={254} required
                value={email} disabled={busy} onChange={event => setEmail(event.target.value)} />
            </label>}
          <button className="button" disabled={busy}>{challenge ? "Войти" : "Получить код"}</button>
        </form>
      </section>}
  </main>;
}

function OwnerSections({ api, path, admin, linked }: {
  api: ReturnType<typeof createAccountApi>; path: string; admin: boolean; linked?: boolean;
}) {
  return <>
    <nav className="account-actions" aria-label="Разделы кабинета">
      <a className="text-link" href="/account">Услуги</a>
      <a className="text-link" href="/account/orders">Заказы</a>
      <a className="text-link" href="/account/works">Мои работы</a>
      <a className="text-link" href="/account/balance">Баланс и права</a>
      <a className="text-link" href="/account/linking">Привязка MAX</a>
      {admin && <a className="text-link" href="/account/admin">Администрирование</a>}
    </nav>
    {path === "/account/admin" ? admin
      ? <DataQuery load={api.ownerSummary}>{summary => <section className="account-card account-stack">
          <h2>Администрирование кабинета</h2>
          <dl><dt>Учётные записи Web</dt><dd>{summary.accounts}</dd>
            <dt>Заказы Web</dt><dd>{summary.orders}</dd><dt>Работы Web</dt><dd>{summary.works}</dd></dl>
        </section>}</DataQuery>
      : <p role="status">Раздел доступен администратору кабинета.</p>
    : path === "/account/orders" ? <OrdersPanel api={api} />
    : path === "/account/works" ? <WorksPanel api={api} />
    : path === "/account/balance" ? <section className="account-stack">
      <p>Здесь показаны права кабинета Web. Общий баланс с MAX пока закрыт.</p>
      <DataQuery load={api.entitlements}>{items => <Grants entitlements={items} />}</DataQuery>
    </section>
    : path === "/account/linking" ? <section className="account-card account-stack">
      <h2>Привязка MAX</h2>
      <p>{linked ? "В кабинете зарегистрирована связанная учётная запись." :
        "Привязка будет доступна после настройки двустороннего подтверждения. Ваш текущий баланс MAX доступен в боте."}</p>
    </section>
    : <section className="account-stack">
      <h2>Услуги</h2>
      <p>Оформление заказов доступно в MAX. Перейдите к описанию нужной услуги.</p>
      <div className="product-grid">{products.map(product => <article className="account-card account-stack" key={product.id}>
        <h3><a className="text-link" href={product.path + "/"}>{product.name}</a></h3>
        <p>{product.summary}</p>
      </article>)}</div>
    </section>}
  </>;
}

createRoot(document.getElementById("root")!).render(<Cabinet />);
