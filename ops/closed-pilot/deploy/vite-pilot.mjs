import site from "../../../web/vite.config.ts";

export default context => {
  const config = site(context);
  return {
    ...config,
    cacheDir: process.env.CACHE_DIRECTORY ?? "/var/cache/botmax-pilot-ui",
    server: { ...config.server, hmr: false, watch: null },
  };
};
