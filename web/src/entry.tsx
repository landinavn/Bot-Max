import { createRoot, hydrateRoot } from "react-dom/client";
import { App } from "./App.tsx";
import { routeFor } from "./site.ts";
import { captureAttribution } from "./analytics.ts";
import "./styles.css";
import "./storefront13.css";
const route = routeFor(location.pathname);
if (route.kind !== "private" && route.kind !== "legal") captureAttribution();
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
