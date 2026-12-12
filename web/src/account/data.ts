export const workTypes = {
  postcards: "Открытки", "vision-board": "Карты желаний", photosessions: "Нейрофотосессии",
  songs: "Песни", "musical-postcards": "Музыкальные открытки", animation: "Анимации",
  cartoons: "Мультфильмы", "ded-moroz": "Поздравления Деда Мороза", custom: "Ручная работа",
  multstudio: "Мультстудия", "custom-order": "Индивидуальные заказы",
} as const;

export const workStates = {
  processing: "В обработке", ready: "Готово", error: "Ошибка",
  recovery: "Требуется восстановление", unavailable: "Материал недоступен",
} as const;

export const orderStates = {
  awaiting_payment: "Ожидает оплаты", paid: "Оплачен", queued: "Ожидает генерации",
  running: "Выполняется", ready: "Готов", delivered: "Доставлен",
  failed: "Ошибка", needs_review: "Требует сверки", cancelled: "Отменён",
} as const;

export type Product = keyof typeof workTypes;
export interface Order {
  id: string;
  product: Product;
  title: string;
  state: keyof typeof orderStates;
  created_at: string | null;
  resume_service?: boolean;
  resume_fulfillment?: boolean;
  resume_image?: boolean;
}
export interface Work {
  id: string;
  order_id: string;
  type: Product;
  title: string;
  state: keyof typeof workStates;
  kind: "image" | "audio" | "video";
  created_at: string | null;
  content_available: boolean;
  available_until?: number | null;
}
export const unitLabels = {
  image_credit: "Общие генерации изображений", photo_frame: "Кадры нейрофотосессии",
  animation: "Слоты оживления", audio_order: "Песня", musical_order: "Музыкальная открытка",
  cartoon_order: "Мультфильм", ded_moroz_order: "Поздравление Деда Мороза", assisted_order: "Индивидуальное исполнение",
} as const;
export const rightSources = {
  paid: "Купленные", trial: "Бесплатные", promo: "Промоправа", bonus: "Подарочные",
  compensation: "Компенсация", mixed: "Происхождение остатка неизвестно",
} as const;
export interface Right {
  unit: keyof typeof unitLabels;
  source: keyof typeof rightSources;
  products: Product[];
  available: number | null;
  reserved: number | null;
  state: "available" | "held" | "expired" | "exhausted" | "needs_review" | "reference_only";
}
export interface Entitlements {
  shared_images?: number | null;
  rights: Right[];
  max_reference: { rights: Right[]; trial_granted: boolean } | null;
}
export interface Page<T> { items: T[]; next_cursor: string | null }
export interface Overview {
  orders: Order[];
  works: Work[];
  entitlements: Entitlements;
  history: "verified_only";
}
export function workContent(id: string) {
  return "/api/v1/account/works/" + encodeURIComponent(id) + "/content";
}
