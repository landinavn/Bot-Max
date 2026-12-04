import { resolve } from "node:path";
import { defineConfig } from "vite";

export default defineConfig({
  base: "/account/",
  publicDir: false,
  build: {
    outDir: "dist-account-closed",
    target: "es2022",
    rollupOptions: { input: resolve("closed-account/index.html") },
  },
});
