import { exampleFor, site } from "./config.ts";
import { release } from "./release.ts";
import { responsiveMedia } from "./responsive-media.ts";
import { serviceSeo } from "./service-seo.ts";
import { routes } from "./site.ts";
import type { Route } from "./site.ts";
import { tariffs } from "./tariffs.ts";

export type BuildMode = "preview" | "production";
export function escape(value: string) {
  return value.replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!,
  );
}
const absolute = (path: string) => new URL(path, site.origin).href;
const brandImage = "/media/hero/og-cover.png";
export const pageUrl = (path: string) => absolute(path === "/" ? "/" : path.replace(/\/+$/, "") + "/");
const durations: Record<string, string> = {
  "animation-horizontal": "PT5.042S", mom: "PT60.01S", music: "PT35.989S", santa: "PT20.01S",
};

export function indexable(route: Route, mode: BuildMode) {
  return mode === "production" && !route.noindex &&
    !["legal", "private", "notfound"].includes(route.kind);
}

function structuredData(route: Route) {
  const page = pageUrl(route.path);
  const publisher = { "@type": "Organization", "@id": absolute("/#organization"), name: release.operator ?? site.name,
                      url: absolute("/"), logo: absolute(site.logo ?? brandImage) };
  const website = { "@type": "WebSite", "@id": absolute("/#website"), name: site.name, url: absolute("/"), inLanguage: "ru",
                    publisher: { "@id": publisher["@id"] } };
  const crumbs = [{ name: "Главная", item: absolute("/") }];
  if (route.article) crumbs.push({ name: "Статьи", item: pageUrl("/blog") });
  if (route.path === "/photosessions/new-year") crumbs.push({ name: "Нейрофотосессии", item: pageUrl("/photosessions") });
  if (route.path !== "/") crumbs.push({ name: route.article?.title ?? serviceSeo[route.path]?.heading ?? route.title, item: page });
  const graph: object[] = [publisher, website];
  if (crumbs.length > 1) graph.push({
    "@type": "BreadcrumbList",
    itemListElement: crumbs.map((crumb, index) => ({ "@type": "ListItem", position: index + 1, ...crumb })),
  });
  const product = route.product;
  if (product) {
    const offerRows = tariffs[serviceSeo[route.path].tariff ?? ""] ?? [];
    graph.push({
      "@type": "Service", "@id": page + "#service", name: serviceSeo[route.path].heading,
      serviceType: product.name, description: route.description, url: page,
      provider: { "@id": publisher["@id"] },
      ...(offerRows.length ? { offers: offerRows.map(offer => ({
        "@type": "Offer", name: offer.name, price: offer.rubles, priceCurrency: "RUB", url: page,
      })) } : {}),
    });
    const video = exampleFor(product.id);
    if (video?.kind === "video" && video.src) graph.push({
      "@type": "VideoObject", name: video.title,
      description: video.title + ". Демонстрационный пример услуги «" + product.name + "».",
      thumbnailUrl: [absolute(video.poster)], contentUrl: absolute(video.src), inLanguage: "ru",
      isPartOf: { "@id": page + "#service" }, duration: durations[video.id],
      ...(release.videoPublicationDates?.[video.id] ? { uploadDate: release.videoPublicationDates[video.id] } : {}),
    });
  }
  if (route.article) graph.push({
    "@type": "Article", headline: route.article.title, description: route.description,
    image: [absolute(route.article.cover)], datePublished: route.article.published,
    inLanguage: "ru", mainEntityOfPage: page, author: { "@id": publisher["@id"] }, publisher: { "@id": publisher["@id"] },
  });
  return JSON.stringify({ "@context": "https://schema.org", "@graph": graph }).replaceAll("<", "\\u003c");
}

const meta = (attribute: "name" | "property", key: string, value: string) =>
  '<meta ' + attribute + '="' + key + '" content="' + escape(value) + '">';

export function head(route: Route, mode: BuildMode) {
  const url = pageUrl(route.path);
  const example = route.product ? exampleFor(route.product.id) : undefined;
  const image = route.article?.cover ?? (example?.fictionalCharacters ? example.poster : brandImage);
  const { width, height } = responsiveMedia[image] ?? {};
  const data = [
    '<title>' + escape(route.title) + '</title>',
    meta("name", "description", route.description),
    meta("name", "robots", indexable(route, mode) ? "index,follow,max-image-preview:large" : "noindex,nofollow"),
    '<link rel="canonical" href="' + escape(url) + '">',
    meta("property", "og:locale", "ru_RU"),
    meta("property", "og:type", route.article ? "article" : "website"),
    meta("property", "og:site_name", site.name),
    meta("property", "og:title", route.title),
    meta("property", "og:description", route.description),
    meta("property", "og:url", url),
    meta("property", "og:image", absolute(image)),
    meta("property", "og:image:alt", route.article?.title ?? (image === brandImage ? site.name : example?.title ?? site.name)),
    meta("name", "twitter:card", "summary_large_image"),
  ];
  if (width && height) data.push(meta("property", "og:image:width", String(width)), meta("property", "og:image:height", String(height)));
  if (mode === "production" && route.path === "/") {
    if (release.googleVerification) data.push(meta("name", "google-site-verification", release.googleVerification));
    if (release.yandexVerification) data.push(meta("name", "yandex-verification", release.yandexVerification));
  }
  if (!route.noindex && route.kind !== "notfound") {
    data.push('<script type="application/ld+json">' + structuredData(route) + '</script>');
  }
  return data.join("");
}

export function robots(mode: BuildMode) {
  if (mode === "preview") return "User-agent: *\nDisallow: /\n";
  // Allow crawlers to see noindex on the harmless static sign-in placeholders.
  // Restricted HTTP endpoints are protected independently by the server.
  return "User-agent: *\nDisallow: /api/\nDisallow: /admin/\nDisallow: /__account-test/\nDisallow: /prodamus/\nSitemap: " + site.origin + "/sitemap.xml\n";
}

export function sitemap(mode: BuildMode, pages = routes) {
  return '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
    pages.filter(route => indexable(route, mode)).map(route => '<url><loc>' + escape(pageUrl(route.path)) + '</loc>' +
      (route.article ? '<lastmod>' + route.article.published + '</lastmod>' : "") + '</url>').join("") + "</urlset>";
}
