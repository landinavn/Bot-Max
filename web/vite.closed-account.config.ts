import { themeFor } from "./scripts/seasonal-theme.mjs";
import { resolve } from "node:path";
import { defineConfig } from "vite";

export default defineConfig({
  define: { __WISH_SEASON_THEME__: JSON.stringify(themeFor(process.env.WISH_SEASON_THEME)) },
  base: "/account/",
  publicDir: false,
  build: {
    outDir: "dist-account-closed",
    target: "es2022",
    rollupOptions: { input: resolve("closed-account/index.html") },
  },
});
