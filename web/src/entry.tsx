import { createRoot, hydrateRoot } from "react-dom/client";
import { initPublicStats } from "./public-stats.ts";
import { initTrafficSource } from "./traffic-source.ts";
import { App } from "./App.tsx";
import { routeFor } from "./site.ts";
import "./styles.css";
import "./storefront13.css";
import "./editorial.css";
const route = routeFor(location.pathname);
if (route.kind !== "private" && route.kind !== "notfound") initTrafficSource();
initPublicStats(route);
const root = document.getElementById("root")!;
if (import.meta.env.DEV) {
  document.title = route.title;
  if (!document.querySelector('meta[name="robots"]')) {
    const robots = document.createElement("meta");
    robots.name = "robots";
    robots.content = "noindex,nofollow";
    document.head.append(robots);
  }
  createRoot(root).render(<App route={route} />);
} else {
  hydrateRoot(root, <App route={route} />);
}
