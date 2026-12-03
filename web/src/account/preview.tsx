import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, MouseEvent } from "react";
import { legalTitles, routeFor } from "../site.ts";
import type { Route } from "../site.ts";
import { ApiError, createAccountApi, errorMessage } from "./api.ts";
import type { Account, AccountApi, EmailChallenge } from "./api.ts";
import { fixtureEmails } from "./fixtures.ts";
import type { RequestFixture } from "./fixtures.ts";
import type { Overview as OverviewData } from "./data.ts";
import { DataQuery } from "./query.tsx";
import { DataRequests, Grants, LegalPreview, Notice, OrderList, OrdersPanel, SectionTitle, Status, WorkList, WorksPanel } from "./panels.tsx";
import { Linking } from "./linking.tsx";
import { Permissions } from "./permissions.tsx";
import { Commerce } from "./commerce.tsx";
import { AdminReport } from "./admin.tsx";

const adminPath = "/account?test=admin";
const commercePath = "/account?test=postcard";
const browserPath = () => {
  const params = new URLSearchParams(location.search);
  if (location.pathname === "/account" && params.get("test") === "admin") return adminPath;
  const number = params.get("checkout") ?? "";
  const checkout = /^web-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(number);
  return location.pathname === "/account" && (params.get("test") === "postcard" || checkout)
    ? commercePath : location.pathname;
};

const sections = [
  ["/account", "Обзор", "⌂"],
  [commercePath, "Открытки TEST", "✦"],
  ["/account/works", "Мои работы", "◇"],
  ["/account/orders", "Мои заказы", "▤"],
  ["/account/balance", "Баланс и права", "✧"],
  ["/account/linking", "Привязка MAX", "↔"],
  ["/account/privacy", "Конфиденциальность", "◈"],
  ["/account/settings", "Настройки", "⚙︎"],
  ["/account/data-requests", "Мои данные", "▱"],
] as const;
export type Navigate = (path: string) => (event: MouseEvent<HTMLAnchorElement>) => void;

function TestBanner() {
  return <div className="account-banner"><strong>Тестовый кабинет</strong><span>Синтетические данные и локальные действия</span></div>;
}

function Login({ api, alert, onLogin }: { api: AccountApi; alert: string; onLogin: (account: Account) => void }) {
  const [email, setEmail] = useState<string>(fixtureEmails[0]);
  const [requested, setRequested] = useState<(EmailChallenge & { expires: number; resend: number })>();
  const [code, setCode] = useState("");
  const [mail, setMail] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(Date.now);
  const codeField = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (!requested) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [requested]);
  useEffect(() => { if (requested) codeField.current?.focus(); }, [requested]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    try { await action(); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }
  const send = () => run(async () => {
    if (!fixtureEmails.some(value => value === email)) throw new ApiError("invalid_request");
    setMail("");
    setCode("");
    const reply = await api.requestCode(email);
    if (!reply.challenge_id || !Number.isInteger(reply.expires_in) || reply.expires_in < 1) throw new ApiError("unavailable");
    const started = Date.now();
    setNow(started);
    setRequested({ ...reply, expires: started + reply.expires_in * 1000, resend: started + 5000 });
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    if (!requested) { void send(); return; }
    void run(async () => {
      if (Date.now() >= requested.expires) { setMail(""); throw new ApiError("expired_code"); }
      if (!/^\d{6}$/.test(code)) throw new ApiError("invalid_code");
      const account = await api.verify(requested.challenge_id, code);
      setCode("");
      setMail("");
      onLogin(account);
    });
  }
  const expired = Boolean(requested && now >= requested.expires);
  const wait = requested ? Math.max(0, Math.ceil((requested.resend - now) / 1000)) : 0;
  return <section className="container account-login">
    <div className="account-card account-stack">
      <TestBanner />
      <h1>Войти в личный кабинет</h1>
      <p>Выберите тестовый адрес. Код придёт в локальный тестовый ящик.</p>
      <form className="account-form" onSubmit={submit}>
        {!requested ? <>
          <label className="account-field">Тестовый email
            <select value={email} disabled={busy} onChange={event => setEmail(event.target.value)}>
              <option value={fixtureEmails[0]}>{fixtureEmails[0]} · с примерами</option>
              <option value={fixtureEmails[1]}>{fixtureEmails[1]} · другой аккаунт</option>
              <option value={fixtureEmails[2]}>{fixtureEmails[2]} · пустой кабинет</option>
              <option value={fixtureEmails[3]}>{fixtureEmails[3]} · регистрация</option>
            </select>
          </label>
          <button className="button" disabled={busy}>{busy ? "Запрашиваем…" : "Получить код"}</button>
        </> : <>
          <p className="account-muted">Код для {email}</p>
          <label className="account-field">Шестизначный код
            <input ref={codeField} autoComplete="one-time-code" inputMode="numeric" pattern="[0-9]{6}" required maxLength={6}
              value={code} onChange={event => setCode(event.target.value)} disabled={busy || expired} />
          </label>
          {expired && <p role="status">{errorMessage(new ApiError("expired_code"))}</p>}
          <button className="button" disabled={busy || expired || code.length !== 6}>{busy ? "Проверяем…" : "Войти"}</button>
          <div className="account-actions">
            <button className="text-link" type="button" disabled={busy || expired} onClick={() => run(async () => {
              const received = await api.fixtureInbox(requested.challenge_id);
              if (!/^\d{6}$/.test(received.code)) throw new ApiError("unavailable");
              setMail(received.code);
            })}>Открыть тестовый ящик</button>
            <button className="text-link" type="button" disabled={busy || wait > 0} onClick={send}>
              {wait ? `Отправить ещё раз через ${wait} с` : "Отправить код ещё раз"}
            </button>
            <button className="text-link" type="button" disabled={busy} onClick={() => {
              setRequested(undefined); setCode(""); setMail(""); setError("");
            }}>Выбрать другой email</button>
          </div>
          {mail && !expired && <div className="account-confirm">
            <label htmlFor="test-code-output">Код из тестового ящика</label>
            <output id="test-code-output" className="account-link-code">{mail}</output>
            <button type="button" className="text-link" onClick={() => { setCode(mail); codeField.current?.focus(); }}>Вставить код</button>
          </div>}
        </>}
        {(error || alert) && <p role="alert" className="account-error">{error || alert}</p>}
      </form>
      <a href="/#catalog" className="text-link">← К каталогу</a>
    </div>
  </section>;
}

function Overview({ api, data, linked, navigate }: { api: AccountApi; data: OverviewData; linked: boolean; navigate: Navigate }) {
  return <div className="account-stack account-overview">
    <section className="account-intro">
      <div>
        <h2>Ваши подарки и творческие работы</h2>
        <p>Добро пожаловать! Здесь собраны ваши работы, заказы и доступные генерации.</p>
        <div className="account-actions">
          <a className="button" href="/#catalog">Открыть каталог</a>
          <a className="button secondary" href={commercePath} onClick={navigate(commercePath)}>Создать открытку TEST</a>
        </div>
      </div>
      <div className="account-intro-mark" aria-hidden="true">✧</div>
    </section>
    <section className="account-stack">
      <SectionTitle title="Права на генерации" link="/account/balance" label="Все права" navigate={navigate} />
      <Grants entitlements={data.entitlements} />
    </section>
    <section className="account-stack">
      <SectionTitle title="Последние работы" link="/account/works" label="Вся галерея" navigate={navigate} />
      <WorkList api={api} works={data.works} />
    </section>
    <div className="account-overview-bottom">
      <section className="account-stack">
        <SectionTitle title="Последние заказы" link="/account/orders" label="Все заказы" navigate={navigate} />
        <OrderList api={api} orders={data.orders} />
      </section>
      <section className="account-card account-stack">
        <h2>Связь с MAX</h2>
        <div><Status>{linked ? "Профиль привязан" : "Профиль не привязан"}</Status></div>
        <a className="text-link" href="/account/linking" onClick={navigate("/account/linking")}>Управлять привязкой</a>
        <a className="text-link" href="/account/privacy" onClick={navigate("/account/privacy")}>Конфиденциальность</a>
        <a className="text-link" href="/account/settings" onClick={navigate("/account/settings")}>Настройки</a>
      </section>
    </div>
  </div>;
}

function Settings({ logout, busy }: { logout: () => void; busy: boolean }) {
  return <div className="account-stack">
    <section className="account-card account-stack">
      <h2>Вход в аккаунт</h2>
      <p>Вход защищён одноразовым кодом по email. При выходе данные этого кабинета закрываются.</p>
      <button className="button secondary" disabled={busy} onClick={logout}>Выйти из аккаунта</button>
    </section>
    <section className="account-card account-stack">
      <h2>Тестовые документы и контакты</h2>
      <p>Здесь можно посмотреть структуру будущих страниц.</p>
      <ul className="account-legal-links">
        {Object.entries(legalTitles).map(([path, title]) => <li key={path}><a className="text-link" href={path}>{title}</a></li>)}
      </ul>
    </section>
  </div>;
}

export function Workspace() {
  const [path, setPath] = useState(browserPath);
  const [session, setSession] = useState<Account>();
  const [boot, setBoot] = useState(true);
  const [error, setError] = useState("");
  const [linked, setLinked] = useState(false);
  const [requests, setRequests] = useState<RequestFixture[]>([]);
  const [navOpen, setNavOpen] = useState(false);
  const [logoutState, setLogoutState] = useState<"idle" | "busy" | "retry">("idle");
  const navToggle = useRef<HTMLButtonElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const focusTitle = useRef(false);
  const apiRef = useRef<AccountApi>(null);
  const authEvents = useRef<BroadcastChannel | null>(null);
  const replace = useCallback((value: string) => {
    history.replaceState(null, "", value);
    setPath(value);
  }, []);
  const clearView = useCallback((message = "") => {
    apiRef.current?.clear();
    setSession(undefined);
    setRequests([]);
    setLinked(false);
    setLogoutState("idle");
    setBoot(false);
    setError(message);
    replace("/login");
  }, [replace]);
  const api = useMemo(() => createAccountApi(
    () => clearView(errorMessage(new ApiError("unauthenticated"))),
    () => clearView(errorMessage(new ApiError("stale_session"))),
  ), [clearView]);
  apiRef.current = api;

  const refreshIdentity = useCallback(async () => {
    const { identities } = await api.identities();
    setLinked(identities.some(identity => identity.provider === "max" && identity.verified));
  }, [api]);

  const load = useCallback((account: Account) => {
    setError("");
    setSession(account);
    setRequests([]);
    setBoot(false);
    if (location.pathname === "/login") replace("/account");
  }, [replace]);

  useEffect(() => {
    let active = true;
    api.me().then(account => { if (active) load(account); }).catch(failure => {
      if (!active) return;
      if (!(failure instanceof ApiError && failure.status === 401)) setError(errorMessage(failure));
      setBoot(false);
    });
    return () => { active = false; api.clear(); };
  }, [api, load]);

  useEffect(() => {
    if (!session) return;
    void refreshIdentity().catch(() => {});
  }, [session, refreshIdentity]);

  useEffect(() => {
    if (typeof BroadcastChannel !== "function") return;
    const events = new BroadcastChannel("wish-account-session");
    events.onmessage = event => {
      if (event.data === "changed") clearView(errorMessage(new ApiError("stale_session")));
    };
    authEvents.current = events;
    return () => { events.close(); authEvents.current = null; };
  }, [clearView]);

  const listForRequests = useCallback(() => api.works(), [api]);
  useEffect(() => {
    const pop = () => { setPath(browserPath()); setNavOpen(false); focusTitle.current = true; };
    window.addEventListener("popstate", pop);
    return () => window.removeEventListener("popstate", pop);
  }, []);
  useEffect(() => {
    document.title = routeFor(path.split("?")[0]).title;
    if (focusTitle.current && title.current) {
      title.current.focus();
      focusTitle.current = false;
    }
  }, [path]);
  useEffect(() => {
    if (!session || logoutState !== "idle") return;
    const check = () => { if (!document.hidden) void api.validateSession().catch(() => {}); };
    window.addEventListener("focus", check);
    document.addEventListener("visibilitychange", check);
    const timer = window.setInterval(check, 15000);
    return () => {
      window.removeEventListener("focus", check);
      document.removeEventListener("visibilitychange", check);
      window.clearInterval(timer);
    };
  }, [session, api, logoutState]);

  const navigate: Navigate = next => event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return;
    event.preventDefault();
    setNavOpen(false);
    if (next === path) { title.current?.focus(); return; }
    history.pushState(null, "", next);
    setPath(next);
    focusTitle.current = true;
    window.scrollTo(0, 0);
  };

  async function logout() {
    setLogoutState("busy");
    setSession(undefined);
    setLinked(false);
    setRequests([]);
    setError("");
    try {
      await api.logout();
      authEvents.current?.postMessage("changed");
      clearView();
    } catch (failure) {
      if (!(failure instanceof ApiError && (failure.status === 401 || failure.code === "stale_session"))) {
        setError(errorMessage(failure));
        setLogoutState("retry");
      }
    }
  }

  if (boot) return <section className="section container"><h1>Личный кабинет</h1><p role="status">Проверяем вход…</p></section>;
  if (logoutState !== "idle") return <section className="section container account-login">
    <div className="account-card account-stack"><h1>Выход из кабинета</h1>
      {error && <p role="alert" className="account-error">{error}</p>}
      {logoutState === "busy" ? <p role="status">Завершаем сессию…</p> : <button className="button" onClick={logout}>Повторить выход</button>}
    </div>
  </section>;
  if (!session) return <Login api={api} alert={error} onLogin={account => {
    authEvents.current?.postMessage("changed");
    load(account);
  }} />;

  const current = sections.find(([url]) => url === path) ?? sections[0];
  const content = {
    "/account": <DataQuery load={api.overview}>{data =>
      <Overview api={api} data={data} linked={linked} navigate={navigate} />}</DataQuery>,
    [commercePath]: <Commerce api={api} navigate={navigate} />,
    [adminPath]: <AdminReport api={api} />,
    "/account/works": <WorksPanel api={api} />,
    "/account/orders": <OrdersPanel api={api} />,
    "/account/balance": <div className="account-stack">
      <Notice>Права учитываются отдельно по продуктам и источникам.</Notice>
      <DataQuery load={api.entitlements} refreshMs={15000}>{entitlements => <Grants entitlements={entitlements} showMax />}</DataQuery>
    </div>,
    "/account/linking": <Linking api={api} linked={linked} refreshIdentity={refreshIdentity} />,
    "/account/privacy": <Permissions api={api} />,
    "/account/settings": <Settings busy={logoutState !== "idle"} logout={logout} />,
    "/account/data-requests": <DataQuery load={listForRequests}>{page =>
      <DataRequests api={api} works={page.items} requests={requests} add={request => setRequests(items => [...items, request])} />}
    </DataQuery>,
  };

  return <section className="container account-preview">
    <aside className="account-sidebar" onKeyDown={event => {
      if (event.key === "Escape" && navOpen) { setNavOpen(false); navToggle.current?.focus(); }
    }}>
      <button ref={navToggle} className="account-menu-button" onClick={() => setNavOpen(open => !open)} aria-expanded={navOpen} aria-controls="account-nav">
        Меню кабинета <span aria-hidden="true">{navOpen ? "−" : "+"}</span>
      </button>
      <nav className={navOpen ? "account-nav is-open" : "account-nav"} id="account-nav" aria-label="Личный кабинет">
        {sections.map(([url, label, icon]) => <a href={url} key={url} onClick={navigate(url)} aria-current={current[0] === url ? "page" : undefined}>
          <span aria-hidden="true">{icon}</span>{label}
        </a>)}
        <button className="account-exit text-link" onClick={logout}>Выйти</button>
      </nav>
    </aside>
    <div className="account-content">
      <TestBanner />
      <h1 ref={title} tabIndex={-1}>{current[0] === "/account" ? "Личный кабинет" : current[1]}</h1>
      <div key={session.id + current[0]}>{content[current[0]]}</div>
    </div>
  </section>;
}

export default function AccountPreview({ route }: { route: Route }) {
  return route.kind === "legal"
    ? <LegalPreview path={route.path as keyof typeof legalTitles} />
    : <Workspace />;
}
