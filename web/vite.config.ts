import { themeFor } from "./scripts/seasonal-theme.mjs";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import { buildRoutes } from "./src/site.ts";
import seeds from "./content/articles.json";
import { readPublishedArticles } from "./scripts/article-content.mjs";
import { readReleaseConfig } from "./scripts/release-config.mjs";

export default defineConfig(({ command, mode, isPreview }) => {
  const port = Number(process.env.BOTMAX_TEST_API_PORT ?? 4186);
  if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("Invalid loopback TEST API port");
  const fixtureProxy = { target: "http://127.0.0.1:" + port, changeOrigin: false };
  const accountTest = command === "serve" && !isPreview && mode === "account-test";
  const articles = readPublishedArticles();
  const prerendered = new Set(buildRoutes([...seeds, ...articles]).map(route => route.path));
  return {
    appType: isPreview ? "custom" : "spa",
    plugins: [{
      name: "serve-prerendered-route",
      configurePreviewServer(server) {
        // Vite's fallback serves index.html for extensionless paths. Match the
        // static server's directory-index behaviour for the known prerenders.
        server.middlewares.use((request, _response, next) => {
          const [pathname, query] = (request.url ?? "").split(/\?(.*)/s);
          const route = pathname.endsWith("/") ? pathname.slice(0, -1) || "/" : pathname;
          if ((request.method === "GET" || request.method === "HEAD") && prerendered.has(route)) {
            request.url = (route === "/" ? "" : route) + "/index.html" + (query === undefined ? "" : "?" + query);
          }
          next();
        });
        const missing = readFileSync(resolve(server.config.root, server.config.build.outDir, "404.html"));
        return () => server.middlewares.use((request, response, next) => {
          if (request.method !== "GET" && request.method !== "HEAD") { next(); return; }
          response.statusCode = 404;
          response.setHeader("Content-Type", "text/html; charset=utf-8");
          response.setHeader("Content-Length", missing.length);
          response.end(request.method === "HEAD" ? undefined : missing);
        });
      },
    }],
    build: { manifest: false, target: "es2022" },
    define: {
      __WISH_SEASON_THEME__: JSON.stringify(themeFor(process.env.WISH_SEASON_THEME)),
      __WISH_ARTICLES__: JSON.stringify(articles),
      __ACCOUNT_PREVIEW__: JSON.stringify(accountTest),
      __WISH_RELEASE__: JSON.stringify(readReleaseConfig(
        process.env.WISH_RELEASE_CONFIG, command === "build" ? process.env.WEB_BUILD_MODE ?? "preview" : "preview", !accountTest && process.env.WISH_ENABLE_ANALYTICS === "true",
      )),
    },
    server: {
      host: "127.0.0.1",
      port: 4173,
      ...(accountTest && {
        strictPort: true,
        fs: {
          allow: [fileURLToPath(new URL(".", import.meta.url))],
          deny: [".env", ".env.*", "*.{crt,pem}", "**/.git/**", "**/fixtures/**"],
        },
        proxy: {
          "/api/v1": fixtureProxy,
          "/__account-test": fixtureProxy,
        },
      }),
    },
  };
});
