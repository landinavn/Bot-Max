export type DocumentContent = { url: string } | { text: string };

export interface ReleaseSettings {
  operator?: string;
  contactEmail?: string;
  contactUrl?: string;
  offer?: DocumentContent;
  privacy?: DocumentContent;
  consent?: DocumentContent;
  cookies?: DocumentContent;
  photoRules?: DocumentContent;
  metrikaCounterId?: string;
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
