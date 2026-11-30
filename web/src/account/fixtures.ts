export const fixtureEmails = ["studio@example.test", "guest@example.test", "empty@example.test", "new@example.test"] as const;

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
