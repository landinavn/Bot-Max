import { articles } from "./articles.ts";
import type { Article } from "./articles.ts";
import { serviceSeo } from "./service-seo.ts";
import { products } from "./catalog.ts";
import type { Product } from "./catalog.ts";
import { site } from "./config.ts";
export interface Route {
  path: string;
  title: string;
  description: string;
  kind:
    "home" | "product" | "gallery" | "prices" | "blog" | "private" | "legal" | "notfound" | "article";
  product?: Product;
  article?: Article;
  noindex?: boolean;
}
export const legalTitles = {
  "/legal/offer": "Оферта",
  "/legal/privacy": "Политика конфиденциальности",
  "/legal/consent": "Согласие на обработку данных",
  "/legal/photo-rules": "Правила работы с фотографиями",
  "/legal/cookies": "Использование файлов cookie",
  "/contacts": "Контакты",
} as const;
export function buildRoutes(items = articles): Route[] {
  return [
    {
      path: "/",
      title: "Персональные открытки, песни и подарки по фото — Нейрофото",
      description:
        "Открытки с вашим фото, карты желаний, нейрофотосессии, песни и видеопоздравления Деда Мороза. Выберите персональный творческий подарок.",
      kind: "home",
    },
    ...products.map((product) => ({
      path: product.path,
      title: serviceSeo[product.path].title,
      description: serviceSeo[product.path].description,
      kind: "product" as const,
      product,
      noindex: product.mode === "coming_soon",
    })),
    {
      path: "/photosessions/new-year",
      title: serviceSeo["/photosessions/new-year"].title,
      description: serviceSeo["/photosessions/new-year"].description,
      kind: "product",
      product: {
        ...products.find((p) => p.id === "photosessions")!,
        heading: "Сохраните это новогоднее тепло.",
        intro:
          "Ёлка, огоньки и ощущение дома. Выберите доступный новогодний сюжет в MAX — для семьи, мамы и дочки или другого праздничного образа.",
      },
    },
    {
      path: "/gallery",
      title: "Вдохновение и примеры творческих подарков — Нейрофото",
      description:
        "Реальные примеры открыток, карт желаний, фотосессий, мультфильмов и песен. Посмотрите изображения и включите видео или аудио по запросу.",
      kind: "gallery",
    },
    {
      path: "/prices",
      title: "Каталог услуг и актуальная стоимость — Нейрофото",
      description:
        "Как узнать стоимость открыток, песен, нейрофотосессий и видео. Актуальная цена и доступные условия подтверждаются в MAX перед оплатой.",
      kind: "prices",
    },
    {
      path: "/blog",
      title: "Статьи о подарках, фотографиях и картах желаний — Нейрофото",
      description: "Практические советы по открыткам, картам желаний 2027 и семейным видеопоздравлениям. Подготовьте фото, текст или личные детали для подарка.",
      kind: "blog",
    },
    ...items.map(article => ({
      path: "/blog/" + article.slug,
      title: article.seoTitle,
      description: article.description,
      kind: "article" as const,
      article,
    })),
    ...[
      "/login",
      "/account",
      "/account/works",
      "/account/orders",
      "/account/balance",
      "/account/linking",
      "/account/privacy",
      "/account/settings",
      "/account/data-requests",
    ].map((path) => ({
      path,
      title: (path === "/login" ? "Вход в кабинет" : "Личный кабинет" + (path.slice("/account".length) ? " · " + path.split("/").at(-1) : "")) + " — Нейрофото",
      description:
        "Веб-кабинет ещё не подключён. Заказы доступны в действующем MAX-боте.",
      kind: "private" as const,
      noindex: true,
    })),
    ...Object.entries(legalTitles).map(([path, title]) => ({
      path,
      title: title + " — Нейрофото",
      description: "Сведения и документы сервиса.",
      kind: "legal" as const,
      noindex: true,
    })),
  ];
}
export const routes = buildRoutes();
export function routeFor(path: string): Route {
  const clean = path.replace(/\/+$/, "") || "/";
  return (
    routes.find((r) => r.path === clean) ?? {
      path: clean,
      title: "Страница не найдена — Нейрофото",
      description: "Выберите продукт в каталоге творческих подарков.",
      kind: "notfound",
      noindex: true,
    }
  );
}
export function validateCatalogue(items: Product[] = products) {
  if (
    new Set(items.map((p) => p.id)).size !== items.length ||
    new Set(items.map((p) => p.path)).size !== items.length
  )
    throw Error("Duplicate product");
  const max = new URL(site.maxUrl);
  if (
    max.protocol !== "https:" ||
    max.hostname !== "max.ru" ||
    max.search ||
    max.hash
  )
    throw Error("Invalid MAX URL");
  for (const p of items) {
    if (!["max_redirect", "web_enabled", "coming_soon"].includes(p.mode))
      throw Error("Invalid mode");
    if (
      p.mode === "web_enabled" &&
      (!site.webOrdering ||
        !p.webPath?.startsWith("/") ||
        p.webPath.startsWith("//"))
    )
      throw Error("Web ordering is not connected");
    if (!p.pricing.source || !/^\d{4}-\d{2}-\d{2}$/.test(p.pricing.reviewedAt))
      throw Error("Missing pricing provenance");
    if (p.pricing.display && (!p.pricing.display.label.trim() || !p.pricing.display.source.trim() || !/^\d{4}-\d{2}-\d{2}$/.test(p.pricing.display.reviewedAt)))
      throw Error("Missing display pricing provenance");
  }
}
