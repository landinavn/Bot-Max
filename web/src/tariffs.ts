/** Standard MAX tariffs checked against the branch, in RUB. Personalized discounts stay in MAX. */
export const tariffs: Record<string, readonly { name: string; rubles: number; until?: string }[]> = {
  image: [
    { name: "1 генерация", rubles: 99 }, { name: "3 генерации", rubles: 199 },
    { name: "5 генераций", rubles: 299 }, { name: "15 генераций", rubles: 799 },
  ],
  photos: [{ name: "3 кадра", rubles: 490 }, { name: "5 кадров", rubles: 690 }],
  music: [{ name: "Музыкальная открытка", rubles: 299 }, { name: "Добавить песню к готовой открытке", rubles: 149 }],
  songs: [{ name: "Короткая песня", rubles: 159 }, { name: "Песня в подарок", rubles: 290 }],
  animation: [{ name: "1 фотография", rubles: 249 }, { name: "3 фотографии", rubles: 599 }, { name: "5 фотографий", rubles: 899 }],
  cartoons: [{ name: "Мульт-открытка", rubles: 390 }, { name: "Мульт-открытка для мамы", rubles: 590 }, { name: "Мульт-поздравление", rubles: 1290 }],
};

export const santaPrices = [
  { dates: "2–10 декабря 2026 года", rubles: 790 },
  { dates: "11–30 декабря 2026 года", rubles: 990 },
];
