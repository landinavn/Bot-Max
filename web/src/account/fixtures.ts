export type FixtureProfile = "studio" | "empty";
export const fixtureEmails = ["studio@example.test", "empty@example.test"] as const;

export const workTypes = {
  postcards: "Открытки", "vision-board": "Карты желаний", photosessions: "Нейрофотосессии",
  songs: "Песни", "musical-postcards": "Музыкальные открытки", animation: "Анимации",
  cartoons: "Мультфильмы", "ded-moroz": "Поздравления Деда Мороза",
} as const;

export const workStates = {
  processing: "В обработке", ready: "Готово", error: "Ошибка",
  recovery: "Требуется восстановление", unavailable: "Материал недоступен",
} as const;

type WorkType = keyof typeof workTypes;
export interface Work {
  id: string;
  title: string;
  type: WorkType;
  state: keyof typeof workStates;
  kind: "image" | "audio" | "video";
  cover?: string;
  source?: string;
}
const media = "/fixtures/media/";
const studioWorks: Work[] = [
  { id: "work-1", title: "Тёплые слова", type: "postcards", state: "ready", kind: "image", cover: media + "card.webp" },
  { id: "work-2", title: "Светлая мечта", type: "vision-board", state: "ready", kind: "image", cover: media + "dream.webp" },
  { id: "work-3", title: "Мелодия для близких", type: "songs", state: "ready", kind: "audio", cover: media + "song.webp", source: media + "test-tone.mp3" },
  { id: "work-4", title: "Зимние огни", type: "musical-postcards", state: "ready", kind: "video", cover: media + "winter.webp", source: media + "test-motion.mp4" },
  { id: "work-5", title: "Мягкий свет", type: "photosessions", state: "processing", kind: "image" },
  { id: "work-6", title: "Первый снег", type: "animation", state: "error", kind: "video" },
  { id: "work-7", title: "Бумажная история", type: "cartoons", state: "recovery", kind: "video" },
  { id: "work-8", title: "Зимнее поздравление", type: "ded-moroz", state: "unavailable", kind: "video" },
];

export const orderStates = {
  awaiting_payment: "Ожидает оплаты", paid: "Оплачен", queued: "Ожидает генерации",
  running: "Выполняется", ready: "Готов", delivered: "Доставлен",
  needs_review: "Требует сверки", cancelled: "Отменён",
} as const;
type OrderState = keyof typeof orderStates;
export interface Order {
  id: string; product: WorkType; title: string; state: OrderState; date: string; detail: string;
}
const studioOrders: Order[] = [
  { id: "TEST-108", product: "postcards", title: "Тёплые слова", state: "delivered", date: "28 ноября", detail: "В тестовой истории доставка подтверждена." },
  { id: "TEST-107", product: "musical-postcards", title: "Зимние огни", state: "ready", date: "27 ноября", detail: "Готовый тестовый результат в галерее." },
  { id: "TEST-106", product: "photosessions", title: "Мягкий свет", state: "running", date: "26 ноября", detail: "В фикстуре обработка уже началась." },
  { id: "TEST-105", product: "cartoons", title: "Бумажная история", state: "needs_review", date: "25 ноября", detail: "Статус операции требует ручной сверки. Повторный запуск недоступен." },
  { id: "TEST-104", product: "songs", title: "Тихий вечер", state: "queued", date: "24 ноября", detail: "Обработка ещё не началась." },
  { id: "TEST-103", product: "vision-board", title: "Мечта о море", state: "paid", date: "23 ноября", detail: "Отображается состояние тестовой оплаты." },
  { id: "TEST-102", product: "ded-moroz", title: "Праздничный привет", state: "awaiting_payment", date: "22 ноября", detail: "Оплата в прототипе недоступна." },
  { id: "TEST-101", product: "animation", title: "Бумажный самолёт", state: "cancelled", date: "21 ноября", detail: "Заказ отменён в тестовой истории." },
];

export const grants = [
  { kind: "paid", label: "Купленные", unit: "Кадры нейрофотосессии", quantity: 4, note: "Право ограничено тестовым заказом." },
  { kind: "trial", label: "Бесплатные", unit: "Открытка или карта желаний", quantity: 1, note: "Одна общая генерация на оба продукта." },
  { kind: "promo", label: "Промоправа", unit: "Оживление фотографии", quantity: 2, note: "Отдельный тестовый пакет." },
] as const;

export interface RequestFixture {
  id: string; kind: "information" | "source_photos" | "work" | "account"; workId?: string;
  state: "received" | "reviewing" | "retained_exception" | "external_pending";
}
export const requestLabels = {
  information: "Получить сведения о моих данных",
  source_photos: "Запросить удаление исходных фотографий",
  work: "Запросить удаление конкретной работы",
  account: "Запросить удаление аккаунта",
} as const;

export function fixtureData(profile: FixtureProfile) {
  if (profile === "empty") return { works: [], orders: [], grants: null, requests: [] } as const;
  return {
    works: studioWorks,
    orders: studioOrders,
    grants,
    requests: [
      { id: "TEST-DATA-01", kind: "source_photos", state: "reviewing" },
      { id: "TEST-DATA-02", kind: "account", state: "retained_exception" },
    ] satisfies RequestFixture[],
  };
}
export type FixtureData = ReturnType<typeof fixtureData>;
