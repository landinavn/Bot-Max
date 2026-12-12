import { products } from "./catalog.ts";
import { site } from "./config.ts";
import { release } from "./release.ts";
import max from "../content/max-attribution.json" with { type: "json" };
import { maxSource, organicSource } from "./traffic-source.ts";
import type { SearchSource } from "./traffic-source.ts";

type AnalyticsEvent = "product_view" | "product_click" | "gallery_view" | "max_redirect"
  | "signup_started" | "generation_started" | "payment_started" | "payment_success";
type Consent = "allowed" | "denied";
type Metrika = ((...args: unknown[]) => void) & { a?: unknown[][]; l?: number };

declare global {
  interface Window { ym?: Metrika }
}

const consentKey = "wish:analytics-choice";
const attributionKey = "wish:attribution";
let consent: Consent | undefined;
let visit: Record<string, string> = {};
let metrikaActive = false;
const searchKey = "wish:organic-source";
let searchSource: SearchSource | undefined;

export function trackEvent(name: AnalyticsEvent, payload: { product?: string; category?: string } = {}) {
  if (typeof window === "undefined") return;
  const detail: { name: AnalyticsEvent; product?: string; category?: string } = { name };
  if (payload.product && products.some(p => p.id === payload.product)) detail.product = payload.product;
  if (payload.category && /^[a-z-]{1,30}$/.test(payload.category)) detail.category = payload.category;
  window.dispatchEvent(new CustomEvent("wish:analytics", { detail }));
}

export function attribution(search: string) {
  const values: Record<string, string> = {};
  const q = new URLSearchParams(search);
  for (const key of ["utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"]) {
    const [value, extra] = q.getAll(key);
    if (!extra && value && /^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$/.test(value)) values[key] = value;
  }
  const clicks = q.getAll("yclid");
  if (clicks.length === 1 && /^[0-9]{1,32}$/.test(clicks[0])) values.yclid = clicks[0];
  return values;
}

export function maxGoal(path: string, product?: string) {
  const clean = path.replace(/\/+$/, "");
  if (clean === "/photosessions/new-year") return "max_click_photosessions_new_year";
  const id = products.find(p => p.path === clean)?.id ?? products.find(p => p.id === product)?.id;
  return id ? "max_click_" + id.replaceAll("-", "_") : "max_click";
}

export function botUrl(destination = "general", tagged = false) {
  const url = new URL(site.maxUrl);
  const target = max.destinations.includes(destination) ? destination : "general";
  const category = tagged ? maxSource() : "other";
  const yclid = tagged && category === "yandex_paid" && consent === "allowed" && /^[0-9]{1,32}$/.test(visit.yclid ?? "")
    ? "--" + visit.yclid : "";
  url.searchParams.set("start", `site_${category}--${target}${yclid}`);
  return url.href;
}

export function refreshMaxLinks() {
  for (const link of document.querySelectorAll<HTMLAnchorElement>("a[data-max]")) {
    link.href = botUrl(link.dataset.maxDestination || link.dataset.max, true);
  }
}

function readVisit() {
  try {
    const saved = new URLSearchParams(JSON.parse(sessionStorage.getItem(attributionKey) ?? "{}"));
    visit = attribution(saved.toString());
  } catch {
    // Navigation remains available when storage is disabled.
  }
  const current = attribution(location.search);
  if (current.yclid || current.utm_source || !Object.keys(visit).length) visit = current;
  const previous = organicSource(document.referrer);
  const query = new URLSearchParams(location.search);
  const tagged = Boolean(current.yclid || current.utm_source || ["gclid", "gbraid", "wbraid"].some(key => query.has(key)));
  try {
    const saved = sessionStorage.getItem(searchKey);
    searchSource = previous ?? (saved === "yandex_organic" || saved === "google_organic" ? saved : undefined);
    if (tagged) searchSource = undefined;
    if (searchSource) sessionStorage.setItem(searchKey, searchSource);
    else sessionStorage.removeItem(searchKey);
  } catch {
    searchSource = tagged ? undefined : previous;
  }
  try {
    sessionStorage.setItem(attributionKey, JSON.stringify(visit));
  } catch {
    // Keep the valid marker in memory for the current page.
  }
}

function startMetrika() {
  if (!release.metrikaCounterId || metrikaActive) return;
  const clean = new URL(location.href);
  clean.search = new URLSearchParams(attribution(clean.search)).toString();
  const route = clean.pathname.replace(/\/+$/, "") || "/";
  const anchors = route === "/ded-moroz" ? ["#family"] :
    route === "/" ? ["#catalog", "#how"] : [];
  if (!anchors.includes(clean.hash)) clean.hash = "";
  // The tag can inspect the address bar. Keep only the public route and validated attribution.
  if (clean.href !== location.href) history.replaceState(history.state, "", clean.href);
  if (!window.ym) {
    const queue: Metrika = (...args) => { (queue.a ??= []).push(args); };
    queue.l = Date.now();
    window.ym = queue;
    const script = document.createElement("script");
    script.async = true;
    script.src = "https://mc.yandex.ru/metrika/tag.js";
    document.head.append(script);
  }
  metrikaActive = true;
  window.ym(Number(release.metrikaCounterId), "init", {
    clickmap: false,
    trackLinks: false,
    webvisor: false,
    ecommerce: false,
    disableYtm: true,
  });
}

export function savedAnalyticsChoice(): Consent | undefined {
  try {
    const stored = localStorage.getItem(consentKey);
    return stored === "allowed" || stored === "denied" ? stored : undefined;
  } catch {
    return undefined;
  }
}

export function applyAnalyticsChoice(choice: Consent) {
  if (!release.metrikaCounterId) return;
  consent = choice;
  try {
    localStorage.setItem(consentKey, choice);
  } catch {
    // Honor the choice for the current page.
  }
  if (choice === "allowed") {
    readVisit();
    startMetrika();
  } else {
    visit = {};
    searchSource = undefined;
    try {
      sessionStorage.removeItem(attributionKey);
      sessionStorage.removeItem(searchKey);
    } catch {
      // Ignore unavailable storage.
    }
    if (metrikaActive) {
      // Reload the clean page to unload the provider and discard pending hits.
      location.reload();
      return;
    }
  }
  refreshMaxLinks();
}

export function recordMaxClick(link: HTMLAnchorElement, product?: string) {
  link.href = botUrl(link.dataset.maxDestination || product, true);
  trackEvent("max_redirect", { product });
  if (consent === "allowed" && release.metrikaCounterId) {
    const counter = Number(release.metrikaCounterId);
    const goal = maxGoal(location.pathname, product);
    const params = searchSource ? [{ traffic_source: searchSource }] : [];
    window.ym?.(counter, "reachGoal", "max_click", ...params);
    if (goal !== "max_click") window.ym?.(counter, "reachGoal", goal, ...params);
  }
}
