import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, errorMessage } from "./api.ts";
import type { AccountApi, Action, DocumentDetail, Permission } from "./api.ts";
import { Notice, ProdamusLink, Status, WorkList } from "./panels.tsx";
import type { PaymentLink } from "./panels.tsx";
import type { Navigate } from "./preview.tsx";
import { DataQuery } from "./query.tsx";
import "./commerce.css";
import { PostcardEditor } from "./postcard-editor.tsx";
import { ServiceStudio } from "./service-orders.tsx";
import type { ServiceOrder } from "./service-orders.tsx";
import { MediaServices } from "./fulfillment.tsx";
import type { FulfillmentOrder } from "./fulfillment.tsx";

type Offer = { code: string; credits: number; amount_kopecks: number; currency: "RUB"; version: string };
type Catalogue = { mode?: "TEST" | "working"; items: Offer[]; terms_accepted: boolean; sales_open: boolean; generation_enabled: boolean; editor_enabled: boolean; image_routes?: string[] | null; other_services?: boolean };
type Checkout = PaymentLink & { id: string; package: Offer; state: keyof typeof checkoutStates; simulator: string | null;
  draft_id: string | null; draft_product: "postcard" | "vision_board" | null };
type Draft = {
  id: string; theme: string; photo: string; wish: string; state: keyof typeof draftStates;
  requires_new_draft: boolean; work_id: string | null;
};
type Options = { themes: Record<string, string>; photos: Record<string, string>; wishes: Record<string, string>;
  available: number; latest: Draft | null };
type Confirmation = { permission: Permission; allowed: boolean; last_action: Action | null;
  document: DocumentDetail | null; withdrawal_document: DocumentDetail | null };
type Choice = { theme: string; photo: string; wish: string };

const checkoutStates = {
  pending: "Ожидает подтверждения", confirmed: "Оплата подтверждена, проверяем начисление",
  paid: "Тестовая оплата подтверждена", declined: "Симулятор отклонил оплату",
  cancelled: "Оплата отменена", expired: "Срок тестовой оплаты истёк",
  late_confirmed: "Позднее подтверждение получено. Права начислены",
  link_unknown: "Статус платёжной ссылки неизвестен",
  reconciliation_required: "Платёж требует сверки",
};
const draftStates = {
  draft: "Черновик", blocked: "Обработка остановлена", running: "Генерация выполняется",
  unknown: "Результат требует сверки", ready: "Открытка готова",
};
const confirmationLabels: Partial<Record<Permission, string>> = {
  personal_data_processing: "Обработка данных для черновика",
  photo_processing: "Обработка тестового фото",
  terms_acceptance: "Условия создания открытки",
};

function price(amount: number) {
  return new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB",
    maximumFractionDigits: 2, minimumFractionDigits: amount % 100 ? 2 : 0 }).format(amount / 100);
}

export function Commerce({ api, navigate }: { api: AccountApi; navigate: Navigate }) {
  const [catalogue, setCatalogue] = useState<Catalogue>();
  const [checkout, setCheckout] = useState<Checkout | null>(null);
  const [options, setOptions] = useState<Options>();
  const [draft, setDraft] = useState<Draft | null>(null);
  const [step, setStep] = useState<"shop" | "simulator" | "studio" | "services" | "fulfillment">("shop");
  const [returnedService, setReturnedService] = useState<ServiceOrder>();
  const [returnedFulfillment, setReturnedFulfillment] = useState<FulfillmentOrder>();
  const [packageCode, setPackageCode] = useState("one");
  const [terms, setTerms] = useState<DocumentDetail>();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [returned, setReturned] = useState(false);
  const [returnedImage, setReturnedImage] = useState<{ id: string; product: "postcard" | "vision_board" }>();
  const key = useRef(crypto.randomUUID());

  const load = useCallback(async () => {
    const [offers, latest] = await Promise.all([
      api.commerceGet<Catalogue>("/packages"), api.commerceGet<{ checkout: Checkout | null }>("/checkout"),
    ]);
    setCatalogue(offers);
    setCheckout(latest.checkout);
    const params = new URLSearchParams(location.search);
    if (params.get("create") === "postcard" && !params.has("image") && !params.has("checkout") &&
        offers.mode === "working" && offers.editor_enabled && offers.generation_enabled &&
        offers.image_routes?.some(route => route === "postcard" || route === "builder")) {
      setStep("studio");
      setLoaded(true);
      return;
    }
    if (offers.editor_enabled && params.has("image")) {
      const saved = params.get("image") ?? "";
      const product = params.get("product");
      if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(saved) ||
          (product !== "postcard" && product !== "vision_board")) throw new ApiError("not_found");
      setReturnedImage({ id: saved, product });
      setStep("studio");
      setLoaded(true);
      return;
    }
    if (offers.editor_enabled && offers.other_services !== false && params.has("fulfillment")) {
      const saved = params.get("fulfillment") ?? "";
      if (saved !== "new") {
        if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(saved)) throw new ApiError("not_found");
        setReturnedFulfillment(await api.commerceGet<FulfillmentOrder>("/fulfillment/" + saved));
      }
      setStep("fulfillment");
      setLoaded(true);
      return;
    }
    if (offers.editor_enabled && offers.other_services !== false && params.has("service")) {
      if (params.get("service") === "order") {
        const saved = params.get("draft") ?? "";
        if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(saved)) throw new ApiError("not_found");
        setReturnedService(await api.commerceGet<ServiceOrder>("/services/" + saved));
        setStep("services");
        setLoaded(true);
        return;
      }
      setStep("services");
    }
    const id = params.get("checkout");
    if (id && /^(?:web-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id) &&
        (params.get("return") === "success" || params.get("return") === "cancel" || id.startsWith("web-"))) {
      // Returning from a provider page requests a read-only status.
      setCheckout(null);
      setStep("simulator");
      try {
        if (offers.editor_enabled && offers.other_services !== false) {
          try {
            setReturnedFulfillment(await api.commerceGet<FulfillmentOrder>("/fulfillment/checkout/" + id.replace(/^web-/, "")));
            setStep("fulfillment");
            setLoaded(true);
            return;
          } catch (failure) {
            if (!(failure instanceof ApiError) || failure.code !== "not_found") throw failure;
          }
          try {
            const service = await api.commerceGet<ServiceOrder>("/services/checkout/" + id.replace(/^web-/, ""));
            setReturnedService(service);
            setStep("services");
            setLoaded(true);
            return;
          } catch (failure) {
            if (!(failure instanceof ApiError) || failure.code !== "not_found") throw failure;
          }
        }
        const current = await api.commerceGet<Checkout>("/checkout/" + encodeURIComponent(id.replace(/^web-/, "")));
        setCheckout(current);
        if (offers.editor_enabled && current.draft_id) setStep("studio");
        setReturned(true);
      } catch (failure) {
        setError(errorMessage(failure));
      }
    }
    if (offers.generation_enabled && !offers.editor_enabled) {
      const data = await api.commerceGet<Options>("/postcards");
      setOptions(data);
      setDraft(data.latest);
    }
    setLoaded(true);
  }, [api]);

  useEffect(() => { void load().catch(failure => setError(errorMessage(failure))); }, [load]);

  async function run(label: string, action: () => Promise<void>) {
    setError("");
    setBusy(label);
    try {
      await action();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy("");
    }
  }

  async function refreshOptions() {
    if (catalogue?.editor_enabled) return;
    const data = await api.commerceGet<Options>("/postcards");
    setOptions(data);
  }

  const working = catalogue?.mode === "working";
  if (!loaded) return error
    ? <div className="account-stack"><p role="alert" className="account-error">{error}</p>
        <button className="button secondary" onClick={() => run("Загружаем…", load)}>Повторить загрузку</button></div>
    : <p role="status">Загружаем услуги…</p>;

  return <div className="account-stack">
    {!working && <Notice><strong>TEST</strong> · Оплата, фото и генерация моделируются локально.</Notice>}
    <div className="account-actions">
      <button className={step === "shop" ? "button" : "button secondary"}
        disabled={!!busy} onClick={() => setStep("shop")}>Пакеты</button>
      {catalogue?.generation_enabled && <button className={step === "studio" ? "button" : "button secondary"}
        disabled={!!busy} onClick={() => run("Обновляем права…", async () => {
          await refreshOptions(); setStep("studio");
        })}>Создать изображение</button>}
      {catalogue?.editor_enabled && catalogue.other_services !== false && <button className={step === "services" ? "button" : "button secondary"}
        disabled={!!busy} onClick={() => setStep("services")}>Песни и музыка</button>}
      {catalogue?.editor_enabled && catalogue.other_services !== false && <button className={step === "fulfillment" ? "button" : "button secondary"}
        disabled={!!busy} onClick={() => setStep("fulfillment")}>Фотосессии и видео</button>}
      <a className="text-link" href="/account/balance" onClick={navigate("/account/balance")}>Баланс и права</a>
    </div>
    {busy && <p role="status" aria-live="polite">{busy}</p>}
    {error && <p role="alert" className="account-error">{error}</p>}
    {step === "shop" && catalogue && <section className="account-card account-stack">
      <h2>Выберите пакет открыток</h2>
      <div className="account-commerce-packages" role="group" aria-label="Пакеты генераций">
        {catalogue.items.map(offer => <label key={offer.code} className="account-card account-stack">
          <span><input type="radio" name="package" checked={offer.code === packageCode} disabled={!!busy}
            onChange={() => { setPackageCode(offer.code); key.current = crypto.randomUUID(); }} />
            {" "}{offer.credits} {offer.credits === 1 ? "генерация" : offer.credits === 3 ? "генерации" : "генераций"}</span>
          <strong>{price(offer.amount_kopecks)}</strong>
        </label>)}
      </div>
      <p>Пакет содержит генерации для открыток и карт желаний.</p>
      {!catalogue.terms_accepted && <>
        {!terms ? <button className="button secondary" disabled={!!busy} onClick={() => run("Загружаем условия…", async () => {
          const doc = (await api.documents()).documents.find(item => item.permission === "terms_acceptance");
          if (!doc) throw new ApiError("document_changed");
          setTerms(await api.document(doc.id));
        })}>{working ? "Открыть условия" : "Открыть условия TEST"}</button> : <div className="account-confirm account-stack">
          <strong>{working ? "Условия покупки" : "Условия TEST"} · {terms.version}</strong>
          <p>{terms.text}</p>
          <button className="button secondary" disabled={!!busy} onClick={() => run("Сохраняем решение…", async () => {
            const challenge = await api.challenge("terms_acceptance", "accept", terms);
            await api.decision(challenge.challenge, "accept");
            setCatalogue(await api.commerceGet<Catalogue>("/packages"));
          })}>{working ? "Принять условия покупки" : "Принять условия тестовой покупки"}</button>
        </div>}
      </>}
      {!catalogue.sales_open && <p>Оформление новых заказов приостановлено. Статус ранее созданных заказов доступен.</p>}
      <button className="button" disabled={!!busy || !catalogue.terms_accepted || !catalogue.sales_open} onClick={() => run(working ? "Создаём заказ…" : "Создаём тестовый заказ…", async () => {
        setCheckout(await api.commercePost<Checkout>("/checkout", { package: packageCode, idempotency_key: key.current }));
        setReturned(false);
        key.current = crypto.randomUUID();
        setStep("simulator");
      })}>{working ? "К оплате" : "Оформить TEST"}</button>
      {checkout && <button className="text-link" disabled={!!busy} onClick={() => setStep("simulator")}>
        {working ? "Открыть последний заказ" : "Открыть последний тестовый заказ"}
      </button>}
    </section>}
    {step === "simulator" && checkout && <section className="account-card account-stack">
      <h2>{checkout.payment_flow === "prodamus" ? "Оплата пакета" : "Тестовая оплата"}</h2>
      <p>{checkout.package.credits} ген. · <strong>{price(checkout.package.amount_kopecks)}</strong></p>
      <div><Status>{checkout.payment_flow === "prodamus" && checkout.state === "paid"
        ? "Оплата подтверждена" : checkout.payment_flow === "prodamus" && checkout.state === "expired"
          ? "Срок оплаты истёк" : checkoutStates[checkout.state]}</Status></div>
      {returned && <p>Статус проверяется по уведомлению об оплате. Возврат с формы сам по себе права не начисляет.</p>}
      {checkout.state === "link_unknown" && <p>Ссылка требует сверки. Проверьте статус позже.</p>}
      <ProdamusLink checkout={checkout} />
      {checkout.state === "pending" && checkout.payment_url && checkout.simulator && <div className="account-actions">
        {([["approve", "Подтвердить TEST-оплату"], ["cancel", "Отменить"], ["decline", "Смоделировать отказ"],
          ["lost_response", "Смоделировать потерю ответа"]] as const).map(([scenario, label]) =>
          <button key={scenario} className={scenario === "approve" ? "button" : "button secondary"} disabled={!!busy}
            onClick={() => run("Ждём подтверждение симулятора…", async () => {
              setCheckout(await api.fixturePayment<Checkout>(checkout.id, checkout.simulator!, scenario));
            })}>{label}</button>)}
      </div>}
      <button className="text-link" disabled={!!busy} onClick={() => run("Проверяем оплату…", async () => {
        setCheckout(await api.commercePost<Checkout>("/checkout/" + checkout.id + "/reconcile", {}));
      })}>Проверить статус оплаты</button>
      {(checkout.state === "paid" || checkout.state === "late_confirmed") && catalogue?.generation_enabled &&
        <button className="button" disabled={!!busy} onClick={() => run("Обновляем права…", async () => {
          await refreshOptions(); setStep("studio");
        })}>Перейти к созданию</button>}
    </section>}
    {step === "studio" && catalogue?.editor_enabled && <PostcardEditor api={api} navigate={navigate} working={working} imageRoutes={catalogue.image_routes ?? undefined}
      initialDraft={returnedImage?.id ?? (returned ? checkout?.draft_id ?? undefined : undefined)}
      initialProduct={returnedImage?.product ?? (returned ? checkout?.draft_product ?? undefined : undefined)} />}
    {step === "studio" && !catalogue?.editor_enabled && options && <Studio api={api} options={options} draft={draft} setDraft={setDraft}
      refreshOptions={refreshOptions} navigate={navigate} />}
    {step === "services" && catalogue?.editor_enabled && <ServiceStudio api={api} initial={returnedService} working={working} />}
    {step === "fulfillment" && catalogue?.editor_enabled && <MediaServices api={api} initial={returnedFulfillment} working={working} />}
  </div>;
}

function Studio({ api, options, draft, setDraft, refreshOptions, navigate }: {
  api: AccountApi; options: Options; draft: Draft | null; setDraft: (draft: Draft | null) => void;
  refreshOptions: () => Promise<void>; navigate: Navigate;
}) {
  const [choice, setChoice] = useState<Choice>({ theme: "winter", photo: "snow", wish: "warm" });
  const [permissions, setPermissions] = useState<Confirmation[]>();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const command = useRef(crypto.randomUUID());
  const path = draft ? "/postcards/" + draft.id : "";
  const loadWork = useCallback(() => api.work(draft!.work_id!), [api, draft?.work_id]);

  useEffect(() => {
    let live = true;
    setPermissions(undefined);
    if (path) api.commerceGet<{ items: Confirmation[] }>(path + "/permissions")
      .then(data => { if (live) setPermissions(data.items); }, failure => { if (live) setError(errorMessage(failure)); });
    return () => { live = false; };
  }, [api, path]);

  async function run(label: string, action: () => Promise<void>) {
    setBusy(label);
    setError("");
    try { await action(); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(""); }
  }

  function start(mode: "start" | "reconcile") {
    return run(mode === "start" ? "Создаём открытку и сохраняем результат…" : "Проверяем сохранённый результат…", async () => {
      setDraft(await api.commercePost<Draft>(path + "/" + mode, {}));
      await refreshOptions();
    });
  }

  function decision(item: Confirmation, action: Action) {
    return run("Сохраняем подтверждение…", async () => {
      const document = action === "revoke" ? item.withdrawal_document : item.document;
      if (!document) throw new ApiError("document_changed");
      const { id, version, sha256 } = document;
      const challenge = await api.commercePost<{ challenge: string }>(path + "/permissions/challenge", {
        permission: item.permission, action, document: { id, version, sha256 },
      });
      const response = await api.commercePost<{ items: Confirmation[] }>(
        path + "/permissions/" + (action === "revoke" ? "withdraw" : "decision"), { challenge: challenge.challenge },
      );
      setPermissions(response.items);
    });
  }

  return <section className="account-card account-stack">
    <h2>Новогодняя открытка</h2>
    <p>Доступные генерации: <strong>{options.available}</strong></p>
    <div className="account-actions">
      <button className="button secondary" disabled={!!busy} onClick={() => run("Проверяем пробное право…", async () => {
        await api.commercePost("/postcards/trial", {}); await refreshOptions();
      })}>Запросить пробную TEST-генерацию</button>
      {draft && <button className="text-link" disabled={!!busy} onClick={() => {
        setDraft(null); setError(""); command.current = crypto.randomUUID();
      }}>Новая открытка</button>}
    </div>
    {error && <p role="alert" className="account-error">{error}</p>}
    {busy && <p role="status">{busy}</p>}
    {!draft ? <form className="account-form" onSubmit={event => {
      event.preventDefault();
      if (!busy) void run("Сохраняем черновик…", async () => {
        setDraft(await api.commercePost<Draft>("/postcards", { ...choice, idempotency_key: command.current }));
      });
    }}>
      {([["theme", "Оформление", options.themes], ["photo", "Синтетическое фото", options.photos],
        ["wish", "Тестовое пожелание", options.wishes]] as const).map(([field, label, values]) =>
        <label key={field} className="account-field">{label}
          <select value={choice[field]} disabled={!!busy} onChange={event => {
            command.current = crypto.randomUUID();
            setChoice(current => ({ ...current, [field]: event.target.value }));
          }}>{Object.entries(values).map(([key, value]) => <option key={key} value={key}>{value}</option>)}</select>
        </label>)}
      <button className="button" disabled={!!busy}>Сохранить черновик</button>
    </form> : <>
      <div><Status>{draftStates[draft.state]}</Status></div>
      <p>{options.themes[draft.theme]} · {options.photos[draft.photo]}<br />{options.wishes[draft.wish]}</p>
      {draft.state === "ready" && draft.work_id ? <>
        <DataQuery load={loadWork}>{work => <WorkList api={api} works={[work]} />}</DataQuery>
        <a className="text-link" href="/account/works" onClick={navigate("/account/works")}>Открыть «Мои работы»</a>
      </> : <>
        {permissions?.map(item => <details key={item.permission} className="account-confirm">
          <summary>{confirmationLabels[item.permission]} · {item.allowed ? "подтверждено" :
            item.last_action === "decline" ? "отклонено" : item.last_action === "revoke" ? "отозвано" : "нужно решение"}</summary>
          {item.document && <div className="account-stack">
            <p>{item.document.version} · {item.document.text}</p>
            <div className="account-actions">
              {!item.allowed && <button className="button secondary" disabled={!!busy}
                onClick={() => decision(item, item.permission === "terms_acceptance" ? "accept" : "grant")}>Подтвердить</button>}
              {!item.allowed && <button className="text-link" disabled={!!busy} onClick={() => decision(item, "decline")}>Отклонить</button>}

            </div>
          </div>}
          {item.withdrawal_document && <div className="account-actions">
            {item.withdrawal_document.id !== item.document?.id && <p>Версия для отзыва · {item.withdrawal_document.version}</p>}
            <button className="text-link" disabled={!!busy} onClick={() => decision(item, "revoke")}>Отозвать</button>
          </div>}
        </details>)}
        {draft.requires_new_draft && <p>Резерв освобождён. Для повторной попытки создайте новую открытку.</p>}
        {(draft.state === "running" || draft.state === "unknown") && <button className="button secondary" disabled={!!busy}
          onClick={() => start("reconcile")}>Проверить результат</button>}
        {draft.state !== "unknown" && !draft.requires_new_draft &&
          <button className="button" disabled={!!busy || (!options.available && draft.state !== "running") || !permissions?.every(item => item.allowed)}
            onClick={() => start("start")}>Начать генерацию TEST</button>}
      </>}
    </>}
  </section>;
}
