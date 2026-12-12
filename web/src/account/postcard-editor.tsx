import { ImagePackages } from "./image-packages.tsx";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, errorMessage } from "./api.ts";
import type { AccountApi, Action, DocumentDetail, Permission } from "./api.ts";
import { Notice, ProdamusLink, Status, WorkList } from "./panels.tsx";
import type { PaymentLink } from "./panels.tsx";
import type { Navigate } from "./preview.tsx";
import { workContent } from "./data.ts";
import { DataQuery } from "./query.tsx";
import "./postcard-wizard.css";

const path = "/editor";
const states = {
  draft: "Черновик", queued: "Открытка в очереди", running: "Создаём открытку",
  blocked: "Обработка остановлена", unknown: "Результат требует сверки",
  cancelled: "Черновик отменён", expired: "Срок черновика истёк", ready: "Открытка готова",
};

const labels: Partial<Record<Permission, string>> = {
  personal_data_processing: "Обработка данных для черновика",
  photo_processing: "Обработка фотографии",
  terms_acceptance: "Условия создания открытки",
  third_party_photo_authorization: "Разрешение на фото других людей",
  child_data_representative_confirmation: "Подтверждение законного представителя ребёнка",
};

const photoErrors: Record<string, string> = {
  dispatch_not_started: "Запрос не был отправлен. Создайте новую открытку, чтобы продолжить.",
  unsupported_image: "Выберите JPEG, PNG или WebP.",
  invalid_image: "Файл повреждён или загружен не полностью.",
  image_type_mismatch: "Содержимое файла не соответствует выбранному формату.",
  animated_image: "Загрузите одно неподвижное изображение.",
  upload_too_large: "Файл больше 8 МиБ.",
  image_dimensions: "Изображение превышает 16 мегапикселей или допустимый размер стороны.",
  normalized_image_too_large: "Сжатое изображение слишком большое. Выберите фото меньшего размера.",
  upload_quota: "В тестовом хранилище закончилось место.",
  upload_busy: "Сейчас загружается другое фото. Попробуйте чуть позже.",
  upload_interrupted: "Загрузка прервана.",
  upload_timed_out: "Загрузка заняла слишком много времени.",
  photo_permission_required: "Проверьте разрешения для этого фото.",
  photo_slot_used: "У этого черновика уже есть фотография. Выберите замену.",
  photo_slot_changed: "Фотография изменилась. Откройте актуальный черновик.",
  draft_incomplete: "Загрузите фото и сохраните пожелание.",
  draft_locked: "Черновик уже передан на обработку.",
  draft_unavailable: "Черновик отменён или просрочен.",
  draft_changed: "Черновик изменился. Проверьте его перед запуском.",
  reconciliation_required: "Обработка остановлена. Можно проверить сохранённый результат.",
  provider_blocked: "Доступ к обработке изменился. Результат требует сверки.",
  provider_rejected: "Сервис отклонил запрос.",
  provider_moderation: "Сервис отклонил содержание запроса.",
  provider_configuration: "Сервис генерации временно недоступен.",
  provider_rate_limit: "Не удалось создать открытку. Попробуйте позже.",
  provider_billing: "Не удалось создать открытку. Попробуйте позже.",
  provider_quota: "Не удалось создать открытку. Попробуйте позже.",
  provider_timeout: "Сервис не вернул ответ вовремя.",
  provider_unknown: "Не удалось подтвердить результат запроса.",
  provider_invalid_response: "Сервис вернул неполный или повреждённый результат.",
  invalid_wish: "Проверьте длину пожелания и уберите управляющие символы.",
  invalid_card_design: "Проверьте выбранные параметры оформления.",
  design_consent_required: "Прежде чем отправить описание, подтвердите обработку данных.",
  insufficient_image_credits: "Доступных генераций нет. Проверьте пробное право или выберите пакет.",
  trial_unavailable: "Бесплатная генерация для этого аккаунта недоступна.",
  draft_capacity: "Слишком много незавершённых открыток. Завершите одну из работ в кабинете.",
  terms_required: "Прочитайте и подтвердите условия создания открытки.",
};

type Product = "postcard" | "vision_board";
type DraftPhoto = { id: string; subject: string; ready: boolean };
type Draft = { id: string; product: Product; theme: string; state: keyof typeof states; slot: string | null; expires_at: number;
  photos: DraftPhoto[]; photo_ready: boolean; wish_ready: boolean; blank_caption: boolean; locked: boolean;
  work_id: string | null; error: string | null; title: string };
type Builder = { events: Record<string, string>; styles: Record<string, string>; subjects: Record<string, string>;
  templates: Record<string, [string, string][]>; max_people: number; max_photos: number };
type Options = { unlimited?: boolean; themes: Record<string, string>; latest: Draft | null; available: number; wish_limit: number; builder: Builder | null };
type Offer = { code: string; credits: number; amount_kopecks: number };
type Checkout = PaymentLink & { id: string; package: Offer; simulator: string | null };
type Review = { unlimited?: boolean; draft: Draft; available: number; after_generation: number | null; trial_available: boolean;
  sales_open: boolean; terms_accepted: boolean; offers: Offer[]; checkout: Checkout | null };
const rubles = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB", maximumFractionDigits: 2 });
const photoKinds: Record<string, string> = {
  own_adult: "Моё фото, мне есть 18 лет", third_party: "Другой взрослый", child: "Ребёнок",
  group_adults: "Несколько взрослых", group_children: "Несколько участников, среди них есть дети",
};

type Confirmation = { permission: Permission; allowed: boolean; last_action: Action | null;
  document: DocumentDetail | null; withdrawal_document: DocumentDetail | null };

function message(error: unknown) {
  return error instanceof ApiError && Object.hasOwn(photoErrors, error.code)
    ? photoErrors[error.code] : errorMessage(error);
}

export function PostcardEditor({ api, navigate, initialDraft, initialProduct, working = false, imageRoutes }: {
  api: AccountApi; navigate: Navigate; initialDraft?: string; initialProduct?: Product; working?: boolean; imageRoutes?: string[];
}) {
  const [data, setData] = useState<Options>();
  const [draft, setDraft] = useState<Draft | null>(null);
  const postcardEnabled = !imageRoutes || imageRoutes.some(route => route === "postcard" || route === "builder");
  const visionEnabled = !imageRoutes || imageRoutes.includes("vision_board");
  const [product, setProduct] = useState<Product>(initialProduct ?? (postcardEnabled ? "postcard" : "vision_board"));
  const requestedDraft = useRef(initialDraft);
  const [wizardKey, setWizardKey] = useState(0);
  const [theme, setTheme] = useState("winter");
  const title = product === "vision_board" ? "Карта желаний" : working ? "Открытки" : "Новогодняя открытка";
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const command = useRef(crypto.randomUUID());
  const load = useCallback(async (initial: boolean) => {
    const current = await api.commerceGet<Options>(path + "?product=" + product);
    if (initial) {
      const resume = requestedDraft.current;
      if (resume) {
        const original = await api.commerceGet<Draft>(path + "/" + resume);
        if (original.product !== product) throw new ApiError("not_found");
        setDraft(original);
        requestedDraft.current = undefined;
      } else {
        setDraft(working && product === "postcard" ? null : current.latest);
      }
      setTheme(Object.keys(current.themes)[0]);
    }
    setData(current);
  }, [api, product, working]);
  useEffect(() => { void load(true).catch(error => setError(message(error))); }, [load]);

  const ownerPath = draft ? path + "/" + draft.id : "";
  const refresh = useCallback(async () => {
    if (!ownerPath) return;
    const current = await api.commerceGet<Draft>(ownerPath);
    setDraft(current);
    await load(false);
  }, [api, ownerPath, load]);

  useEffect(() => {
    if (draft?.state !== "queued" && draft?.state !== "running") return;
    const timer = window.setInterval(() => {
      void refresh().catch(error => setError(message(error)));
    }, 1400);
    return () => window.clearInterval(timer);
  }, [draft?.state, refresh]);
  const loadWork = useCallback(() => api.work(draft!.work_id!), [api, draft?.work_id]);

  async function run(label: string, action: () => Promise<void>) {
    setBusy(label);
    setError("");
    try { await action(); }
    catch (error) { setError(message(error)); }
    finally { setBusy(""); }
  }

  if (working && product === "postcard" && data?.builder && (!draft || draft.theme === "builder")) {
    return <>
      {!draft && data.latest?.state === "draft" && !data.latest.locked &&
        <button className="text-link" onClick={() => {
          setDraft(data.latest); setWizardKey(value => value + 1);
        }}>Продолжить черновик</button>}
      {visionEnabled && <button className="text-link" onClick={() => {
        setData(undefined); setDraft(null); setProduct("vision_board");
      }}>Перейти к карте желаний</button>}
      <PostcardWizard key={wizardKey} api={api} options={data} builder={data.builder} draft={draft}
        setDraft={setDraft} reloadRights={() => load(false)} reset={() => {
          setDraft(null); setWizardKey(value => value + 1);
        }} />
    </>;
  }

  return <section className="account-card account-stack">
    <h2>{title}</h2>
    <label className="account-field">Услуга
      <select value={product} disabled={!!busy || !data} onChange={event => {
        setData(undefined);
        setDraft(null);
        setError("");
        command.current = crypto.randomUUID();
        setProduct(event.target.value as Product);
      }}>
        {(postcardEnabled || product === "postcard") && <option value="postcard">{working ? "Открытки" : "Новогодняя открытка"}</option>}
        {(visionEnabled || product === "vision_board") && <option value="vision_board">Карта желаний</option>}
      </select>
    </label>
    {data && <p>Доступные генерации: <strong>{data.unlimited ? "Безлимит" : data.available}</strong></p>}
    {!working && <Notice>TEST · Используйте синтетическое изображение и текст без личных данных.</Notice>}
    {error && <p role="alert" className="account-error">{error}</p>}
    {busy && <p role="status">{busy}</p>}
    {!data && (error ? <button className="button secondary" disabled={!!busy}
      onClick={() => run("Загружаем редактор…", () => load(true))}>Повторить загрузку</button>
      : <p role="status">Загружаем редактор…</p>)}
    {data && <>
      <div className="account-actions">
        {draft && draft.state !== "queued" && draft.state !== "running" &&
          <button className="text-link" disabled={!!busy} onClick={() => {
            setDraft(null); setError(""); command.current = crypto.randomUUID();
          }}>{product === "postcard" ? "Создать новую открытку" : "Новый черновик"}</button>}
      </div>
      {!draft ? (!Object.keys(data.themes).length ? <Notice>Создание новых работ в этом разделе приостановлено.</Notice> : <form className="account-form" onChange={() => { command.current = crypto.randomUUID(); }} onSubmit={event => {
        event.preventDefault();
        if (!busy) void run("Создаём черновик…", async () => {
          setDraft(await api.commercePost<Draft>(path, { product, theme, idempotency_key: command.current }));
        });
      }}>
        <label className="account-field">{product === "vision_board" ? "Категория мечты" : "Оформление"}
          <select value={theme} disabled={!!busy} onChange={event => {
            setTheme(event.target.value); command.current = crypto.randomUUID();
          }}>{Object.entries(data.themes).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select>
        </label>
        <button className="button" disabled={!!busy}>Создать черновик</button>
      </form>) : <>
        <div><Status>{draft.product === "vision_board" && draft.state === "ready" ? "Карта желаний готова" : states[draft.state]}</Status></div>
        <p>{draft.title ?? data.themes[draft.theme]}</p>
        {draft.error && <p role="alert" className="account-error">{message(new ApiError(draft.error))}</p>}
        {["queued", "running"].includes(draft.state) && <p>Можно закрыть страницу и позднее открыть заказ в кабинете.</p>}
        {draft.state === "unknown" && <button className="button secondary" disabled={!!busy}
          onClick={() => run("Проверяем сохранённый результат…", async () => {
            setDraft(await api.commercePost<Draft>(ownerPath + "/reconcile", {})); await load(false);
          })}>Проверить сохранённый результат</button>}
        {draft.state === "ready" && draft.work_id && <>
          <DataQuery load={loadWork}>{work => <WorkList api={api} works={[work]} />}</DataQuery>
          <a className="text-link" href="/account/works" onClick={navigate("/account/works")}>Открыть «Мои работы»</a>
          {!imageRoutes && draft.product === "postcard" && <a className="text-link"
            href={(working ? "/account?" : "/account?test=postcard&") + "service=musical_upsell&work=" + encodeURIComponent(draft.work_id)}>
            Добавить персональную песню
          </a>}
        </>}
        {(draft.state === "draft" || draft.state === "queued") &&
          <button className="text-link" disabled={!!busy} onClick={() => run("Отменяем черновик…", async () => {
            setDraft(await api.commercePost<Draft>(ownerPath + "/cancel", {}));
          })}>Отменить черновик</button>}
        {!draft.slot && draft.state === "draft" &&
          <Subject busy={!!busy} working={working} confirm={() => run("Готовим разрешения…", async () => {
            setDraft(await api.commercePost<Draft>(ownerPath + "/photo-scope", { subject: "own_adult" }));
          })} />}
        {draft.slot && !draft.photos.length && !["ready", "cancelled", "expired"].includes(draft.state) &&
          <Editing key={draft.slot} api={api} draft={draft} setDraft={setDraft} available={data.available} working={working}
            wishLimit={data.wish_limit} reloadRights={() => load(false)} />}
        {draft.photos.length > 0 && !["ready", "cancelled", "expired"].includes(draft.state) && <>
          {draft.photos.map((item, index) => <details key={item.id} open={!item.ready || index === 0} className="account-confirm">
            <summary>Фото {index + 1} из {draft.photos.length} · {photoKinds[item.subject]}{item.ready ? " · загружено" : ""}</summary>
            <Editing api={api} draft={draft} item={item} setDraft={setDraft} available={data.available} working={working}
              wishLimit={data.wish_limit} reloadRights={() => load(false)} />
          </details>)}
        </>}
        {draft.slot && <WithdrawalHistory key={draft.id + draft.slot + draft.state} api={api} route={ownerPath}
          includeCurrent={draft.state === "ready" ? draft.slot : null} />}
      </>}
    </>}
  </section>;
}

const templatePreviews: Record<string, string> = {
  ny_stage_stars: "/account/assets/postcard-reference-stage-stars.webp",
  ny_luxury_tree: "/account/assets/postcard-reference-luxury-tree.webp",
  ny_grand_staircase: "/account/assets/postcard-reference-grand-staircase.webp",
};
const templateDescriptions: Record<string, string> = {
  ussrcalendar2027: "Годовой календарь на 2027 год с портретом.",
  sfamilysnowglobe: "Семейный портрет в зимней миниатюре.",
};
const ages = {
  adult_or_mixed: "Взрослые или взрослые с детьми",
  children: "Только дети",
  teen: "Есть подростки, взрослых нет",
};
type Setup = {
  event: string; template: string; theme_info: string; occasion: string; subject: string;
  subject_custom: string; style: string; details: string; people: number;
  age: keyof typeof ages | ""; count: number; photos: string[];
};
const blankSetup = (): Setup => ({ event: "", template: "", theme_info: "", occasion: "", subject: "",
  subject_custom: "", style: "", details: "", people: 0, age: "", count: 0, photos: [] });

function PostcardWizard({ api, options, builder, draft, setDraft, reloadRights, reset }: {
  api: AccountApi; options: Options; builder: Builder; draft: Draft | null; setDraft: (value: Draft) => void;
  reloadRights: () => Promise<void>; reset: () => void;
}) {
  const [values, setValues] = useState(blankSetup);
  const [step, setStep] = useState(() => {
    if (!draft) return "event";
    if (draft.state !== "draft" && !(draft.state === "blocked" && draft.error === "insufficient_image_credits")) return "result";
    const nextPhoto = draft.photos.findIndex(photo => !photo.ready);
    return nextPhoto >= 0 ? "upload-" + nextPhoto : draft.wish_ready ? "review" : "wish";
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [wish, setWish] = useState<string>();
  const [designDocument, setDesignDocument] = useState<DocumentDetail>();
  const focus = useRef<HTMLHeadingElement>(null);
  const inFlight = useRef(false);
  const created = useRef<{ signature: string; key: string; draft?: string }>(null);
  const route = path + "/" + draft?.id;
  const templates = builder.templates[values.event] ?? [];
  const roleTemplate = values.template === "mode_teacher" || values.template === "mode_coach";
  const custom = values.template === "custom-design" || !templates.length;
  const kinds = Object.entries(photoKinds).filter(([key]) =>
    (values.people > 1 || !key.startsWith("group_")) &&
    (values.age === "adult_or_mixed" || key === "child" || key === "group_children"));
  const setupSteps = [
    "event", ...(templates.length ? ["template"] : []),
    ...(roleTemplate ? ["theme_info"] : []),
    ...(custom ? [...(values.event === "custom" ? ["occasion"] : []), "subject",
      ...(values.subject === "custom" ? ["subject_custom"] : []), "style", "details"] : []),
    "people", "age", "count", ...Array.from({ length: values.count }, (_, i) => "kind-" + i),
  ];
  const photos = draft?.photos ?? [];
  const uploadSteps = photos.map((_, i) => "upload-" + i);
  const steps = [...(draft && !values.event ? [] : setupSteps), ...uploadSteps, "wish", "review"];
  const index = steps.indexOf(step);
  const uiStep = draft && draft.state !== "draft" && !(draft.state === "blocked" && draft.error === "insufficient_image_credits")
    ? "result" : step;
  const activePhoto = uiStep.startsWith("upload-") ? Number(uiStep.slice(7)) : -1;
  const activeKind = uiStep.startsWith("kind-") ? Number(uiStep.slice(5)) : -1;
  const currentPhoto = photos[activePhoto];
  const headings: Record<string, string> = { event: "Для какого повода открытка?", template: "Как её оформить?",
    theme_info: values.template === "mode_teacher" ? "Как зовут учителя и какой предмет он ведёт?" : "Как зовут тренера и какой это вид спорта?",
    occasion: "По какому поводу поздравляем?", subject: "Кто или что будет на открытке?",
    subject_custom: "Как выглядит главный персонаж или предмет?", style: "В каком стиле сделать открытку?",
    details: "Какой сюжет и фон вы хотите?", people: "Сколько людей будет на открытке?",
    age: "Какого они возраста?", count: "Сколько фото вы загрузите?", consent: "Разрешите обработку описания",
    wish: "Что написать на открытке?", review: "Проверьте открытку перед запуском",
    result: draft?.state === "ready" ? "Открытка готова" : "Ваша открытка" };
  const photoNumber = activePhoto >= 0 ? `Фото ${activePhoto + 1} из ${photos.length}` : "";
  const title = activeKind >= 0 ? `Кто на фото ${activeKind + 1}?` : activePhoto >= 0
    ? (currentPhoto?.ready ? "Фото загружено" : "Загрузите фото") : headings[uiStep];

  useEffect(() => { focus.current?.focus({ preventScroll: true }); focus.current?.scrollIntoView({ block: "nearest" }); }, [uiStep]);
  useEffect(() => {
    if ((uiStep !== "wish" && uiStep !== "review") || wish !== undefined || !draft?.wish_ready || !draft.slot) return;
    let live = true;
    api.commerceGet<{ wish: string }>(route + "/photo/" + draft.slot + "/wish")
      .then(saved => { if (live) setWish(saved.wish); }, failure => { if (live) setError(message(failure)); });
    return () => { live = false; };
  }, [api, draft?.slot, draft?.wish_ready, route, uiStep, wish]);
  const loadWork = useCallback(() => api.work(draft!.work_id!), [api, draft?.work_id]);

  async function run(action: () => Promise<void>) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true); setError("");
    try { await action(); }
    catch (failure) { setError(message(failure)); }
    finally { inFlight.current = false; setBusy(false); }
  }
  function go(next: string) { setStep(next); setError(""); }
  function update(patch: Partial<Setup>, next: string) { setValues(prior => ({ ...prior, ...patch })); go(next); }

  function payload(current: Setup) {
    return { event: current.event, people: current.people, age: current.age, photos: current.photos.slice(0, current.count),
      ...(custom ? { subject: current.subject, style: current.style, details: current.details.trim(),
        ...(current.event === "custom" ? { occasion: current.occasion.trim() } : {}),
        ...(current.subject === "custom" ? { subject_custom: current.subject_custom.trim() } : {}) }
        : { template: current.template, ...(roleTemplate ? { theme_info: current.theme_info.trim() } : {}) }) };
  }

  async function prepare(current: Setup, confirmed = false) {
    if ((custom || roleTemplate) && !confirmed) {
      const status = (await api.status()).permissions.find(item => item.permission === "personal_data_processing" && item.scope?.kind === "global");
      if (!status?.allowed) {
        const document = (await api.documents()).documents.find(item => item.permission === "personal_data_processing");
        if (!status?.can_decide || !document) throw new ApiError("privacy_unavailable");
        setDesignDocument(await api.document(document.id));
        go("consent");
        return;
      }
    }
    const design = payload(current);
    const signature = JSON.stringify(design);
    if (draft && created.current?.signature === signature && created.current.draft === draft.id) {
      go("upload-0");
      return;
    }
    if (created.current?.signature !== signature) created.current = { signature, key: crypto.randomUUID() };
    const made = await api.commercePost<Draft>(path, { product: "postcard", theme: "builder", design, idempotency_key: created.current.key });
    created.current.draft = made.id;
    setDraft(made);
    go("upload-0");
  }

  function photoKind(selected: string) {
    const next = { ...values, photos: values.photos.slice() };
    next.photos[activeKind] = selected;
    setValues(next);
    if (activeKind + 1 < values.count) go("kind-" + (activeKind + 1));
    else void run(() => prepare(next));
  }

  function saveWish(text: string) {
    if (!draft?.slot) return;
    void run(async () => {
      setDraft(await api.commercePost<Draft>(route + "/photo/" + draft.slot + "/wish", { wish: text }));
      setWish(text);
      go("review");
    });
  }

  function choices(entries: [string, string][], select: (key: string) => void, value?: string) {
    return <div className="postcard-wizard-choices">{entries.map(([key, name]) =>
      <button key={key} type="button" className="postcard-wizard-choice" disabled={busy}
        aria-pressed={key === value} onClick={() => select(key)}
        aria-label={templateDescriptions[key] ? name : undefined}
        aria-describedby={templateDescriptions[key] ? "template-description-" + key : undefined}>
        {templatePreviews[key] && <img src={templatePreviews[key]} alt="" loading="lazy" />}
        <span>{name}</span>
        {templateDescriptions[key] && <small id={"template-description-" + key}>{templateDescriptions[key]}</small>}
      </button>)}</div>;
  }

  function textStep(key: "theme_info" | "occasion" | "subject_custom" | "details", limit: number, next: string) {
    return <form className="account-form" onSubmit={event => { event.preventDefault(); go(next); }}>
      <textarea aria-label={title} rows={key === "details" ? 5 : 2} disabled={busy} value={values[key]}
        maxLength={limit} onChange={event => setValues(prior => ({ ...prior, [key]: event.target.value }))} autoComplete="off" />
      <button className="button" disabled={busy || !values[key].trim()}>Продолжить</button>
    </form>;
  }

  return <section className="account-card account-stack postcard-wizard">
    {uiStep !== "result" && <div className="account-stack">
      <small>Шаг {index >= 0 ? index + 1 : setupSteps.length} из {steps.length}{activePhoto >= 0 && " — загрузка фотографии"}</small>
      <progress aria-label="Прогресс создания открытки" max={steps.length} value={index >= 0 ? index + 1 : setupSteps.length} />
    </div>}
    <h2 tabIndex={-1} ref={focus}>{title}</h2>
    <p>Доступные генерации: <strong>{options.unlimited ? "Безлимит" : options.available}</strong></p>
    {error && <p role="alert" className="account-error">{error}</p>}
    {busy && <p role="status">Сохраняем изменения…</p>}
    {draft && values.event && setupSteps.includes(uiStep) && <p>Если изменить параметры, новая открытка получит свои разрешения и фотографии. Уже сохранённый заказ останется в кабинете.</p>}
    {uiStep === "event" && choices(Object.entries(builder.events), event => {
      const same = values.event === event;
      update(same ? {} : { event, template: "", theme_info: "", occasion: "" },
        builder.templates[event]?.length ? "template" : event === "custom" ? "occasion" : "subject");
    }, values.event)}
    {uiStep === "template" && choices([...templates.map(([name, key]): [string, string] => [key, name]), ["custom-design", "Свой дизайн"]],
      template => update({ template, ...(template === values.template ? {} : { theme_info: "" }) }, template === "custom-design"
        ? values.event === "custom" ? "occasion" : "subject"
        : template === "mode_teacher" || template === "mode_coach" ? "theme_info" : "people"), values.template)}
    {uiStep === "theme_info" && textStep("theme_info", 500, "people")}
    {uiStep === "occasion" && textStep("occasion", 100, "subject")}
    {uiStep === "subject" && choices(Object.entries(builder.subjects), subject => update({ subject }, subject === "custom" ? "subject_custom" : "style"), values.subject)}
    {uiStep === "subject_custom" && textStep("subject_custom", 120, "style")}
    {uiStep === "style" && choices(Object.entries(builder.styles), style => update({ style }, "details"), values.style)}
    {uiStep === "details" && textStep("details", 2000, "people")}
    {uiStep === "people" && choices(Array.from({ length: builder.max_people }, (_, i) => [String(i + 1), String(i + 1)]),
      value => update({ people: Number(value), count: Math.min(values.count, Number(value)) }, "age"), String(values.people))}
    {uiStep === "age" && choices(Object.entries(ages), age => update({ age: age as Setup["age"] }, "count"), values.age)}
    {uiStep === "count" && choices(Array.from({ length: Math.min(values.people, builder.max_photos) }, (_, i) => [String(i + 1), String(i + 1)]),
      value => update({ count: Number(value) }, "kind-0"), String(values.count))}
    {activeKind >= 0 && choices(kinds, photoKind, values.photos[activeKind])}
    {uiStep === "consent" && designDocument && <>
      <p>Подтвердите обработку данных перед отправкой собственного описания.</p>
      <details className="account-confirm">
        <summary>Прочитать документ</summary>
        <p className="account-consent-text">{designDocument.text}</p>
        <button className="button" disabled={busy} onClick={() => void run(async () => {
        try {
          const challenge = await api.challenge("personal_data_processing", "grant", designDocument);
          await api.decision(challenge.challenge, "grant");
        } catch (failure) {
          if (!(failure instanceof ApiError) || !["document_changed", "challenge_expired"].includes(failure.code)) throw failure;
          await prepare(values);
          return;
        }
        await prepare(values, true);
        })}>Разрешить обработку данных</button>
      </details>
    </>}
    {currentPhoto && draft && <>
      <p className="postcard-photo-label">{photoNumber} · {photoKinds[currentPhoto.subject]}</p>
      <Editing key={currentPhoto.id} api={api} draft={draft} item={currentPhoto}
        setDraft={setDraft} available={options.available} working wishLimit={options.wish_limit} reloadRights={reloadRights}
        photoOnly onContinue={() => go(photos[activePhoto + 1] ? "upload-" + (activePhoto + 1) : "wish")} />
    </>}
    {uiStep === "wish" && <>
      <label className="account-field">Поздравление<textarea value={wish ?? ""} rows={4} maxLength={options.wish_limit}
        onChange={event => setWish(event.target.value)} disabled={busy} /></label>
      <div className="account-actions">
        <button className="button" disabled={busy || !wish?.trim()} onClick={() => saveWish(wish!.trim())}>Продолжить</button>
        <button className="button secondary" disabled={busy} onClick={() => saveWish("")}>Без надписи</button>
      </div>
    </>}
    {uiStep === "review" && draft && <>
      <p><strong>{draft.title}</strong>{values.people > 0 && ` · Участников: ${values.people} · ${ages[values.age as keyof typeof ages]}`}</p>
      {templatePreviews[values.template] && <img className="postcard-wizard-reference" src={templatePreviews[values.template]} alt={draft.title} />}
      <div className="postcard-wizard-photos">{photos.map((item, i) => <ReviewPhoto key={item.id} api={api} draft={draft.id} item={item} index={i} />)}</div>
      <p>{draft.blank_caption ? "Без надписи" : wish}</p>
      <CheckoutReview api={api} route={route} available={options.available} product="postcard" setDraft={setDraft}
        reloadRights={reloadRights} wizard />
    </>}
    {uiStep === "result" && draft && <>
      <p role="status">{states[draft.state]}</p>
      {draft.error && <p role="alert">{message(new ApiError(draft.error))}</p>}
      {["queued", "running"].includes(draft.state) && <><progress aria-label="Открытка создаётся" />
        <p>Готовую открытку можно будет найти в разделе «Мои работы».</p></>}
      {draft.state === "unknown" && <button className="button secondary" disabled={busy} onClick={() => void run(async () => {
        setDraft(await api.commercePost<Draft>(route + "/reconcile", {})); await reloadRights();
      })}>Проверить результат</button>}
      {draft.state === "ready" && draft.work_id && <DataQuery load={loadWork}>{work => work.content_available &&
        <figure className="account-postcard-preview">
          <img src={workContent(work.id)} alt="Готовая открытка" referrerPolicy="no-referrer" />
          <a className="button" href={workContent(work.id).replace(/\/content$/, "/download")} download>Скачать открытку</a>
        </figure>}</DataQuery>}
      {draft.state !== "queued" && draft.state !== "running" &&
        <div className="account-actions"><button className="button secondary" disabled={busy} onClick={reset}>Создать новую открытку</button>
          <a className="text-link" href="/account/works">Мои работы</a></div>}
    </>}
    {draft?.slot && (uiStep === "result" || activePhoto >= 0) && <WithdrawalHistory api={api} route={route} includeCurrent={null} key={draft.id + draft.state + draft.slot} />}
    {uiStep !== "result" && <div className="account-actions">
      {(index > 0 || step === "consent") && <button className="button secondary" disabled={busy}
        onClick={() => go(step === "consent" ? "kind-" + (values.count - 1) : steps[index - 1])}>Назад</button>}
      {draft?.state === "draft" && <button className="text-link" disabled={busy} onClick={reset}>Начать новую открытку</button>}
    </div>}
  </section>;
}

function PrivatePhoto({ src, label }: { src: string; label: string }) {
  const [failed, setFailed] = useState(false);
  return failed ? <span role="status">Фото пока не удалось показать.
    {" "}<button className="text-link" type="button" onClick={() => setFailed(false)}>Повторить</button>
  </span> : <img src={src} alt={label} referrerPolicy="no-referrer" onError={() => setFailed(true)} />;
}

function ReviewPhoto({ api, draft, item, index }: { api: AccountApi; draft: string; item: DraftPhoto; index: number }) {
  const src = api.editorPreviewUrl(draft, item.id);
  return <figure>{item.ready && <PrivatePhoto key={src} src={src} label={`Загруженное фото ${index + 1}`} />}
    <figcaption>Фото {index + 1} · {photoKinds[item.subject]}</figcaption></figure>;
}

function WithdrawalHistory({ api, route, includeCurrent }: { api: AccountApi; route: string; includeCurrent: string | null }) {
  const [slots, setSlots] = useState<string[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    let live = true;
    api.commerceGet<{ slots: string[] }>(route + "/withdrawal-slots").then(result => {
      if (live) setSlots(includeCurrent && !result.slots.includes(includeCurrent)
        ? [...result.slots, includeCurrent] : result.slots);
    }, failure => { if (live) setError(message(failure)); });
    return () => { live = false; };
  }, [api, route, includeCurrent]);
  if (!slots.length) return error ? <p role="alert">{error}</p> : null;
  return <details className="account-confirm">
    <summary>Отзыв согласия для ранее загруженных фото</summary>
    {slots.map((slot, index) => <Withdrawal key={slot} api={api} route={route + "/photo/" + slot} index={index + 1} />)}
  </details>;
}

function Withdrawal({ api, route, index }: { api: AccountApi; route: string; index: number }) {
  const [items, setItems] = useState<Confirmation[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const refresh = useCallback(async () => {
    setItems((await api.commerceGet<{ items: Confirmation[] }>(route + "/withdrawals")).items);
  }, [api, route]);
  async function revoke(item: Confirmation) {
    if (!item.withdrawal_document) return;
    const { id, version, sha256 } = item.withdrawal_document;
    setBusy(true);
    setError("");
    try {
      const challenge = await api.commercePost<{ challenge: string }>(route + "/permissions/challenge", {
        document: { id, version, sha256 }, permission: item.permission, action: "revoke",
      });
      await api.commercePost(route + "/permissions/withdraw", { challenge: challenge.challenge });
      await refresh();
    } catch (failure) { setError(message(failure)); }
    finally { setBusy(false); }
  }
  return <details className="account-confirm" onToggle={event => {
    if (event.currentTarget.open) void refresh().catch(failure => setError(message(failure)));
  }}>
    <summary>Фото {index}</summary>
    {error && <p role="alert">{error}</p>}
    {items.map(item => <div key={item.permission}>
      <p>{labels[item.permission]} · {item.withdrawal_document?.version}</p>
      <p>{item.withdrawal_document?.text}</p>
      <button className="text-link" disabled={busy} onClick={() => void revoke(item)}>Отозвать</button>
    </div>)}
  </details>;
}

function Subject({ busy, confirm, working }: { busy: boolean; confirm: () => void; working: boolean }) {
  const [choice, setChoice] = useState("");
  return <div className="account-stack">
    <label className="account-field">Чья фотография
      <select value={choice} onChange={event => setChoice(event.target.value)}>
        <option value="">Выберите вариант</option>
        <option value="own">Моя, мне есть 18 лет</option>
        <option value="other">Другого взрослого</option>
        <option value="child">Ребёнка</option>
        <option value="mixed">Нескольких людей</option>
      </select>
    </label>
    {choice && choice !== "own" && <Notice>{working
      ? "Сейчас в кабинете можно загрузить своё фото, если вам 18 лет или больше. Для остальных фотографий оформите заказ в MAX."
      : "В этом тесте доступен сценарий только для собственного фото совершеннолетнего. Для чужих фотографий, детских фото и групповых снимков загрузка закрыта."}</Notice>}
    <button className="button secondary" disabled={choice !== "own" || busy} onClick={confirm}>Показать документы</button>
  </div>;
}

function Editing({ api, draft, item, setDraft, available, wishLimit, reloadRights, working, photoOnly = false, onContinue }: {
  api: AccountApi; draft: Draft; setDraft: (value: Draft) => void; available: number; wishLimit: number; reloadRights: () => Promise<void>;
  working: boolean; item?: DraftPhoto; photoOnly?: boolean; onContinue?: () => void;
}) {
  const [perms, setPerms] = useState<Confirmation[]>();
  const [wish, setWish] = useState("");
  const [saved, setSaved] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [progress, setProgress] = useState(0);
  const [chosenFile, setChosenFile] = useState<File>();
  const upload = useRef<AbortController>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const route = path + "/" + draft.id;
  const slot = item?.id ?? draft.slot!;
  const photoReady = item?.ready ?? draft.photo_ready;
  const main = slot === draft.slot;
  const photo = route + "/photo/" + slot;
  const approved = !!perms?.length && perms.every(item => item.allowed);
  const canEdit = !draft.locked && draft.state === "draft";

  useEffect(() => {
    let live = true;
    const refresh = () => api.commerceGet<{ items: Confirmation[] }>(photo + "/permissions")
      .then(data => { if (live) setPerms(data.items); }, error => {
        if (live) { setPerms(undefined); setError(message(error)); }
      });
    void refresh();
    window.addEventListener("focus", refresh);
    return () => { live = false; window.removeEventListener("focus", refresh); };
  }, [api, photo]);

  useEffect(() => {
    if (photoOnly || !main || !approved || !draft.wish_ready) return;
    let live = true;
    api.commerceGet<{ wish: string }>(photo + "/wish").then(data => {
      if (live) { setWish(data.wish); setSaved(data.wish); }
    }, error => { if (live) setError(message(error)); });
    return () => { live = false; };
  }, [api, main, approved, draft.wish_ready, photo, photoOnly]);

  useEffect(() => () => upload.current?.abort(), []);

  async function run(label: string, action: () => Promise<void>) {
    setBusy(label);
    setError("");
    try { await action(); }
    catch (error) { setError(message(error)); }
    finally { setBusy(""); }
  }

  function decision(item: Confirmation, action: Action, panel?: HTMLDetailsElement | null) {
    return run("Сохраняем решение…", async () => {
      const document = action === "revoke" ? item.withdrawal_document : item.document;
      if (!document) throw new ApiError("document_changed");
      const { id, version, sha256 } = document;
      const challenge = await api.commercePost<{ challenge: string }>(photo + "/permissions/challenge", {
        permission: item.permission, action, document: { id, version, sha256 },
      });
      const response = await api.commercePost<{ items: Confirmation[] }>(
        photo + "/permissions/" + (action === "revoke" ? "withdraw" : "decision"), { challenge: challenge.challenge },
      );
      setPerms(response.items);
      if (panel && response.items.some(updated => updated.permission === item.permission && updated.allowed)) {
        panel.open = false;
        panel.querySelector("summary")?.focus({ preventScroll: true });
      }
      if (action === "revoke") { setWish(""); setSaved(""); }
    });
  }

  function sendFile() {
    const file = chosenFile ?? fileInput.current?.files?.[0];
    if (!file || !approved || !canEdit) return;
    void run("Загружаем фото…", async () => {
      const controller = new AbortController();
      upload.current = controller;
      setProgress(0);
      try {
        setDraft(await api.editorUpload<Draft>(draft.id, slot, file, controller.signal, setProgress));
        setChosenFile(undefined);
        if (fileInput.current) fileInput.current.value = "";
      } finally {
        upload.current = null;
      }
    });
  }

  return <div className="account-stack">
    {error && <p role="alert" className="account-error">{error}</p>}
    {busy && <p role="status">{busy}</p>}
    {perms && <div className="account-consents" aria-label="Согласия для фотографии">
      {!approved && canEdit && <div className="postcard-consent-intro">
        <h3>Подтвердите согласия перед загрузкой фото</h3>
        <p>Откройте и подтвердите каждый пункт перед загрузкой фотографии.</p>
      </div>}
      {perms.map(item => <details key={item.permission} className="account-confirm account-consent">
        <summary className="postcard-consent-summary">
          <span>{labels[item.permission]}</span>
          <span className="postcard-consent-status" data-allowed={item.allowed}>{item.allowed ? "Подтверждено" :
            item.last_action === "decline" ? "Отклонено" : item.last_action === "revoke" ? "Отозвано" : "Не подтверждено"}</span>
          <span className="postcard-consent-open">Открыть <span aria-hidden="true">⌄</span></span>
          <span className="postcard-consent-close">Свернуть <span aria-hidden="true">⌃</span></span>
        </summary>
        <div className="account-consent-body">
          {item.document && <>
            <p className="account-consent-version">Версия {item.document.version}</p>
            <p className="account-consent-text">{item.document.text}</p>
            {!item.allowed && canEdit && <div className="account-actions">
              <button className="button secondary" disabled={!!busy}
                onClick={event => {
                  const panel = event.currentTarget.closest("details");
                  const action = item.permission === "terms_acceptance" ? "accept" :
                    item.permission === "third_party_photo_authorization" || item.permission === "child_data_representative_confirmation"
                      ? "attest" : "grant";
                  void decision(item, action, panel);
                }}>Подтвердить</button>
              <button className="text-link" disabled={!!busy} onClick={() => decision(item, "decline")}>Отклонить</button>
            </div>}
          </>}
          {item.withdrawal_document && <details className="account-consent-withdrawal">
            <summary>Документ для отзыва</summary>
            <p className="account-consent-version">Версия {item.withdrawal_document.version}</p>
            <p className="account-consent-text">{item.withdrawal_document.text}</p>
            <button className="text-link" disabled={!!busy} onClick={() => decision(item, "revoke")}>Отозвать</button>
          </details>}
        </div>
      </details>)}
    </div>}
    {approved && !photoReady && canEdit && <form className="account-form" onSubmit={event => {
      event.preventDefault(); if (!busy) sendFile();
    }}>
      <label className="account-field">{working ? "Фотография" : "Синтетическая фотография"}
        <input type="file" accept="image/jpeg,image/png,image/webp" required ref={fileInput} disabled={!!busy} onChange={event => setChosenFile(event.target.files?.[0])} />
      </label>
      <small>JPEG, PNG или WebP, до 8 МиБ и 16 мегапикселей.</small>
      {upload.current && <label className="account-field">Загрузка фото
        <progress value={progress} max={100}>{progress}%</progress>
      </label>}
      <div className="account-actions">
        <button className="button" disabled={!!busy}>Загрузить фото</button>
        {upload.current && <button className="text-link" type="button" onClick={() => upload.current?.abort()}>Прервать загрузку</button>}
      </div>
    </form>}
    {approved && photoReady && <>
      {!photoOnly && <p role="status">Фото загружено</p>}
      <figure className={"account-postcard-preview " + draft.theme}>
        <figcaption>Предварительный просмотр</figcaption>
        <PrivatePhoto key={slot} src={api.editorPreviewUrl(draft.id, slot)} label="Фотография для открытки" />
        {saved && <p>{saved}</p>}
      </figure>
      {canEdit && <>
        <button className="text-link" disabled={!!busy} onClick={() => run("Готовим замену…", async () => {
          setDraft(await api.commercePost<Draft>(route + "/photo-scope", { subject: "own_adult", previous_slot: slot }));
        })}>Заменить фото</button>
        {main && !photoOnly && <form className="account-form" onSubmit={event => {
          event.preventDefault();
          if (!busy) void run("Сохраняем пожелание…", async () => {
            setDraft(await api.commercePost<Draft>(photo + "/wish", { wish }));
            setSaved(wish.trim()); setWish(wish.trim());
          });
        }}>
          <label className="account-field">Ваше пожелание
            <textarea rows={4} value={wish} onChange={event => setWish(event.target.value)} maxLength={600} disabled={!!busy} required />
          </label>
          <small>{Array.from(wish).length} / {wishLimit}</small>
          <button className="button secondary" disabled={!!busy || saved === wish || !wish.trim() ||
            Array.from(wish).length > wishLimit}>Сохранить пожелание</button>
          {draft.theme === "builder" && !draft.blank_caption && <button type="button" className="text-link"
            disabled={!!busy} onClick={() => run("Сохраняем открытку без надписи…", async () => {
              setDraft(await api.commercePost<Draft>(photo + "/wish", { wish: "" }));
              setSaved(""); setWish("");
            })}>Оставить без надписи</button>}
        </form>}
      </>}
      {photoOnly && onContinue && <button className="button" disabled={!!busy} onClick={onContinue}>Продолжить</button>}
      {!photoOnly && main && draft.photos.every(source => source.ready) &&
        (canEdit || draft.error === "insufficient_image_credits") && draft.wish_ready &&
        (saved || draft.blank_caption) && saved === wish &&
        <CheckoutReview api={api} route={route} available={available} product={draft.product} setDraft={setDraft} reloadRights={reloadRights} />}

    </>}
  </div>;
}

function CheckoutReview({ api, route, setDraft, reloadRights, available, product, wizard = false }: {
  api: AccountApi; route: string; setDraft: (draft: Draft) => void; reloadRights: () => Promise<void>; available: number; product: Product; wizard?: boolean;
}) {
  const [review, setReview] = useState<Review>();
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const [error, setError] = useState("");
  const [offer, setOffer] = useState("");
  const [terms, setTerms] = useState<DocumentDetail>();
  const command = useRef(crypto.randomUUID());
  const request = useCallback(() => api.commerceGet<Review>(route + "/review"), [api, route]);
  useEffect(() => {
    let live = true;
    function refresh() {
      void request().then(value => { if (live) setReview(value); }, failure => { if (live) setError(message(failure)); });
    }
    refresh();
    window.addEventListener("focus", refresh);
    return () => { live = false; window.removeEventListener("focus", refresh); };
  }, [request, available]);

  async function run(action: () => Promise<void>) {
    if (submitting.current) return;
    submitting.current = true;
    setBusy(true); setError("");
    try { await action(); }
    catch (failure) { setError(message(failure)); }
    finally { submitting.current = false; setBusy(false); }
  }
  async function refresh() {
    setReview(await request());
    await reloadRights();
  }
  function start(free: boolean) {
    return run(async () => {
      if (free) await api.commercePost("/postcards/trial", {});
      setDraft(await api.commercePost<Draft>(route + "/start", {}));
      await reloadRights();
    });
  }
  const checkout = review?.checkout;
  const selectedOffer = offer || review?.offers[0]?.code;
  return <section className="account-stack" aria-label="Подтверждение и оплата заказа">
    {!wizard && <h3>Проверьте параметры перед запуском</h3>}
    {error && <p role="alert" className="account-error">{error}</p>}
    {!review && !error && <p role="status">Проверяем доступные генерации…</p>}
    {review && <>
      {(review.unlimited || review.available > 0) && <>
        <p>{review.unlimited ? "Безлимит · генерация доступна" : `Стоимость — 1 генерация. После списания останется ${review.after_generation}.`}</p>
        <button className="button" disabled={busy} onClick={() => void start(false)}>{product === "vision_board" ? "Подтвердить и создать карту" : "Подтвердить и создать открытку"}</button>
      </>}
      {review.trial_available && !review.available && <button className="button" disabled={busy}
        onClick={() => void start(true)}>Создать бесплатно</button>}
      {wizard && !review.unlimited && !review.available && !review.trial_available && !checkout && <>
        <p>Доступных генераций нет. Для этого аккаунта бесплатный запуск сейчас недоступен.</p>
        <DataQuery load={api.identities}>{profile => profile.identities.some(item => item.provider === "max" && item.verified)
          ? <p>MAX привязан. Доступный остаток учитывается в обоих каналах.</p>
          : <p>MAX не привязан. Сейчас показаны права кабинета Web.</p>}</DataQuery>
        <a className="text-link" href="/account/balance">Баланс и права</a>
      </>}
      {!review.unlimited && !review.available && !checkout && <>
        <ImagePackages offers={review.offers} selected={selectedOffer} disabled={busy || !review.sales_open}
          select={code => { setOffer(code); command.current = crypto.randomUUID(); }} />
        {review.sales_open && !review.terms_accepted && (!terms
          ? <button className="button secondary" disabled={busy} onClick={() => void run(async () => {
            const doc = (await api.documents()).documents.find(item => item.permission === "terms_acceptance");
            if (!doc) throw new ApiError("document_changed");
            setTerms(await api.document(doc.id));
          })}>Условия покупки пакета</button>
          : <div className="account-confirm account-stack">
            <p>Версия {terms.version}</p>
            <p>{terms.text}</p>
            <button className="button secondary" disabled={busy} onClick={() => void run(async () => {
              const challenge = await api.challenge("terms_acceptance", "accept", terms);
              await api.decision(challenge.challenge, "accept");
              await refresh();
            })}>Принять условия покупки пакета</button>
          </div>)}
        {review.sales_open ? <button className="button secondary" disabled={busy || !selectedOffer || !review.terms_accepted} onClick={() => void run(async () => {
          await api.commercePost<Checkout>(route + "/checkout", { package: selectedOffer, idempotency_key: command.current });
          await refresh();
        })}>Оформить пакет</button> : <p>Пакет можно будет приобрести после открытия продаж на сайте.</p>}
      </>}
      {checkout && <div className="account-stack">
        <p>Пакет на {checkout.package.credits} ген. · {rubles.format(checkout.package.amount_kopecks / 100)}</p>
        <p role="status">{checkout.state === "paid" ? "Оплата подтверждена. Фото и пожелание сохранены."
          : checkout.state === "link_unknown" ? "Ссылка на оплату проверяется."
          : checkout.state === "expired" ? "Срок оформления счёта истёк."
          : checkout.state === "reconciliation_required" ? "Платёж требует сверки."
          : "Ожидаем подтверждение платежа."}</p>
        <ProdamusLink checkout={checkout} />
        {checkout.state === "pending" && checkout.simulator && <button className="button secondary" disabled={busy}
          onClick={() => void run(async () => {
            await api.fixturePayment(checkout.id, checkout.simulator!, "approve");
            await refresh();
          })}>Подтвердить TEST-оплату</button>}
        {checkout.state !== "paid" && <button className="text-link" disabled={busy} onClick={() => void run(refresh)}>
          Проверить оплату
        </button>}
      </div>}
    </>}
  </section>;
}
