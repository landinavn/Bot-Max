import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, errorMessage } from "./api.ts";
import type { AccountApi, Action, DocumentDetail, Permission } from "./api.ts";
import { Notice, ProdamusLink, Status, WorkList } from "./panels.tsx";
import type { PaymentLink } from "./panels.tsx";
import type { Navigate } from "./preview.tsx";
import { DataQuery } from "./query.tsx";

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
  provider_rate_limit: "Сервис ограничил приём запросов.",
  provider_timeout: "Сервис не вернул ответ вовремя.",
  provider_unknown: "Не удалось подтвердить результат запроса.",
  provider_invalid_response: "Сервис вернул неполный или повреждённый результат.",
  invalid_wish: "Проверьте длину пожелания и уберите управляющие символы.",
  invalid_card_design: "Проверьте выбранные параметры оформления.",
  design_consent_required: "Для собственного описания подтвердите обработку данных в разделе «Приватность».",
};

type Product = "postcard" | "vision_board";
type DraftPhoto = { id: string; subject: string; ready: boolean };
type Draft = { id: string; product: Product; theme: string; state: keyof typeof states; slot: string | null; expires_at: number;
  photos: DraftPhoto[]; photo_ready: boolean; wish_ready: boolean; blank_caption: boolean; locked: boolean;
  work_id: string | null; error: string | null; title: string };
type Builder = { events: Record<string, string>; styles: Record<string, string>; subjects: Record<string, string>;
  templates: Record<string, [string, string][]>; max_people: number; max_photos: number };
type Options = { themes: Record<string, string>; latest: Draft | null; available: number; wish_limit: number; builder: Builder | null };
type Offer = { code: string; credits: number; amount_kopecks: number };
type Checkout = PaymentLink & { id: string; package: Offer; simulator: string | null };
type Review = { draft: Draft; available: number; after_generation: number | null; trial_available: boolean;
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

function cardDesign(form: HTMLFormElement) {
  const values = new FormData(form);
  const photos = values.getAll("photo_kind").map(String);
  values.delete("photo_kind");
  return { ...Object.fromEntries(values), people: Number(values.get("people")), photos };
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
  const [theme, setTheme] = useState("winter");
  const title = product === "vision_board" ? "Карта желаний" : working ? "Открытки" : "Новогодняя открытка";
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const command = useRef(crypto.randomUUID());
  const load = useCallback(async (initial: boolean) => {
    const current = await api.commerceGet<Options>(path + "?product=" + product);
    setData(current);
    if (initial) {
      const resume = requestedDraft.current;
      if (resume) {
        const original = await api.commerceGet<Draft>(path + "/" + resume);
        if (original.product !== product) throw new ApiError("not_found");
        setDraft(original);
        requestedDraft.current = undefined;
      } else {
        setDraft(current.latest);
      }
      setTheme(Object.keys(current.themes)[0]);
    }
  }, [api, product]);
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
    {data && <p>Доступные генерации: <strong>{data.available}</strong></p>}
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
          }}>Новый черновик</button>}
      </div>
      {!draft ? (!Object.keys(data.themes).length ? <Notice>Создание новых работ в этом разделе приостановлено.</Notice> : <form className="account-form" onChange={() => { command.current = crypto.randomUUID(); }} onSubmit={event => {
        event.preventDefault();
        const design = theme === "builder" ? cardDesign(event.currentTarget) : undefined;
        if (!busy) void run("Создаём черновик…", async () => {
          setDraft(await api.commercePost<Draft>(path, { product, theme, design, idempotency_key: command.current }));
        });
      }}>
        <label className="account-field">{product === "vision_board" ? "Категория мечты" : "Оформление"}
          <select value={theme} disabled={!!busy} onChange={event => {
            setTheme(event.target.value); command.current = crypto.randomUUID();
          }}>{Object.entries(data.themes).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select>
        </label>
        {theme === "builder" && data.builder && <BuilderFields builder={data.builder} busy={!!busy} />}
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
            <summary>Фото {index + 1} · {photoKinds[item.subject]}{item.ready ? " · загружено" : ""}</summary>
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

function BuilderFields({ builder, busy }: { builder: Builder; busy: boolean }) {
  const [event, setEvent] = useState(Object.keys(builder.events)[0]);
  const [template, setTemplate] = useState(builder.templates[event]?.[0]?.[1] ?? "");
  const [subject, setSubject] = useState(Object.keys(builder.subjects)[0]);
  const [people, setPeople] = useState(1);
  const [age, setAge] = useState("adult_or_mixed");
  const [photoCount, setPhotoCount] = useState(1);
  const templates = builder.templates[event] ?? [];
  const allowedKinds = Object.entries(photoKinds).filter(([key]) =>
    (people !== 1 || !key.startsWith("group_")) &&
    (age === "adult_or_mixed" || key === "child" || key === "group_children"));
  return <>
    <label className="account-field">Повод
      <select name="event" value={event} disabled={busy} onChange={change => {
        const selected = change.target.value;
        setEvent(selected);
        setTemplate(builder.templates[selected]?.[0]?.[1] ?? "");
      }}>{Object.entries(builder.events).map(([key, title]) => <option value={key} key={key}>{title}</option>)}</select>
    </label>
    {!!templates.length && <label className="account-field">Шаблон
      <select name={template ? "template" : undefined} value={template} disabled={busy}
        onChange={change => setTemplate(change.target.value)}>
        {templates.map(([title, key]) => <option value={key} key={key}>{title}</option>)}
        <option value="">Описать свой сюжет</option>
      </select>
    </label>}
    {(template === "mode_teacher" || template === "mode_coach") && <label className="account-field">
      {template === "mode_teacher" ? "Имя учителя и предмет" : "Имя тренера и вид спорта"}
      <input name="theme_info" maxLength={500} disabled={busy} required />
    </label>}
    {!template && <>
      {event === "custom" && <label className="account-field">Ваш повод
        <input name="occasion" required maxLength={100} disabled={busy} />
      </label>}
      <label className="account-field">Кто или что на открытке
        <select name="subject" value={subject} disabled={busy} onChange={change => setSubject(change.target.value)}>
          {Object.entries(builder.subjects).map(([key, title]) => <option value={key} key={key}>{title}</option>)}
        </select>
      </label>
      {subject === "custom" && <label className="account-field">Главный персонаж или предмет
        <input name="subject_custom" required maxLength={120} disabled={busy} />
      </label>}
      <label className="account-field">Стиль
        <select name="style" disabled={busy}>
          {Object.entries(builder.styles).map(([key, title]) => <option value={key} key={key}>{title}</option>)}
        </select>
      </label>
      <label className="account-field">Сюжет и фон
        <textarea name="details" rows={3} maxLength={2000} disabled={busy} required />
      </label>
    </>}
    <label className="account-field">Сколько участников будет на открытке
      <select name="people" value={people} disabled={busy} onChange={change => {
        const count = Number(change.target.value);
        setPeople(count);
        setPhotoCount(Math.min(count, photoCount));
      }}>{Array.from({ length: builder.max_people }, (_, index) => <option key={index} value={index + 1}>{index + 1}</option>)}</select>
    </label>
    <label className="account-field">Возраст участников
      <select name="age" value={age} disabled={busy} onChange={change => setAge(change.target.value)}>
        <option value="adult_or_mixed">Взрослые или взрослые с детьми</option>
        <option value="children">Дети</option>
        <option value="teen">Подростки</option>
      </select>
    </label>
    <label className="account-field">Сколько фотографий вы загрузите
      <select value={photoCount} disabled={busy} onChange={change => setPhotoCount(Number(change.target.value))}>
        {Array.from({ length: Math.min(people, builder.max_photos) }, (_, index) => <option key={index} value={index + 1}>{index + 1}</option>)}
      </select>
    </label>
    {Array.from({ length: photoCount }, (_, index) => <label key={`${people}-${age}-${index}`} className="account-field">
      Кто на фото {index + 1}
      <select name="photo_kind" disabled={busy} required defaultValue="">
        <option value="">Выберите вариант</option>
        {allowedKinds.map(([key, title]) => <option key={key} value={key}>{title}</option>)}
      </select>
    </label>)}
  </>;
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

function Editing({ api, draft, item, setDraft, available, wishLimit, reloadRights, working }: {
  api: AccountApi; draft: Draft; setDraft: (value: Draft) => void; available: number; wishLimit: number; reloadRights: () => Promise<void>;
  working: boolean; item?: DraftPhoto;
}) {
  const [perms, setPerms] = useState<Confirmation[]>();
  const [wish, setWish] = useState("");
  const [saved, setSaved] = useState("");
  const [previewUrl, setPreviewUrl] = useState<string>();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [progress, setProgress] = useState(0);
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
    if (!approved || !photoReady) return;
    const controller = new AbortController();
    let url: string | undefined;
    api.editorPreview(draft.id, slot, controller.signal).then(blob => {
      if (!controller.signal.aborted) {
        url = URL.createObjectURL(blob);
        setPreviewUrl(url);
      }
    }, error => { if (!controller.signal.aborted) setError(message(error)); });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
      setPreviewUrl(undefined);
    };
  }, [api, approved, draft.id, slot, photoReady]);

  useEffect(() => {
    if (!main || !approved || !draft.wish_ready) return;
    let live = true;
    api.commerceGet<{ wish: string }>(photo + "/wish").then(data => {
      if (live) { setWish(data.wish); setSaved(data.wish); }
    }, error => { if (live) setError(message(error)); });
    return () => { live = false; };
  }, [api, main, approved, draft.wish_ready, photo]);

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
    const file = fileInput.current?.files?.[0];
    if (!file) return;
    void run("Загружаем фото…", async () => {
      const controller = new AbortController();
      upload.current = controller;
      setProgress(0);
      try {
        setDraft(await api.editorUpload<Draft>(draft.id, slot, file, controller.signal, setProgress));
      } finally {
        upload.current = null;
        if (fileInput.current) fileInput.current.value = "";
      }
    });
  }

  return <div className="account-stack">
    {error && <p role="alert" className="account-error">{error}</p>}
    {busy && <p role="status">{busy}</p>}
    {perms && <div className="account-consents" aria-label="Согласия для фотографии">
      {perms.map(item => <details key={item.permission} className="account-confirm account-consent">
        <summary>{labels[item.permission]} · <span>{item.allowed ? "подтверждено" :
          item.last_action === "decline" ? "отклонено" : item.last_action === "revoke" ? "отозвано" : "нужно решение"}</span></summary>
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
        <input type="file" accept="image/jpeg,image/png,image/webp" required ref={fileInput} disabled={!!busy} />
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
      {previewUrl && <figure className={"account-postcard-preview " + draft.theme}>
        <figcaption>Предварительный просмотр</figcaption>
        <img src={previewUrl} alt="Нормализованная фотография для открытки" />
        {saved && <p>{saved}</p>}
      </figure>}
      {canEdit && <>
        <button className="text-link" disabled={!!busy} onClick={() => run("Готовим замену…", async () => {
          setDraft(await api.commercePost<Draft>(route + "/photo-scope", { subject: "own_adult", previous_slot: slot }));
        })}>Заменить фото</button>
        {main && <form className="account-form" onSubmit={event => {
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
      {main && draft.photos.every(source => source.ready) &&
        (canEdit || draft.error === "insufficient_image_credits") && draft.wish_ready &&
        (saved || draft.blank_caption) && saved === wish &&
        <CheckoutReview api={api} route={route} available={available} product={draft.product} setDraft={setDraft} reloadRights={reloadRights} />}

    </>}
  </div>;
}

function CheckoutReview({ api, route, setDraft, reloadRights, available, product }: {
  api: AccountApi; route: string; setDraft: (draft: Draft) => void; reloadRights: () => Promise<void>; available: number; product: Product;
}) {
  const [review, setReview] = useState<Review>();
  const [busy, setBusy] = useState(false);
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
    setBusy(true); setError("");
    try { await action(); }
    catch (failure) { setError(message(failure)); }
    finally { setBusy(false); }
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
    <h3>Проверьте параметры перед запуском</h3>
    {error && <p role="alert" className="account-error">{error}</p>}
    {!review && !error && <p role="status">Проверяем доступные генерации…</p>}
    {review && <>
      {review.available > 0 && <>
        <p>Стоимость — 1 генерация. После списания останется {review.after_generation}.</p>
        <button className="button" disabled={busy} onClick={() => void start(false)}>{product === "vision_board" ? "Подтвердить и создать карту" : "Подтвердить и создать открытку"}</button>
      </>}
      {review.trial_available && !review.available && <button className="button" disabled={busy}
        onClick={() => void start(true)}>Создать бесплатно</button>}
      {!review.available && !checkout && <>
        <label className="account-field">Пакет генераций
          <select value={selectedOffer} disabled={busy || !review.sales_open || !review.terms_accepted} onChange={event => {
            setOffer(event.target.value); command.current = crypto.randomUUID();
          }}>{review.offers.map(item => <option key={item.code} value={item.code}>
            {item.credits} ген. · {rubles.format(item.amount_kopecks / 100)}
          </option>)}</select>
        </label>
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
        })}>Оформить пакет</button> : <p>Оформление пакетов сейчас недоступно.</p>}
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
