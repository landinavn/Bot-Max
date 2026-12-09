import dimensions from "../content/public-stats.json" with { type: "json" };
import { marker, pageSource } from "./traffic-source.ts";
import type { Source } from "./traffic-source.ts";
import { release } from "./release.ts";
import type { Route } from "./site.ts";

const pages: Readonly<Record<string, string>> = dimensions.pages;
const campaigns: Readonly<Record<string, string>> = dimensions.campaigns;
const bots = /bot\b|crawler|spider|slurp|headless|lighthouse|preview|facebookexternalhit/i;
let page: string | undefined;
let source: Source;
let campaign: string;
let opened = false;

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
  source = pageSource();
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
