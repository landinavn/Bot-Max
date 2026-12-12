export type DocumentContent = { url: string } | { text: string };

export interface ReleaseSettings {
  indexPublicSite?: boolean;
  googleVerification?: string;
  yandexVerification?: string;
  videoPublicationDates?: Record<string, string>;
  operator?: string;
  contactEmail?: string;
  contactUrl?: string;
  offer?: DocumentContent;
  privacy?: DocumentContent;
  consent?: DocumentContent;
  cookies?: DocumentContent;
  photoRules?: DocumentContent;
  metrikaCounterId?: string;
  publicStats?: boolean;
  postcardWebOrders?: boolean;
  mediaRetentionVerified?: boolean;
}

declare const __WISH_RELEASE__: ReleaseSettings;
export const release: ReleaseSettings =
  typeof __WISH_RELEASE__ === "undefined" ? {} : __WISH_RELEASE__;

export const legalPages = {
  "/legal/offer": "Публичная оферта",
  "/legal/privacy": "Политика конфиденциальности",
  "/legal/cookies": "Cookies и настройки аналитики",
  "/legal/consent": "Согласие на обработку данных",
  "/legal/photo-rules": "Правила работы с фотографиями",
  "/contacts": "Контакты",
} as const;

/** Match the configured production directory URLs while preserving fragments. */
export function publicHref(path: string) {
  if (!release.indexPublicSite || !path.startsWith("/") || path.startsWith("//")) return path;
  const [base, fragment] = path.split("#");
  if (base === "/" || base.endsWith("/")) return path;
  return base + "/" + (fragment ? "#" + fragment : "");
}
