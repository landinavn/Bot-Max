import { defineConfig } from "vite";
import { readReleaseConfig } from "./scripts/release-config.mjs";
const release = readReleaseConfig(process.env.WISH_RELEASE_CONFIG, process.env.WEB_BUILD_MODE ?? "preview");
export default defineConfig({
  define: { __WISH_RELEASE__: JSON.stringify(release) },
  build: { manifest: false, target: "es2022" },
  server: { host: "127.0.0.1", port: 4173 },
});
