import dimensions from "../content/public-stats.json";
import { organicSource } from "./analytics.ts";
import { release } from "./release.ts";
import type { Route } from "./site.ts";

type Source = typeof dimensions.sources[number];
const pages: Readonly<Record<string, string>> = dimensions.pages;
const campaigns: Readonly<Record<string, string>> = dimensions.campaigns;
const bots = /bot\b|crawler|spider|slurp|headless|lighthouse|preview|facebookexternalhit/i;
const paidMedia = new Set(["cpc", "ppc", "paid", "paid_search", "cpm", "paid_social", "display"]);
const yandexTags = new Set(["yandex", "yandex_direct", "yandex_ads"]);
let page: string | undefined;
let source: Source;
let campaign: string;
let opened = false;

function marker(params: URLSearchParams, name: string) {
  const values = params.getAll(name);
  return values.length === 1 ? values[0].toLowerCase() : "";
}

function classify(params: URLSearchParams, referrer: string): Source {
  const tag = marker(params, "utm_source");
  const medium = marker(params, "utm_medium");
  if (/^\d{1,32}$/.test(marker(params, "yclid")) || (paidMedia.has(medium) && yandexTags.has(tag))) return "yandex_paid";
  if ((paidMedia.has(medium) && tag === "google") || params.has("gclid")) return "google_paid";
  if (paidMedia.has(medium)) return "other_paid";
  if (medium === "email") return "email";
  if (medium === "social") return "social";
  if (params.has("utm_source") || params.has("utm_medium") || params.has("utm_campaign")) return "other_campaign";
  const search = organicSource(referrer);
  if (search) return search;
  if (!referrer) return "direct";
  try {
    const from = new URL(referrer);
    if (from.origin === location.origin) return "internal";
    if (["vk.com", "ok.ru", "t.me", "max.ru", "www.vk.com"].includes(from.hostname)) return "social";
  } catch { /* Report only the bounded referrer category. */ }
  return "referral";
}

function visible() {
  return document.visibilityState === "visible" && !(document as Document & { prerendering?: boolean }).prerendering;
}

function send(event: "open" | "max", target = "") {
  // No referrer, credentials, retry queue, persistent identifiers or arbitrary dimensions.
  void fetch("/api/public/site-stats", {
    method: "POST", headers: { "Content-Type": "application/json" }, credentials: "omit",
    referrerPolicy: "no-referrer", mode: "same-origin", redirect: "error", cache: "no-store", keepalive: true,
    body: JSON.stringify({ event, page, source, campaign, target }),
  }).catch(() => { /* Statistics may be unavailable. Navigation remains independent. */ });
}

function countOpen() {
  if (opened || !visible()) return;
  opened = true;
  send("open");
}

export function initPublicStats(route: Route) {
  if (!release.publicStats || page || bots.test(navigator.userAgent) || route.kind === "private" || route.kind === "notfound") return;
  page = pages[route.path] ?? (route.kind === "article" ? "articles" : route.kind === "legal" ? "legal" : undefined);
  if (!page) return;
  const query = new URLSearchParams(location.search);
  source = classify(query, document.referrer);
  const tag = marker(query, "utm_campaign");
  campaign = tag && Object.hasOwn(campaigns, tag) && campaigns[tag] === source
    ? tag : query.has("utm_campaign") ? "other" : "none";
  const open = () => {
    countOpen();
    if (opened) {
      document.removeEventListener("visibilitychange", open);
      document.removeEventListener("prerenderingchange", open);
    }
  };
  document.addEventListener("visibilitychange", open);
  document.addEventListener("prerenderingchange", open);
  open();
}

export function countPublicMaxClick(trusted: boolean, product?: string) {
  if (!page || !trusted || !visible()) return;
  countOpen();
  send("max", product || "general");
}
