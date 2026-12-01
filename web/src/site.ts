import { products } from "./catalog.ts";
import type { Product } from "./catalog.ts";
import { site } from "./config.ts";
import { legalPages } from "./release.ts";
export interface Route {
  path: string;
  title: string;
  description: string;
  kind:
    "home" | "product" | "gallery" | "prices" | "legal" | "notfound";
  product?: Product;
  noindex?: boolean;
}
const productTitles: Record<string, string> = {
  postcards: "Персональные открытки с вашим фото — Нейрофото",
  "vision-board": "Карта желаний по фотографии — Нейрофото",
  photosessions: "Нейрофотосессии по фото — Нейрофото",
  "musical-postcards": "Музыкальная открытка с персональной песней — Нейрофото",
  songs: "Персональная песня с вашими словами — Нейрофото",
  animation: "Оживление фотографий — Нейрофото",
  cartoons: "Персональные мультфильмы по фото — Нейрофото",
  "ded-moroz": "Поздравление Деда Мороза для ребёнка или семьи — Нейрофото",
  "custom-order": "Индивидуальный творческий подарок — Нейрофото",
};
export const routes: Route[] = [
  {
    path: "/",
    title: "Персональные открытки, песни и подарки по фото — Нейрофото",
    description:
      "Открытки с вашим фото, карты желаний, нейрофотосессии, песни и видеопоздравления Деда Мороза. Выберите персональный творческий подарок.",
    kind: "home",
  },
  ...products.map((product) => ({
    path: product.path,
    title: productTitles[product.id] ?? product.name + " — Нейрофото",
    description: product.summary + " " + product.intro,
    kind: "product" as const,
    product,
  })),
  {
    path: "/photosessions/new-year",
    title: "Новогодняя нейрофотосессия — семейные образы | Нейрофото",
    description:
      "Новогодние семейные сюжеты по фотографиям: мама и дочка, семейный образ и праздничное настроение. Выбор доступных вариантов в MAX.",
    kind: "product",
    product: {
      ...products.find((p) => p.id === "photosessions")!,
      path: "/photosessions/new-year",
      name: "Новогодняя фотосессия",
      heading: "Сохраните это новогоднее тепло.",
      intro:
        "Ёлка, огоньки и ощущение дома. Выберите доступный новогодний сюжет в MAX — для семьи, мамы и дочки или другого праздничного образа.",
    },
  },
  {
    path: "/gallery",
    title: "Вдохновение и примеры творческих подарков — Нейрофото",
    description:
      "Демонстрационные примеры открыток, карт желаний, фотосессий, мультфильмов и песен. Посмотрите изображения и включите видео или аудио по запросу.",
    kind: "gallery",
  },
  {
    path: "/prices",
    title: "Каталог услуг и актуальная стоимость — Нейрофото",
    description:
      "Как узнать стоимость открыток, песен, нейрофотосессий и видео. Актуальная цена и доступные условия подтверждаются в MAX перед оплатой.",
    kind: "prices",
  },
  ...Object.entries(legalPages).map(([path, title]) => ({
    path,
    title: title + " — Нейрофото",
    description: title + " сервиса «Нейрофото».",
    kind: "legal" as const,
    noindex: path !== "/contacts",
  })),
];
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
    if (!p.pricing.source || !/^\d{4}-\d{2}-\d{2}$/.test(p.pricing.reviewedAt))
      throw Error("Missing pricing provenance");
    if (p.pricing.display && (!p.pricing.display.label.trim() || !p.pricing.display.source.trim() || !/^\d{4}-\d{2}-\d{2}$/.test(p.pricing.display.reviewedAt)))
      throw Error("Missing display pricing provenance");
  }
}
