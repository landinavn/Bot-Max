import dimensions from "../content/public-stats.json" with { type: "json" };
import max from "../content/max-attribution.json" with { type: "json" };

export type Source = typeof dimensions.sources[number];
export type MaxSource = keyof typeof max.sources;
export type SearchSource = "yandex_organic" | "google_organic";
const siteSourceKey = "wish:site-source";
let source: Source = "direct";

export function organicSource(referrer: string): SearchSource | undefined {
  try {
    const source = new URL(referrer);
    if (!["https:", "http:"].includes(source.protocol)) return undefined;
    if (["yandex.ru", "www.yandex.ru", "ya.ru", "yandex.com", "yandex.kz", "yandex.by"].includes(source.hostname)) return "yandex_organic";
    if (["google.ru", "www.google.ru", "google.com", "www.google.com"].includes(source.hostname)) return "google_organic";
  } catch {
    // Referrer may be missing.
  }
}

const paidMedia = new Set(["cpc", "ppc", "paid", "paid_search", "cpm", "paid_social", "display"]);
const yandexTags = new Set(["yandex", "yandex_direct", "yandex_ads"]);
export function marker(params: URLSearchParams, name: string) {
  const values = params.getAll(name);
  return values.length === 1 ? values[0].toLowerCase() : "";
}

function classify(params: URLSearchParams, referrer: string, origin: string): Source {
  const tag = marker(params, "utm_source");
  const medium = marker(params, "utm_medium");
  if (/^\d{1,32}$/.test(marker(params, "yclid")) || (paidMedia.has(medium) && yandexTags.has(tag))) return "yandex_paid";
  if ((paidMedia.has(medium) && tag === "google") || ["gclid", "gbraid", "wbraid"].some(name => params.has(name))) return "google_paid";
  if (paidMedia.has(medium)) return "other_paid";
  if (medium === "organic" && tag === "yandex") return "yandex_organic";
  if (medium === "organic" && tag === "google") return "google_organic";
  if (medium === "email") return "email";
  if (medium === "social") return "social";
  if (params.has("utm_source") || params.has("utm_medium") || params.has("utm_campaign")) return "other_campaign";
  const search = organicSource(referrer);
  if (search) return search;
  if (!referrer) return "direct";
  try {
    const from = new URL(referrer);
    if (from.origin === origin) return "internal";
    if (["vk.com", "ok.ru", "t.me", "max.ru", "www.vk.com"].includes(from.hostname)) return "social";
  } catch { /* Report only the bounded referrer category. */ }
  return "referral";
}

export function initTrafficSource() {
  source = classify(new URLSearchParams(location.search), document.referrer, location.origin);
  try {
    if (source === "internal") {
      const previous = sessionStorage.getItem(siteSourceKey);
      if (previous && dimensions.sources.includes(previous) && previous !== "internal") source = previous;
    } else {
      sessionStorage.setItem(siteSourceKey, source);
    }
  } catch { /* The current page still has a source when storage is disabled. */ }
}

export function pageSource(): Source {
  return source;
}

export function maxSource(): MaxSource {
  return Object.hasOwn(max.sources, source) ? source as MaxSource : "other";
}
