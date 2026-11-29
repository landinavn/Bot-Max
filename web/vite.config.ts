import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

export default defineConfig(({ command, mode }) => {
  const fixtureProxy = { target: "http://127.0.0.1:4186", changeOrigin: false };
  const accountTest = command === "serve" && mode === "account-test";
  return {
    build: { manifest: false, target: "es2022" },
    define: { __ACCOUNT_PREVIEW__: JSON.stringify(accountTest) },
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
