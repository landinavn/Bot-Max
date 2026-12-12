import { seasonId, SeasonalDecoration } from "./seasonal.tsx";
import { articles } from "./articles.ts";
import type { Article } from "./articles.ts";
import { serviceSeo } from "./service-seo.ts";
import { santaPrices, tariffs } from "./tariffs.ts";
import { Home } from "./showcases.tsx";
import { useEffect, useState } from "react";
import { commonFAQ, products } from "./catalog.ts";
import { media } from "./config.ts";
import type { Route } from "./site.ts";
import {
  FAQ,
  MediaPlayer,
  Picture,
  Footer,
  Gallery,
  Header,
  OrderAction,
  ProductVisual,
  MobileNav,
  ProductGrid,
  SectionHeading,
} from "./components.tsx";
import { trackEvent } from "./analytics.ts";
import { AnalyticsControls, LegalPage } from "./Legal.tsx";
import { legalPages, publicHref } from "./release.ts";
import { PrivateEntry } from "./account/entry.tsx";

function ProductPage({ route }: { route: Route }) {
  const p = route.product!;
  const seo = serviceSeo[route.path];
  const formatExample = ["multstudio", "custom-order"].includes(p.id) ? media.find(item => item.id === "mom") : undefined;
  const prices = seo.tariff ? tariffs[seo.tariff] : undefined;
  const festivePostcards = p.id === "postcards" && seasonId === "new-year";
  const [family, setFamily] = useState(false);
  const destination = route.path === "/photosessions/new-year" ? "photosessions-new-year" :
    p.id === "ded-moroz" && family ? "ded-moroz-family" : undefined;
  useEffect(() => {
    if (location.hash === "#family") setFamily(true);
  }, []);
  return (
    <>
      <div className="container breadcrumbs">
        <a href="/">Главная</a>
        <span>/</span>
        <a href="/#catalog">Каталог</a>
        <span>/</span>
        <span>
          {route.path.includes("/new-year") ? "Новогодняя фотосессия" : p.name}
        </span>
      </div>
      <section className={"product-hero container " + p.color + (festivePostcards ? " season-stage" : "")}>
        {festivePostcards && <SeasonalDecoration />}
        <div>
          <p className="eyebrow">{p.name}</p>
          <h1>{seo.heading}</h1>
          <p className="lead">{p.intro}</p>
          <OrderAction
            product={p}
            maxDestination={destination}
            label={
              p.id === "custom-order" ? "Обсудить идею в MAX" : "Создать в MAX"
            }
          />
          <p className="small-note">{p.pricing.note}</p>
          {p.id === "postcards" && (
            <p className="free-product-note">
              Первая генерация открытки — бесплатно. Проверка доступности — в
              MAX.
            </p>
          )}
        </div>
        <figure className={"product-main-visual visual-" + p.id}>
          {formatExample ? <MediaPlayer item={formatExample} eager /> : <ProductVisual productId={p.id} eager playable />}
          <figcaption>{p.id === "animation" ? "Пример оживления семейной фотографии" : formatExample ? "Пример мультформата из каталога" : "Реальный пример · ваш результат создаётся по вашим фото и словам"}</figcaption>
        </figure>
      </section>
      {festivePostcards && <section className="section container" aria-labelledby="season-postcards-title">
        <div className="season-postcard-collection">
          <SeasonalDecoration />
          <p className="eyebrow">Новогодняя коллекция</p>
          <h2 id="season-postcards-title">Праздничные открытки для близких</h2>
          <div className="season-postcard-grid">
            {([["ny-card", "Семейная открытка"], ["ny-child", "Открытка для ребёнка"], ["ny-couple", "Открытка для двоих"]] as const).map(([id, title]) => {
              const art = media.find(item => item.id === id);
              return art && <article className="season-postcard-card" key={id}>
                <Picture src={art.poster} alt={art.title} sizes="(max-width: 760px) 90vw, 30vw" />
                <div><h3>{title}</h3><OrderAction product={p} label="Создать открытку в MAX" /></div>
              </article>;
            })}
          </div>
        </div>
      </section>}
      {p.id === "ded-moroz" && (
        <section id="family" className="section container">
          <SectionHeading
            eyebrow="Чудо для каждого"
            title="Одному ребёнку или всей семье?"
            text="Каждому — своё имя, свои маленькие победы и добрые слова."
          />
          <div className="family-options">
            <button aria-pressed={!family} onClick={() => setFamily(false)}>
              <span>01</span>
              <strong>Одному ребёнку</strong>
              <p>Дед Мороз произносит имя, рассказывает об увлечениях и озвучивает пожелание. Текст и произношение можно проверить перед сборкой видео.</p>
            </button>
            <button aria-pressed={family} onClick={() => setFamily(true)}>
              <span>02–06</span>
              <strong>Нескольким детям</strong>
              <p>Одно именное видео для двух–шести детей. Укажите домашнее имя, возраст и один факт о каждом ребёнке. Общее фото можно пропустить.</p>
            </button>
          </div>
          <p className="family-detail">Для семейного поздравления добавьте общее пожелание. Переслушайте озвучку и проверьте, что каждое имя произнесено правильно.</p>
          <OrderAction product={p} maxDestination={destination} label="Выбрать вариант в MAX" />
        </section>
      )}
      <section className="section container service-copy">
        <h2>{p.id === "ded-moroz" ? "Как подготовить именное поздравление" : "Что подготовить к заказу"}</h2>
        {seo.body.map(paragraph => <p key={paragraph}>{paragraph}</p>)}
        <ul className="editorial-links">{seo.links.map(([link, label]) => <li key={link}><a className="text-link" href={publicHref(link)}>{label}</a></li>)}</ul>
      </section>
      <section className="section container">
        <SectionHeading
          eyebrow="Для ваших поводов"
          title="Идеи, с которых можно начать"
        />
        <div className="use-grid">
          {p.uses.map((use, index) => (
            <article key={use}>
              <span aria-hidden="true">✧</span>
              <h3>{use}</h3>
              <p>{p.features[index] ?? p.summary}</p>
            </article>
          ))}
        </div>
      </section>
      <section className="soft-section">
        <div className="container section">
          <SectionHeading
            eyebrow="Шаг за шагом"
            title="Как создаётся ваша история"
          />
          <ol className="product-steps">
            {p.steps.map((step) => (
              <li key={step}>{step}</li>
            ))}
          </ol>
        </div>
      </section>
      <section className="section container">
        <SectionHeading
          eyebrow="Вдохновение"
          title="Как это может выглядеть"
          text="Посмотрите примеры сервиса и выберите настроение для своего подарка."
        />
        {["postcards","photosessions","vision-board","animation"].includes(p.id) ? <Gallery items={media.filter(item=>item.category===p.id)} showCategories={false} photoFilters={p.id==="photosessions"} layout={p.id==="photosessions" ? "photo-rail" : p.id==="postcards" ? "postcard-collection" : "product-collection"}/> : <div className="product-example">
          <ProductVisual productId={p.id} />
          <div>
            <h3>{p.label}</h3>
            <p>{p.summary}</p>
            <a className="text-link" href={publicHref("/gallery")}>
              Посмотреть галерею
            </a>
          </div>
        </div>}
      </section>
      <section className="container pricing-note">
        <div>
          <h2>Тарифы и стоимость</h2>
          {prices ? <ul className="tariff-list">{prices.map(price => <li key={price.name}>
            <span>{price.name}</span> <strong>{price.rubles} ₽</strong>
          </li>)}</ul> : seo.tariff === "santa" ? <>
            <p>Один тариф для индивидуального и семейного видео. Даты указаны по московскому времени.</p>
            <ul className="tariff-list">{santaPrices.map(price => <li key={price.dates}><span>{price.dates}</span> <strong>{price.rubles} ₽</strong></li>)}</ul>
          </> : <p>Стоимость и сроки рассчитываются после согласования замысла и объёма работы.</p>}
          <p>{p.pricing.note}</p>
        </div>
        <OrderAction product={p} maxDestination={destination} label="Узнать стоимость в MAX" />
      </section>
      <section className="section container faq-section">
        <SectionHeading title="Что ещё важно знать" />
        <FAQ items={p.faq} />
      </section>
      <section className="section container">
        <SectionHeading
          eyebrow="Ещё немного волшебства"
          title="Может понравиться"
        />
        <ProductGrid
          items={products.filter((other) => other.id !== p.id).slice(0, 3)}
        />
      </section>
    </>
  );
}
function tariffSummary(path: string) {
  const group = serviceSeo[path].tariff;
  if (group === "santa") return "Сезонные тарифы на странице услуги.";
  return tariffs[group ?? ""]?.map(offer => offer.name + " " + offer.rubles + " ₽").join(" · ")
    ?? "Стоимость согласуется индивидуально.";
}

function RelatedOffers({ paths }: { paths: string[] }) {
  return <ul className="editorial-links">{paths.map(path => <li key={path}>
    <a className="text-link" href={publicHref(path)}>{products.find(product => product.path === path)?.name}</a>
    <p>{tariffSummary(path)}</p>
  </li>)}</ul>;
}

function ArticlePage({ article }: { article: Article }) {
  return <article className="container section editorial-page">
    <nav className="breadcrumbs" aria-label="Хлебные крошки"><a href="/">Главная</a><span>/</span><a href={publicHref("/blog")}>Статьи</a></nav>
    <h1>{article.title}</h1>
    <p className="lead">{article.description}</p>
    <Picture src={article.cover} alt={article.title} eager sizes="(max-width: 767px) 92vw, 680px" />
    {article.sections.map(({ heading, text }, index) => <section key={index}>
      <h2>{heading}</h2>
      {text.split(/\n\s*\n/).map((part, i) => <p key={i}>{part}</p>)}
    </section>)}
    <h2>Услуги и тарифы по теме</h2>
    <RelatedOffers paths={article.products} />
    <h2>Вопросы по заказу</h2>
    <FAQ items={article.products.flatMap(path => products.find(product => product.path === path)?.faq.slice(0, 1) ?? [])} />
  </article>;
}
function Journal() {
  return <section className="container section journal">
    <h1>Статьи о подарках, фотографиях и картах желаний</h1>
    <p className="page-intro">Советы по подготовке фото, пожеланий и семейных историй для подарка.</p>
    <div className="journal-grid">{articles.map(article => <article key={article.slug}>
      <a href={publicHref("/blog/" + article.slug)}>
        <Picture src={article.cover} alt={article.title} sizes="(max-width: 767px) 92vw, 28vw" />
        <h2>{article.title}</h2>
      </a>
      <p>{article.description}</p>
    </article>)}</div>
    <h2>Услуги из статей</h2>
    <RelatedOffers paths={["/vision-board", "/postcards", "/ded-moroz"]} />
    <FAQ items={[["Где посмотреть результат до заказа?", "Примеры изображений и видео есть в статьях и на страницах соответствующих услуг."]]} />
  </section>;
}
function Prices() {
  return (
    <section className="section container">
      <p className="eyebrow">Подарок под ваш повод</p>
      <h1>Стоимость услуг</h1>
      <p className="page-intro">
        Выберите продукт — актуальная стоимость и доступные акции появятся в MAX
        перед оплатой. На сайте нет отдельного расчёта или формы платежа.
      </p>
      <div className="prices-list">
        {products
          .filter((p) => p.mode !== "coming_soon")
          .map((p) => (
            <article key={p.id}>
              <div>
                <h2>
                  <a href={publicHref(p.path)}>{p.name}</a>
                </h2>
                <p>{tariffSummary(p.path)}</p>
              </div>
              <OrderAction
                product={p}
                label="Посмотреть в MAX"
                className="button button-outline"
              />
            </article>
          ))}
      </div>
      <p><a className="text-link" href={publicHref("/gallery")}>Сравнить примеры изображений, видео и открыток</a></p>
      <div className="faq-section">
        <SectionHeading title="Об оплате" />
        <FAQ items={commonFAQ.slice(1, 4)} />
      </div>
    </section>
  );
}
export function App({ route }: { route: Route }) {
  useEffect(() => {
    if (matchMedia('(prefers-reduced-motion: reduce)').matches || !('IntersectionObserver' in window)) return;
    const elements = Array.from(document.querySelectorAll<HTMLElement>('.reveal'));
    const observer = new IntersectionObserver(entries=>entries.forEach(entry=>{
      if(entry.isIntersecting){(entry.target as HTMLElement).dataset.reveal='shown';observer.unobserve(entry.target);}
    }), {rootMargin:'0px 0px 80px 0px', threshold:0.03});
    elements.forEach(element=>{element.dataset.reveal='pending';observer.observe(element);});
    return ()=>{observer.disconnect();elements.forEach(element=>delete element.dataset.reveal);};
  }, []);
  useEffect(() => {
    if (route.kind === "product" && route.product)
      trackEvent("product_view", { product: route.product.id });
  }, [route]);
  return (
    <>
      <a className="skip-link" href="#main">
        Перейти к содержимому
      </a>
      <Header />
      <main id="main" className="gift-storefront" data-season={seasonId}>
        {route.kind === "home" ? (
          <Home />
        ) : route.kind === "product" ? (
          <ProductPage route={route} />
        ) : route.kind === "prices" ? (
          <Prices />
        ) : route.kind === "gallery" ? (
          <section className="section container">
            <p className="eyebrow">Немного вдохновения</p>
            <h1>У подарков есть характер.</h1>
            <p className="page-intro">
              Открытки, фотосессии, мультфильмы и песни, созданные сервисом. Откройте работу, чтобы рассмотреть или включить запись.
            </p>
            <Gallery />
            <h2>Тарифы на популярные форматы</h2>
            <RelatedOffers paths={["/postcards", "/photosessions", "/animation"]} />
            <FAQ items={[
              ["Как открыть видео или песню?", "Выберите работу в галерее и запустите проигрыватель."],
              ["Можно заказать работу с другим фото?", "Да. Откройте страницу нужной услуги и загрузите свой исходник в MAX."],
            ]} />
          </section>
        ) : route.kind === "blog" ? (
          <Journal />
        ) : route.kind === "article" ? (
          <ArticlePage article={route.article!} />
        ) : route.kind === "legal" ? (
          <LegalPage path={route.path as keyof typeof legalPages} />
        ) : route.kind === "private" ? (
          <PrivateEntry route={route} />
        ) : (
          <section className="section container private-page">
            <p className="eyebrow">Кажется, эта история ещё не написана</p>
            <h1>Страница не найдена.</h1>
            <a href="/" className="button">
              На главную
            </a>
          </section>
        )}
      </main>
      <Footer />
      {route.kind !== "private" && route.kind !== "notfound" && <AnalyticsControls settings={route.path === "/legal/cookies"} />}
      <MobileNav />
    </>
  );
}
