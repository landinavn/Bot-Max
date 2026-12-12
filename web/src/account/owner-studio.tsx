import { seasonId, seasonalTheme, SeasonalDecoration } from "../seasonal.tsx";
import { Commerce } from "./commerce.tsx";
import { AdminReport } from "./admin.tsx";
import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { products } from "../catalog.ts";
import type { Product } from "../catalog.ts";
import { site } from "../config.ts";
import { responsiveMedia } from "../responsive-media.ts";
import { serviceSeo } from "../service-seo.ts";
import { santaPrices, tariffs } from "../tariffs.ts";
import type { AccountApi } from "./api.ts";
import { Grants, OrdersPanel, WorkList, WorksPanel } from "./panels.tsx";
import { Linking } from "./linking.tsx";
import { Permissions } from "./permissions.tsx";
import { DataQuery } from "./query.tsx";

const catalogUrl = "/account?section=services";
const settingsUrl = "/account?section=settings";
const navigation = [
  ["home", "Обзор", "/account"],
  ["services", "Услуги", catalogUrl],
  ["orders", "Заказы", "/account/orders"],
  ["works", "Мои работы", "/account/works"],
  ["balance", "Баланс", "/account/balance"],
  ["settings", "Настройки", settingsUrl],
  ["admin", "Администрирование", "/account/admin"],
] as const;
type Page = typeof navigation[number][0];
type IconName = Page | "menu" | "external" | "logout";

const worksPath = "/media/works/";
const familyArt = "photoshoot-family-cozy";
const cardArt = "postcard-new-year-granddaughter";
const serviceArt: Record<string, string> = {
  postcards: cardArt,
  "vision-board": "vision-board-seaside-home",
  photosessions: familyArt,
  "musical-postcards": "musical-card",
  songs: "photoshoot-mother-daughter-red",
  animation: "animation-family-portrait-horizontal",
  cartoons: "birthday-cartoon",
  "ded-moroz": "santa-family",
  multstudio: "mother-cartoon",
  "custom-order": "postcard-birthday-friends-before-after",
};
const photoPreparation: Record<string, string> = {
  postcards: "Выберите чёткую фотографию и подготовьте текст поздравления.",
  "vision-board": "Подготовьте фотографию и опишите одну мечту как сцену.",
  photosessions: "Подберите чёткий снимок, где видны все участники.",
  "musical-postcards": "Подберите фотографию или готовую открытку и несколько слов о получателе.",
  animation: "Выберите снимок, где хорошо видны лица и нет бликов.",
  cartoons: "Подготовьте фото героя и несколько деталей для поздравления.",
};

function Icon({ name }: { name: IconName }) {
  return <span aria-hidden="true" className={"studio-icon studio-icon--" + name}><i /></span>;
}

export function StudioBrand() {
  return <a className="studio-brand" href="/" aria-label="Нейрофото — на главную сайта">
    {site.logo && <img src={site.logo} alt="" width="43" height="43" />}
    <span>Нейрофото<b>.</b></span>
  </a>;
}

export function StudioLoginFrame({ children }: { children: ReactNode }) {
  return <div className="studio-login studio-ui">
    <header className="studio-login-bar">
      <StudioBrand />
      <a className="studio-inline" href="/">На сайт <Icon name="external" /></a>
    </header>
    <main className="studio-login-main">
      <div className="studio-login-art">
        <img src={worksPath + familyArt + "-900.webp"} alt="" width="900" height="1100"
          fetchPriority="high" />
        <p>Подарки, в которых<br />узнают себя.</p>
      </div>
      <section className="studio-sign-in" aria-labelledby="studio-login-title">
        <div className="studio-sign-in-inner">{children}</div>
      </section>
    </main>
  </div>;
}

function pageFor(path: string) {
  if (path === "/account/linking") return "settings";
  if (path === "/account") {
    const section = new URLSearchParams(location.search).get("section");
    return section === "services" || section === "settings" ? section : "home";
  }
  return navigation.find(([, , href]) => path === href)?.[0] ?? "home";
}

function Navigation({ page, admin, mobile = false }: { page: Page; admin: boolean; mobile?: boolean }) {
  const links = navigation.filter(([kind]) => (kind !== "admin" || admin) && (!mobile || (kind !== "admin" && kind !== "balance")));
  return <nav className={mobile ? "studio-mobile-nav" : "studio-side-nav"}
    aria-label={mobile ? "Быстрая навигация" : "Разделы кабинета"}>
    {links.map(([kind, label, href]) => <a key={kind} href={href} aria-current={page === kind ? "page" : undefined}>
      <Icon name={kind} />
      <span>{kind === "works" && mobile ? "Работы" : label}</span>
    </a>)}
  </nav>;
}

function StudioEmpty({ icon, title, children, action = true }: {
  icon: IconName; title: string; children: ReactNode; action?: boolean;
}) {
  return <div className="studio-empty">
    <span className="studio-empty-mark"><Icon name={icon} /></span>
    <div><h3>{title}</h3><p>{children}</p></div>
    {action && <a className="studio-button studio-button--line" href={catalogUrl}>Выбрать услугу <span aria-hidden="true">→</span></a>}
  </div>;
}

function santaTariff(now = new Date()) {
  const date = new Intl.DateTimeFormat("en", {
    timeZone: "Europe/Moscow", year: "numeric", month: "numeric", day: "numeric",
  }).formatToParts(now);
  const component = (key: string) => Number(date.find(part => part.type === key)?.value);
  if (component("month") !== 12) return;
  return santaPrices.find(price => {
    const range = /^(\d+)–(\d+) декабря (\d{4}) года$/.exec(price.dates);
    const day = component("day");
    return range && component("year") === Number(range[3]) && day >= Number(range[1]) && day <= Number(range[2]);
  });
}

function priceFor(product: Product) {
  const key = serviceSeo[product.path]?.tariff;
  if (key === "santa") {
    const current = santaTariff();
    return current ? `${current.rubles} ₽` : "Уточнить в MAX";
  }
  const offers = key ? tariffs[key] : undefined;
  if (!offers?.length) return "По запросу";
  const price = (key === "music" ? offers[0].rubles : Math.min(...offers.map(offer => offer.rubles)));
  return (key !== "music" && offers.length > 1 ? "от " : "") + price.toLocaleString("ru-RU") + " ₽";
}

function Art({ product }: { product: Product }) {
  const src = worksPath + serviceArt[product.id] + ".webp";
  const art = responsiveMedia[src];
  return <img src={src} srcSet={art?.srcSet} sizes="(max-width: 349px) 90vw, (max-width: 760px) 48vw, 350px"
    alt="" width={art?.width} height={art?.height} loading="lazy" decoding="async" data-art={product.id} />;
}

function ServiceDialog({ product, close }: { product: Product; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const trigger = document.activeElement;
    const element = dialog.current;
    element?.showModal();
    return () => {
      element?.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
  }, []);
  const key = serviceSeo[product.path]?.tariff;
  const offers = key && key !== "santa" ? tariffs[key] : undefined;
  return <dialog ref={dialog} onClose={close} className="studio-dialog studio-service-dialog" aria-labelledby="studio-service-title">
    <div className="studio-service-visual"><Art product={product} /></div>
    <button className="studio-close" type="button" onClick={close} aria-label="Закрыть услугу" autoFocus>×</button>
    <div className="studio-dialog-body">
      <h2 id="studio-service-title">{product.name}</h2>
      <p>{product.intro}</p>
      {offers && <dl className="studio-offers">
        {offers.map(offer => <div key={offer.name}><dt>{offer.name}</dt><dd>{offer.rubles} ₽</dd></div>)}
      </dl>}
      {photoPreparation[product.id] && <p className="studio-preparation">{photoPreparation[product.id]}
        {" "}<a href="/legal/photo-rules/">Правила для фото</a></p>}
      {key === "santa" && santaTariff() && <p className="studio-dialog-price">{priceFor(product)} · по сезонному тарифу MAX</p>}
      <p className="studio-service-note">Оформление на сайте пока закрыто. Детали заказа и итоговую стоимость можно посмотреть на странице услуги и в MAX.</p>
      <div className="studio-actions">
        <a className="studio-button" href={product.path + "/"}>Открыть страницу услуги <span aria-hidden="true">→</span></a>
        <button type="button" className="studio-inline" onClick={close}>Назад к услугам</button>
      </div>
    </div>
  </dialog>;
}

function ServiceGrid({ items }: { items: readonly Product[] }) {
  const [selected, setSelected] = useState<Product>();
  return <>
    <div className="studio-catalog-grid">
      {items.map(product => <article className="studio-service" key={product.id}>
        <button type="button" className="studio-service-button" onClick={() => setSelected(product)} aria-haspopup="dialog">
          <div className="studio-service-media"><Art product={product} /></div>
          <div className="studio-service-copy">
            <h3>{product.name}</h3>
            <p>{product.summary}</p>
            <div className="studio-service-bottom"><strong>{priceFor(product)}</strong>
              <span className="studio-service-arrow"><Icon name="external" /></span></div>
          </div>
        </button>
      </article>)}
    </div>
    {selected && <ServiceDialog product={selected} close={() => setSelected(undefined)} />}
  </>;
}

const featured = products.slice(0, 3);

function LinkedBalance({ api, linkingEnabled = true, expanded = false }: {
  api: AccountApi; linkingEnabled?: boolean; expanded?: boolean
}) {
  return <DataQuery load={api.identities}>{profile => {
    const linked = profile.identities.some(identity => identity.provider === "max" && identity.verified);
    return <DataQuery load={api.imageBalance}>{balance => <div className="studio-balance-summary">
        <span className="studio-empty-mark"><Icon name="balance" /></span>
        <div><strong>{balance.unlimited ? "Безлимит" : balance.available.toLocaleString("ru-RU")}</strong>
          <p>{linked ? "Общий остаток для открыток и карт желаний" : "Доступно в Web для открыток и карт желаний"}</p></div>
        {!linked && linkingEnabled ? <>
          <p>После подтверждения привязки здесь будет общий баланс с MAX.</p>
          <a className="studio-inline" href={settingsUrl}>Привязать MAX <span aria-hidden="true">→</span></a>
        </> : expanded ? <p>Остаток учитывает использованные и зарезервированные генерации, а также возвраты.</p>
          : <a className="studio-inline" href="/account/balance">Баланс и права <span aria-hidden="true">→</span></a>}
      </div>}</DataQuery>;
  }}</DataQuery>;
}

function StudioMaxLink({ api, initiallyLinked, signInAgain }: {
  api: AccountApi; initiallyLinked: boolean; signInAgain: () => void;
}) {
  const [linked, setLinked] = useState(initiallyLinked);
  return <Linking api={api} linked={linked} signInAgain={signInAgain} refreshIdentity={async () => {
    const profile = await api.identities();
    setLinked(profile.identities.some(identity => identity.provider === "max" && identity.verified));
  }} />;
}

function Dashboard({ api, linkingEnabled, imageCommerce }: { api: AccountApi; linkingEnabled: boolean; imageCommerce: boolean }) {
  return <>
    <section className="studio-hero" aria-labelledby="studio-welcome">
      <SeasonalDecoration />
      <div className="studio-hero-copy">
        <h1 id="studio-welcome">{seasonalTheme?.cabinetHeading ?? <>Подарок с вашей<br className="studio-hero-break" /> историей</>}</h1>
        <p>{seasonalTheme?.cabinetDescription ?? (imageCommerce ? "Создайте открытку или карту желаний." : "Выберите открытку, песню или видео и посмотрите, каким может быть ваш подарок.")}</p>
        <a className="studio-button" href={imageCommerce ? "/account/?section=services&create=postcard" : catalogUrl}>
          {imageCommerce ? "Создать новую открытку" : "Выбрать услугу"} <span aria-hidden="true">→</span>
        </a>
      </div>
      <div className="studio-hero-art" aria-hidden="true">
        <img className="studio-hero-photo-back" src={worksPath + cardArt + "-480.webp"} alt="" width="480" height="600" />
        <img className="studio-hero-photo-front" src={worksPath + familyArt + "-480.webp"} alt="" width="480" height="560" fetchPriority="high" />
      </div>
    </section>
    <section className="studio-section" aria-labelledby="studio-featured">
      <div className="studio-section-heading"><h2 id="studio-featured">Выберите идею</h2>
        <a className="studio-inline" href={catalogUrl}>Все услуги <span aria-hidden="true">→</span></a></div>
      {imageCommerce ? <Commerce api={api} navigate={() => () => {}} /> : <ServiceGrid items={featured} />}
    </section>
    <DataQuery load={api.overview}>{overview => <div className="studio-overview-grid">
      <section className="studio-section" aria-labelledby="studio-recent">
        <div className="studio-section-heading"><h2 id="studio-recent">Последние работы</h2>
          <a className="studio-inline" href="/account/works">Все работы <span aria-hidden="true">→</span></a></div>
        {overview.works.length ? <WorkList api={api} works={overview.works} /> :
          <StudioEmpty icon="works" title="Пока нет работ">
            Здесь появятся готовые работы из заказов на сайте.
          </StudioEmpty>}
      </section>
      <section className="studio-section" aria-labelledby="studio-rights-summary">
        <div className="studio-section-heading"><h2 id="studio-rights-summary">{linkingEnabled ? "Баланс генераций" : "Баланс Web"}</h2></div>
        {linkingEnabled || imageCommerce ? <LinkedBalance api={api} linkingEnabled={linkingEnabled} /> : <div className="studio-balance-summary">
          <span className="studio-empty-mark"><Icon name="balance" /></span>
          <div><strong>{overview.entitlements.rights.length ? "Ваши права в Web" : "Пока нет прав"}</strong>
            <p>Баланс в MAX доступен в боте.</p></div>
          <a className="studio-inline" href="/account/balance">Баланс и права <span aria-hidden="true">→</span></a>
        </div>}
      </section>
    </div>}</DataQuery>
  </>;
}

function Settings({ api, linkingEnabled, busy, signOut }: {
  api: AccountApi; linkingEnabled: boolean; busy: boolean; signOut: (all: boolean) => void;
}) {
  const confirm = useRef<HTMLDialogElement>(null);
  return <div className="studio-settings">
    <section className="studio-settings-card" aria-labelledby="studio-access-title">
      <h2 id="studio-access-title">Связь с MAX</h2>
      {linkingEnabled ? <DataQuery load={api.identities}>{profile => <StudioMaxLink api={api}
        initiallyLinked={profile.identities.some(identity => identity.provider === "max" && identity.verified)}
        signInAgain={() => signOut(false)} />}</DataQuery> : <>
        <p>Привязка аккаунтов и общий баланс пока недоступны. Заказы и баланс в MAX можно посмотреть в боте.</p>
        <a className="studio-inline" href={site.maxUrl} target="_blank" rel="noopener noreferrer">Открыть MAX <Icon name="external" /></a>
      </>}
    </section>
    <section className="studio-settings-card" aria-labelledby="studio-privacy-title">
      <h2 id="studio-privacy-title">Документы и согласия</h2>
      <Permissions api={api} />
    </section>
    <section className="studio-settings-card" aria-labelledby="studio-session-title">
      <h2 id="studio-session-title">Сессии</h2>
      <div className="studio-actions">
        <button type="button" className="studio-button studio-button--line" disabled={busy} onClick={() => signOut(false)}>Выйти</button>
        <button type="button" className="studio-inline" disabled={busy} onClick={() => confirm.current?.showModal()}>Выйти на всех устройствах</button>
      </div>
    </section>
    <dialog className="studio-dialog studio-confirm" ref={confirm} aria-labelledby="studio-confirm-title">
      <div className="studio-dialog-body">
        <h2 id="studio-confirm-title">Выйти на всех устройствах?</h2>
        <p>Все сессии кабинета будут завершены. Для нового входа понадобится код из письма.</p>
        <div className="studio-actions">
          <button type="button" className="studio-button" onClick={() => { confirm.current?.close(); signOut(true); }} disabled={busy}>Завершить все сессии</button>
          <button type="button" className="studio-button studio-button--line" onClick={() => confirm.current?.close()} autoFocus>Отмена</button>
        </div>
      </div>
    </dialog>
  </div>;
}

export function OwnerStudio({ api, path, admin, linkingEnabled, imageCommerce = false, busy, error, signOut }: {
  api: AccountApi; path: string; admin: boolean; linkingEnabled: boolean; imageCommerce?: boolean; busy: boolean; error: string; signOut: (all: boolean) => void;
}) {
  const page = pageFor(path);
  const [menu, setMenu] = useState(false);
  const menuToggle = useRef<HTMLButtonElement>(null);
  const title = navigation.find(([item]) => page === item)![1];
  useEffect(() => {
    if (!menu) return;
    const close = (event: KeyboardEvent) => {
      if (event.key === "Escape") { setMenu(false); menuToggle.current?.focus(); }
    };
    document.addEventListener("keydown", close);
    return () => document.removeEventListener("keydown", close);
  }, [menu]);
  return <div className="studio-ui studio-layout" data-season={seasonId}>
    <a className="studio-skip" href="#studio-main">К содержимому</a>
    <header className="studio-header">
      <StudioBrand />
      <div className="studio-header-actions">
        <a className="studio-inline studio-to-site" href="/">На сайт <Icon name="external" /></a>
        <a className="studio-header-settings" href={settingsUrl} aria-label="Настройки кабинета"><Icon name="settings" /></a>
        <button className="studio-menu-toggle" ref={menuToggle} type="button" aria-expanded={menu}
          aria-controls="studio-sidebar" aria-label={menu ? "Закрыть меню" : "Открыть меню"} onClick={() => setMenu(!menu)}>
          <Icon name="menu" />
        </button>
      </div>
    </header>
    <aside id="studio-sidebar" className={"studio-sidebar" + (menu ? " studio-sidebar--open" : "")}>
      <Navigation page={page} admin={admin} />
      <div className="studio-sidebar-foot">
        <a className="studio-inline" href="/contacts/">Помощь <Icon name="external" /></a>
        <button className="studio-inline studio-sidebar-logout" type="button" disabled={busy} onClick={() => signOut(false)}>Выйти <Icon name="logout" /></button>
      </div>
    </aside>
    <main className="studio-main" id="studio-main" tabIndex={-1}>
      {error && <p className="studio-error" role="alert">{error}</p>}
      {page !== "home" && <div className="studio-page-heading"><h1>{title}</h1>
        {(page === "orders" || page === "works") && imageCommerce &&
          <a className="studio-button" href="/account/?section=services&create=postcard">Создать новую открытку</a>}
        {page === "services" && !imageCommerce && <p>Посмотрите примеры и тарифы. Заказы сейчас оформляются в MAX.</p>}
        {page === "balance" && <p>{linkingEnabled ? "Генерации открыток и карт желаний" : "Права, доступные в кабинете Web. Общий баланс с MAX пока закрыт."}</p>}
      </div>}
      {page === "home" ? <Dashboard api={api} linkingEnabled={linkingEnabled} imageCommerce={imageCommerce} />
        : page === "services" ? (imageCommerce ? <Commerce api={api} navigate={() => () => {}} /> : <ServiceGrid items={products} />)
        : page === "orders" ? <OrdersPanel api={api} readOnly={!imageCommerce} working={imageCommerce} empty={<StudioEmpty icon="orders" title="Заказов в Web пока нет">
            Здесь будут появляться статусы ваших заказов на сайте.
          </StudioEmpty>} />
        : page === "works" ? <WorksPanel api={api} showNotice={false}
            empty={filtered => <StudioEmpty icon="works" title={filtered ? "Работ этого типа пока нет" : "Здесь будут ваши работы"}>
              {filtered ? "Выберите другой тип в фильтре." : "Готовые открытки, фото и видео будут собраны здесь."}
            </StudioEmpty>} />
        : page === "balance" && (linkingEnabled || imageCommerce) ? <LinkedBalance api={api} linkingEnabled={linkingEnabled} expanded />
        : page === "balance" ? <DataQuery load={api.entitlements}>{items => items.rights.length
            ? <Grants entitlements={{ ...items, shared_images: null, max_reference: null }} />
            : <StudioEmpty icon="balance" title="Нет доступных прав в Web" action={false}>
                Активные пакеты MAX можно посмотреть в боте.
              </StudioEmpty>}</DataQuery>
        : page === "settings" ? <Settings api={api} linkingEnabled={linkingEnabled} busy={busy} signOut={signOut} />
        : admin && imageCommerce ? <AdminReport api={api} />
        : admin ? <DataQuery load={api.ownerSummary}>{summary => <section className="studio-admin-grid" aria-label="Сводка Web">
            {([["Учётные записи Web", summary.accounts], ["Заказы Web", summary.orders], ["Работы Web", summary.works]] as const).map(([label, total]) =>
              <div className="studio-admin-card" key={label}><h2>{label}</h2><strong>{total}</strong></div>)}
          </section>}</DataQuery> : <StudioEmpty icon="admin" title="Доступ ограничен" action={false}>Раздел доступен администраторам кабинета.</StudioEmpty>}
    </main>
    <Navigation page={page} admin={admin} mobile />
  </div>;
}
