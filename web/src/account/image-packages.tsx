type Offer = { code: string; credits: number; amount_kopecks: number };
const format = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB",
  maximumFractionDigits: 2, minimumFractionDigits: 0 });
const price = (kopecks: number) => format.format(kopecks / 100);
const count = new Intl.PluralRules("ru-RU");

export function ImagePackages({ offers, selected, disabled, select }: {
  offers: Offer[]; selected?: string; disabled: boolean; select: (code: string) => void;
}) {
  const single = offers.find(offer => offer.credits === 1)?.amount_kopecks ?? 0;
  return <div className="account-commerce-packages" role="group" aria-label="Пакеты генераций">
    {offers.map(offer => {
      const ending = count.select(offer.credits);
      const savings = offer.credits * single - offer.amount_kopecks;
      return <article key={offer.code} className="account-card account-stack image-package" data-selected={selected === offer.code}>
        <strong>{offer.credits} {ending === "one" ? "генерация" : ending === "few" ? "генерации" : "генераций"}</strong>
        <span>{price(offer.amount_kopecks)}</span>
        <small>{price(offer.amount_kopecks / offer.credits)} за генерацию</small>
        {savings > 0 && <small>Экономия {price(savings)}</small>}
        <button type="button" className={selected === offer.code ? "button" : "button secondary"}
          disabled={disabled} aria-pressed={selected === offer.code} onClick={() => select(offer.code)}>
          {selected === offer.code ? "Пакет выбран" : "Выбрать пакет"}
        </button>
      </article>;
    })}
  </div>;
}
