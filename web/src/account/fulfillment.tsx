import { useCallback, useEffect, useRef, useState } from "react";
import type { AccountApi, Action, DocumentDetail, Permission } from "./api.ts";
import { errorMessage } from "./api.ts";
import { ProdamusLink, Status, WorkList } from "./panels.tsx";
import type { PaymentLink } from "./panels.tsx";
import { DataQuery } from "./query.tsx";

export type FulfillmentOrder = {
  id: string;
  product: string;
  offer: string;
  subject: string;
  theme: string;
  stage: "draft" | "processing" | "manual" | "ready" | "expired";
  submitted: boolean;
  studio_review: boolean;
  ded_review: boolean;
  amount_kopecks: number | null;
  quote_revision: string | null;
  quantity: number;
  photo_limit: number;
  required_photos: number;
  photos: number[];
  slots: { slot: number; state: keyof typeof slotLabels; work: string | null }[];
  checkout: (PaymentLink & { id: string; simulator: string | null }) | null;
};

type Offer = { product: string; code: string; title: string; quantity: number; amount_kopecks: number | null;
  themes?: Record<string, string> };
type Catalog = { offers: Offer[]; themes: Record<string, Record<string, string>>; photo_subjects: Record<string, string[]> };
type Confirmation = {
  permission: Permission; allowed: boolean; document: DocumentDetail | null; withdrawal_document: DocumentDetail | null;
};
type Child = { name: string; age: number; facts: string; gender?: string; wish?: string };
type Brief = { note: string; caption: string; children: Child[]; ded_achievement?: string;
  ded_quality?: string; ded_task?: string; ded_common?: string };
type DedTake = { revision: number; state: string; checksum: string | null; duration: number | null };
type DedReview = { script: string | null; max_seconds: number; takes: DedTake[]; can_revise: boolean; can_approve: boolean };
type OperatorOrder = FulfillmentOrder & { details: Brief | null };
type Queue = { id: string; product: string; stage: string; held: number };

const root = "/fulfillment";
const prices = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB" });
export const productLabels: Record<string, string> = {
  photosession: "Нейрофотосессия", animation: "Оживление фотографий",
  mother: "Мульт-открытка ко Дню матери", mother_bday: "Мульт-открытка ко дню рождения мамы",
  cartoon_short: "Мульт-открытка", cartoon_long: "Мульт-поздравление",
  ded_single: "Дед Мороз для одного ребёнка", ded_family: "Дед Мороз для семьи",
  multstudio: "Мультстудия", custom_order: "Индивидуальный заказ",
};
const stageLabels: Record<FulfillmentOrder["stage"], string> = {
  draft: "Черновик", processing: "В работе", manual: "Передано оператору", ready: "Готово", expired: "Срок черновика истёк",
};
const slotLabels = {
  queued: "В очереди", submitting: "Началась обработка", polling: "Проверяем результат",
  held: "Требуется сверка", failed: "Ошибка обработки", manual: "У оператора", ready: "Готово",
};
const permissionLabels: Partial<Record<Permission, string>> = {
  photo_processing: "Обработка фотографий", third_party_photo_authorization: "Разрешение другого человека",
  child_data_representative_confirmation: "Подтверждение полномочий законного представителя",
};
const photoSubjects: Record<string, string> = {
  adult: "Я, совершеннолетний", third_party: "Другой взрослый", child: "Ребёнок, которого я представляю",
  group_adults: "Несколько взрослых", group_children: "На групповом фото есть дети", none: "Я оформляю заказ без фото",
};
const newChild = (): Child => ({ name: "", age: 0, facts: "" });
const emptyBrief = (): Brief => ({ note: "", caption: "", children: [] });
const formatPrice = (value: number | null) => value === null ? "По согласованию" : prices.format(value / 100);
const assisted = (product: string) => product === "custom_order" || product === "multstudio";

function useRequest() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [progress, setProgress] = useState<number>();
  const current = useRef<AbortController>(null);
  useEffect(() => () => current.current?.abort(), []);
  async function run(action: (controller: AbortController) => Promise<void>) {
    const controller = new AbortController();
    current.current?.abort();
    current.current = controller;
    setError(""); setProgress(undefined); setBusy(true);
    try { await action(controller); }
    catch (failure) { if (!controller.signal.aborted) setError(errorMessage(failure)); }
    finally { if (!controller.signal.aborted) setBusy(false); }
  }
  return { busy, error, progress, setProgress, run };
}

function DraftConfiguration({ api, catalog, onDraft, run, busy }: {
  api: AccountApi; catalog: Catalog; onDraft: (order: FulfillmentOrder) => void;
  run: ReturnType<typeof useRequest>["run"]; busy: boolean;
}) {
  const first = catalog.offers[0];
  const [product, selectProduct] = useState(first?.product ?? "");
  const [offer, selectOffer] = useState(first?.code ?? "");
  const [theme, selectTheme] = useState("");
  const [second, selectSecond] = useState("");
  const [subject, selectSubject] = useState("adult");
  const command = useRef(crypto.randomUUID());
  const family = product.startsWith("ded_");
  const offers = catalog.offers.filter(item => item.product === product);
  const selected = offers.find(item => item.code === offer);
  const themes = Object.entries(selected?.themes ?? catalog.themes[product] ?? {});
  const primary = theme || themes[0]?.[0];
  const premium = product === "photosession" && selected?.quantity === 7;
  const firstGroup = catalog.photo_subjects?.[primary];
  const secondGroup = premium ? catalog.photo_subjects?.[second] : undefined;
  const group = firstGroup && secondGroup ? firstGroup.filter(value => secondGroup.includes(value)) : firstGroup ?? secondGroup;
  const subjectChoices = group ?? ["adult", "third_party", "child", ...(assisted(product) ? ["none"] : [])];
  const configuredSubject = subjectChoices.includes(subject) ? subject : subjectChoices[0];
  const products = [...new Set(catalog.offers.map(item => item.product))];
  function change(action: () => void) {
    command.current = crypto.randomUUID();
    action();
  }
  return <form className="account-form" onSubmit={event => {
    event.preventDefault();
    void run(async () => onDraft(await api.commercePost<FulfillmentOrder>(root, {
      idempotency_key: command.current, product, offer, theme: primary, second_theme: premium ? second : "",
      subject: family || primary === "theme_bday_kid" ? "child" : configuredSubject,
    })));
  }}>
    <label className="account-field">Услуга<select value={product} onChange={event => change(() => {
      const replacement = event.target.value;
      selectProduct(replacement); selectOffer(catalog.offers.find(item => item.product === replacement)?.code ?? "");
      selectTheme(""); selectSecond(""); selectSubject(assisted(replacement) ? "none" : "adult");
    })}>{products.map(item => <option key={item} value={item}>{productLabels[item]}</option>)}</select></label>
    <label className="account-field">Тариф<select value={offer} onChange={event => change(() => {
      selectOffer(event.target.value); selectTheme(""); selectSecond("");
    })}>
      {offers.map(item => <option key={item.code} value={item.code}>{item.title} · {formatPrice(item.amount_kopecks)}</option>)}
    </select></label>
    {themes.length > 1 && <label className="account-field">Стиль или сюжет<select value={primary} onChange={event => change(() => {
      selectTheme(event.target.value); selectSecond("");
    })}>{themes.map(([id,label]) => <option key={id} value={id}>{label}</option>)}</select></label>}
    {premium && <label className="account-field">Второй образ<select required value={second}
      onChange={event => change(() => selectSecond(event.target.value))}>
      <option value="">Выберите образ</option>{themes.filter(([id]) => id !== primary)
        .map(([id,label]) => <option key={id} value={id}>{label}</option>)}
    </select></label>}
    {!family && primary !== "theme_bday_kid" && <label className="account-field">Кто на фото
      <select value={configuredSubject} onChange={event => change(() => selectSubject(event.target.value))}>
        {subjectChoices.map(value => <option key={value} value={value}>{photoSubjects[value]}</option>)}
      </select>
    </label>}
    <button className="button" disabled={busy || !selected || (premium && !second)}>Сохранить заказ</button>
  </form>;
}

function Confirmations({ api, order, beforeUpload, items, setItems, request }: {
  api: AccountApi; order: FulfillmentOrder; beforeUpload: boolean; items: Confirmation[];
  setItems: (items: Confirmation[]) => void; request: ReturnType<typeof useRequest>;
}) {
  const path = root + "/" + order.id + "/permissions";
  function act(item: Confirmation, action: Action, document: DocumentDetail) {
    void request.run(async () => {
      const challenge = await api.commercePost<{ challenge: string }>(path + "/challenge", {
        permission: item.permission, action, document: { id: document.id, version: document.version, sha256: document.sha256 },
      });
      const result = await api.commercePost<{ items: Confirmation[] }>(path + (action === "revoke" ? "/withdraw" : "/decision"), {
        challenge: challenge.challenge,
      });
      setItems(result.items);
    });
  }
  return <>{items.map(item => {
    const doc = item.allowed ? item.withdrawal_document : item.document;
    if (!doc || (!item.allowed && !beforeUpload)) return null;
    return <details key={item.permission} className="account-order">
      <summary>{permissionLabels[item.permission]} · {item.allowed ? "Подтверждено" : "Открыть документ"}</summary>
      <p>{doc.text}</p>
      <button type="button" className="button secondary" disabled={request.busy} onClick={() =>
        act(item, item.allowed ? "revoke" : item.permission === "photo_processing" ? "grant" : "attest", doc)}>
        {item.allowed ? "Отозвать" : "Подтверждаю"}
      </button>
    </details>;
  })}</>;
}

function ChildFields({ title, children, onChange, family, exact = false }: {
  title: string; children: Child[]; onChange: (children: Child[]) => void; family: boolean; exact?: boolean;
}) {
  function update(index: number, patch: Partial<Child>) {
    onChange(children.map((child, at) => at === index ? { ...child, ...patch } : child));
  }
  return <fieldset className="account-stack"><legend>{title}</legend>
    {children.map((child, index) => <div key={index} className="account-stack">
      <label className="account-field">Имя ребёнка {family ? index+1 : ""}<input required maxLength={exact && family ? 24 : 64} value={child.name}
        onChange={event => update(index, { name: event.target.value })} /></label>
      <label className="account-field">Возраст<input type="number" min={0} max={17} required value={child.age}
        onChange={event => update(index, { age: event.target.valueAsNumber })} /></label>
      {exact && family && <label className="account-field">Обращение
        <select required value={child.gender ?? ""} onChange={event => update(index, { gender: event.target.value })}>
          <option value="">Выберите вариант</option><option value="мальчик">Мальчик</option>
          <option value="девочка">Девочка</option>
        </select>
      </label>}
      <label className="account-field">Чем увлекается ребёнок<textarea required={exact} maxLength={exact && family ? (children.length < 4 ? 45 : 28) : 280} value={child.facts}
        onChange={event => update(index, { facts: event.target.value })} /></label>
      {exact && family && <label className="account-field">Пожелание ребёнку
        <input required maxLength={children.length < 4 ? 45 : 28} value={child.wish ?? ""}
          onChange={event => update(index, { wish: event.target.value })} />
      </label>}
    </div>)}
    {family && children.length < 6 && <button type="button" className="button secondary"
      onClick={() => onChange([...children,newChild()])}>Добавить ребёнка</button>}
    {family && children.length > 2 && <button type="button" className="text-link"
      onClick={() => onChange(children.slice(0,-1))}>Убрать последнего ребёнка</button>}
  </fieldset>;
}

function DedFields({ brief, family, onChange }: { brief: Brief; family: boolean; onChange: (brief: Brief) => void }) {
  const children = brief.children.length ? brief.children : family ? [newChild(), newChild()] : [newChild()];
  return <>
    <ChildFields title="Данные для поздравления" family={family} exact children={children}
      onChange={values => onChange({ ...brief, children: values })} />
    {family ? <label className="account-field">Что дети делают вместе
      <input required maxLength={children.length < 4 ? 45 : 30} value={brief.ded_common ?? ""}
        onChange={event => onChange({ ...brief, ded_common: event.target.value })} />
    </label> : <>
      <label className="account-field">Чему ребёнок научился
        <input required maxLength={300} value={brief.ded_achievement ?? ""}
          onChange={event => onChange({ ...brief, ded_achievement: event.target.value })} />
      </label>
      <label className="account-field">Какое качество отметить
        <input required maxLength={300} value={brief.ded_quality ?? ""}
          onChange={event => onChange({ ...brief, ded_quality: event.target.value })} />
      </label>
      <label className="account-field">Какое задание дать в новом году
        <input required maxLength={300} value={brief.ded_task ?? ""}
          onChange={event => onChange({ ...brief, ded_task: event.target.value })} />
      </label>
    </>}
  </>;
}

function DedVoiceReview({ api, order, request }: { api: AccountApi; order: FulfillmentOrder; request: ReturnType<typeof useRequest> }) {
  const path = `${root}/${order.id}/ded-review`;
  const family = order.product === "ded_family";
  const [data, setData] = useState<DedReview>();
  const [edit, setEdit] = useState(false);
  const [brief, setBrief] = useState<Brief>(emptyBrief);
  useEffect(() => {
    let active = true;
    const refresh = () => api.commerceGet<DedReview>(path).then(value => { if (active) setData(value); }, () => {});
    void refresh();
    const timer = order.stage === "processing" ? window.setInterval(() => { if (!document.hidden) void refresh(); }, 3000) : undefined;
    return () => { active = false; window.clearInterval(timer); };
  }, [api, path, order.stage]);
  if (!data) return null;
  return <section className="account-stack">
    {data.script && <details open className="account-confirm"><summary>Текст поздравления</summary><p>{data.script}</p></details>}
    {data.takes.length > 0 && <h3>Озвучка Деда Мороза</h3>}
    {data.takes.map(take => <div key={take.revision} className="account-order">
      <p>Вариант {take.revision}{take.duration !== null ? ` · ${take.duration.toLocaleString("ru-RU", { maximumFractionDigits: 2 })} с` : ""}</p>
      {take.checksum && take.state !== "archived" && take.state !== "published" &&
        <audio controls preload="none" src={`/api/v1/commerce${path}/${take.revision}/audio`} />}
      {take.duration !== null && take.duration > data.max_seconds &&
        <p>Лимит озвучки {data.max_seconds} с. Сократите данные или выберите другой вариант.</p>}
      {take.state === "held" && <p>Результат уточняет поддержка.</p>}
      {take.state === "speech_rejected" && <p>Сервис отклонил запрос озвучки. Доступную попытку можно использовать после изменения текста.</p>}
      {["speech_queued", "speech_submitting"].includes(take.state) && <p>Готовим озвучку.</p>}
      {take.state.startsWith("video_") && take.state !== "video_failed" && <p>Вариант подтверждён для видео.</p>}
      {data.can_approve && take.state === "speech_ready" && take.checksum && take.duration !== null &&
        take.duration <= data.max_seconds && <button className="button" disabled={request.busy} type="button"
        onClick={() => void request.run(async () => setData(await api.commercePost<DedReview>(
          `${path}/${take.revision}/approve`, { checksum: take.checksum })))}>Оставить эту озвучку и создать видео</button>}
    </div>)}
    {data.can_revise && !edit && <button className="text-link" type="button" onClick={() => setEdit(true)}>
      Изменить данные и подготовить второй вариант</button>}
    {data.can_revise && edit && <form className="account-form" onSubmit={event => {
      event.preventDefault();
      void request.run(async () => {
        setData(await api.commercePost<DedReview>(`${path}/1/revise`, brief)); setEdit(false);
      });
    }}>
      <DedFields brief={brief} family={family} onChange={setBrief} />
      <button className="button secondary" disabled={request.busy}>Подготовить озвучку без доплаты</button>
    </form>}
  </section>;
}

export function MediaServices({ api, initial, working = false }: { api: AccountApi; initial?: FulfillmentOrder; working?: boolean }) {
  const [order, setOrder] = useState(initial);
  const [brief, setBrief] = useState<Brief>(emptyBrief);
  const [items, setItems] = useState<Confirmation[]>([]);
  const request = useRequest();
  const catalog = useCallback(() => api.commerceGet<Catalog>(root), [api]);
  const path = order ? root + "/" + order.id : "";
  const identifier = order?.id;
  const stage = order?.stage;
  useEffect(() => {
    if (!identifier) return;
    let active = true;
    api.commerceGet<{ items: Confirmation[] }>(root + "/" + identifier + "/permissions").then(
      result => { if (active) setItems(result.items); }, () => { if (active) setItems([]); });
    return () => { active = false; };
  }, [api, identifier]);
  useEffect(() => {
    if (!path || (stage !== "processing" && stage !== "manual")) return;
    let active = true;
    const wait = window.setInterval(() => {
      if (!document.hidden) void api.commerceGet<FulfillmentOrder>(path).then(value => {
        if (active) setOrder(value);
      }, () => {});
    }, 2500);
    return () => { active = false; window.clearInterval(wait); };
  }, [api, path, stage]);
  function setDraft(draft: FulfillmentOrder) {
    setItems([]);
    setBrief({ ...emptyBrief(), children: draft.product === "ded_family" ? [newChild(),newChild()] :
      draft.product === "ded_single" ? [newChild()] : [] });
    setOrder(draft);
    history.replaceState(null, "", (working ? "/account?fulfillment=" : "/account?test=postcard&fulfillment=") + encodeURIComponent(draft.id));
  }
  const editable = order?.stage === "draft" && !order.checkout && !order.submitted;
  const photosAllowed = order?.subject !== "none" && items.length > 0 && items.every(item => item.allowed);
  const offspring = order?.product.startsWith("ded_") ? (brief.children.length ? brief.children :
    order.product === "ded_family" ? [newChild(),newChild()] : [newChild()]) : [];
  const checkout = order?.checkout;
  const paid = checkout?.state === "paid";
  const continuing = order?.product === "animation" && paid && order.stage === "processing";
  return <section className="account-card account-stack">
    <h2>{order ? productLabels[order.product] : "Фотосессии, видео и индивидуальные заказы"}</h2>
    {request.error && <p role="alert" className="account-error">{request.error}</p>}
    {request.progress !== undefined && request.busy && <progress aria-label="Загрузка" max={100} value={request.progress} />}
    {!order ? <DataQuery load={catalog}>{data => <DraftConfiguration api={api} catalog={data} onDraft={setDraft}
      run={request.run} busy={request.busy} />}</DataQuery> : <>
      <p><Status>{stageLabels[order.stage]}</Status>{" "}{formatPrice(order.amount_kopecks)}</p>
      <Confirmations api={api} order={order} beforeUpload={!!editable} items={items} setItems={setItems} request={request} />
      {(editable || continuing) && photosAllowed && <div className="account-stack">
        <p>Загружено фото — {order.photos.length}. Обязательно для начала — {order.required_photos}.</p>
        {Array.from({ length: order.photo_limit }, (_, index) => index+1)
          .filter(slot => !order.photos.includes(slot)).map(slot => <label key={slot} className="account-field">Фото {slot}
            <input type="file" accept="image/png,image/jpeg,image/webp" disabled={request.busy} onChange={event => {
              const file = event.target.files?.[0];
              if (file) void request.run(async controller => setOrder(await api.fulfillmentUpload<FulfillmentOrder>(
                order.id, slot, file, controller.signal, request.setProgress)));
            }} />
          </label>)}
      </div>}
      {editable && <form className="account-form" onSubmit={event => {
        event.preventDefault();
        void request.run(async () => setOrder(await api.commercePost<FulfillmentOrder>(path + "/submit", { ...brief, children: offspring })));
      }}>
        <a className="text-link" href="/account/privacy">Условия заказа и обработка данных</a>
        {order.ded_review && photosAllowed && <DedFields brief={brief} family={order.product === "ded_family"} onChange={setBrief} />}
        {!order.ded_review && offspring.length > 0 && photosAllowed && <ChildFields title="Данные для поздравления" children={offspring}
          family={order.product === "ded_family"} onChange={children => setBrief({ ...brief, children })} />}
        {!order.ded_review && <label className="account-field">{assisted(order.product) ? "Опишите задачу" : "Пожелания к заказу"}
          <textarea maxLength={1600} required={assisted(order.product)} value={brief.note}
            onChange={event => setBrief({ ...brief, note: event.target.value })} /></label>}
        {!order.ded_review && (order.product.startsWith("cartoon") || order.product.startsWith("mother") || offspring.length > 0) &&
          <label className="account-field">Текст поздравления
            <textarea maxLength={260} value={brief.caption} onChange={event => setBrief({ ...brief, caption: event.target.value })} />
          </label>}
        <button className="button" disabled={request.busy || order.photos.length < order.required_photos}>Отправить заказ</button>
      </form>}
      {order.ded_review && order.submitted && order.stage !== "ready" && <DedVoiceReview api={api} order={order} request={request} />}
      {order.stage === "draft" && order.submitted && !checkout && order.amount_kopecks === null &&
        <p>Оператору передана задача. Здесь появится стоимость.</p>}
      {order.stage === "draft" && order.submitted && !checkout && order.amount_kopecks !== null &&
        <button className="button" disabled={request.busy} onClick={() => void request.run(async () => setOrder(
          await api.commercePost<FulfillmentOrder>(path + "/checkout", {
            idempotency_key: crypto.randomUUID(), quote_revision: order.quote_revision,
          })))}>Выставить счёт</button>}
      {checkout && <>
        <p>{paid ? "Оплата подтверждена" : checkout.state === "link_unknown" ? "Ссылка требует сверки" : "Ожидаем подтверждение оплаты"}</p>
        <ProdamusLink checkout={checkout} />
        {checkout.state === "pending" && checkout.payment_flow === "prodamus_mock" && checkout.simulator &&
          <button className="button secondary" disabled={request.busy} onClick={() => void request.run(async () => {
            await api.fixturePayment(checkout.id, checkout.simulator!, "approve");
            setOrder(await api.commerceGet<FulfillmentOrder>(path));
          })}>Подтвердить TEST-оплату</button>}
      </>}
      {paid && (order.stage === "draft" || (continuing && order.photos.some(slot => !order.slots.some(item => item.slot === slot)))) &&
        <button className="button" disabled={request.busy}
        onClick={() => void request.run(async () => setOrder(await api.commercePost<FulfillmentOrder>(path + "/start", {})))}>
        {order.ded_review ? "Подтвердить текст и запросить озвучку" : "Начать выполнение"}</button>}
      {order.slots.length > 0 && <ul aria-label="Готовность результатов">{order.slots.map(slot => <li key={slot.slot}>
        {slot.slot} из {order.quantity} · {slotLabels[slot.state]}
        {slot.state === "failed" && <button className="text-link" type="button" disabled={request.busy} onClick={() =>
          void request.run(async () => setOrder(await api.commercePost<FulfillmentOrder>(path + "/retry/" + slot.slot, {})))}>
          Повторить без оплаты</button>}
      </li>)}</ul>}
      {order.slots.some(slot => slot.work) && <FulfillmentWorks api={api} order={order} />}
      {order.studio_review && (order.stage === "manual" || order.stage === "ready") && <StudioReviews api={api} order={order} />}
      <div className="account-actions">
        <button className="text-link" disabled={request.busy} onClick={() => void request.run(async () => setOrder(
          await api.commerceGet<FulfillmentOrder>(path)))}>Обновить статус</button>
        <button className="text-link" disabled={request.busy} onClick={() => {
          setOrder(undefined); setItems([]); setBrief(emptyBrief());
          history.replaceState(null, "", working ? "/account?fulfillment=new" : "/account?test=postcard&fulfillment=new");
        }}>Новый заказ</button>
      </div>
    </>}
  </section>;
}

function FulfillmentWorks({ api, order }: { api: AccountApi; order: FulfillmentOrder }) {
  const load = useCallback(() => Promise.all(order.slots.filter(slot => slot.work).map(slot => api.work(slot.work!))), [api, order]);
  return <DataQuery load={load}>{items => <>
    {order.product === "photosession" && items.length === order.quantity && items.every(item => item.content_available) &&
      <a className="button secondary" href={`/api/v1/commerce/fulfillment/${encodeURIComponent(order.id)}/photos.zip`} download>
        Скачать все кадры (ZIP)</a>}
    <WorkList api={api} works={items} />
  </>}</DataQuery>;
}

export function OperatorFulfillment({ api }: { api: AccountApi }) {
  const [queue, setQueue] = useState<Queue[]>();
  const [order, setOrder] = useState<OperatorOrder>();
  const [amount, setAmount] = useState("");
  const request = useRequest();
  return <section className="account-card account-stack">
    <h2>Очередь исполнения</h2>
    {request.error && <p role="alert" className="account-error">{request.error}</p>}
    {request.busy && request.progress !== undefined && <progress aria-label="Загрузка результата" value={request.progress} max={100} />}
    <button className="button secondary" disabled={request.busy} onClick={() => void request.run(async () => {
      setQueue((await api.fulfillmentAdminGet<{ items: Queue[] }>()).items); setOrder(undefined);
    })}>Загрузить очередь заказов</button>
    {queue?.length === 0 && <p>Открытых ручных заказов нет.</p>}
    {queue?.map(item => <button key={item.id} className="text-link" disabled={request.busy} onClick={() => void request.run(async () => {
      setOrder(await api.fulfillmentAdminGet<OperatorOrder>(item.id)); setAmount("");
    })}>{productLabels[item.product]} · {item.id.slice(0,8)}{item.held ? " · требуется сверка" : ""}</button>)}
    {order && <>
      <h3>{productLabels[order.product]}</h3>
      <p>{stageLabels[order.stage]} · {formatPrice(order.amount_kopecks)}</p>
      {order.studio_review && (order.stage === "manual" || order.stage === "ready") &&
        <StudioReviews api={api} order={order} operator onPublished={setOrder} />}
      {order.details?.note && <p>{order.details.note}</p>}
      {order.details?.caption && <p>{order.details.caption}</p>}
      {(order.stage === "manual" || order.stage === "draft" || order.slots.some(slot => slot.state === "held")) &&
        order.photos.map(slot => <a key={slot} className="text-link" download
          href={`/api/v1/admin/fulfillment/${encodeURIComponent(order.id)}/photo/${slot}`}>Скачать исходное фото {slot}</a>)}
      {order.stage === "draft" && assisted(order.product) && !order.checkout && <form className="account-form" onSubmit={event => {
        event.preventDefault();
        void request.run(async () => setOrder(await api.fulfillmentQuote<OperatorOrder>(order.id, Math.round(Number(amount)*100))));
      }}>
        <label className="account-field">Стоимость, ₽<input type="number" min={1} max={1000000} step="0.01"
          required value={amount} onChange={event => setAmount(event.target.value)} /></label>
        <button className="button" disabled={request.busy}>Согласовать стоимость</button>
      </form>}
      {order.slots.filter(slot => slot.state === "manual" || slot.state === "held").map(slot => <label key={slot.slot}
        className="account-field">Выдать результат {slot.slot}
        <input type="file" accept={["custom_order","photosession"].includes(order.product) ? "image/webp" : "video/mp4"}
          disabled={request.busy} onChange={event => {
            const file = event.target.files?.[0];
            if (file) void request.run(async controller => setOrder(await api.operatorResult<OperatorOrder>(
              order.id, slot.slot, file, controller.signal, request.setProgress)));
          }} />
      </label>)}
    </>}
  </section>;
}

const studioSteps = {
  script: "Сценарий", characters: "Персонажи", scenes: "Сцены",
  preview: "Промежуточный результат", final: "Итоговая версия",
} as const;
type StudioStage = keyof typeof studioSteps;
type StudioScene = { title?: string; visual?: string; camera_direction?: string;
  duration?: number; characters?: string[]; dialogue?: { character_id: string; text: string }[] };
type Review = {
  stage: StudioStage; revision: number; digest: string;
  body: { description?: string; scenes?: StudioScene[]; checksum?: string; video?: boolean } | null;
  decision: "approve" | "changes" | null;
  video_ready: boolean;
};
type ReviewList = { items: Review[] };
type SceneFields = { title: string; visual: string; camera: string; speaker: string; speech: string };
const emptyScene = (): SceneFields => ({ title: "", visual: "", camera: "", speaker: "", speech: "" });

function sceneDraft(scene: StudioScene): SceneFields {
  const rep = scene.dialogue?.[0];
  return { title: scene.title ?? "", visual: scene.visual ?? "", camera: scene.camera_direction ?? "",
    speaker: rep?.character_id ?? "", speech: rep?.text ?? "" };
}

function scenePayload(scene: SceneFields): StudioScene {
  const speaker = scene.speaker.trim(), speech = scene.speech.trim(), camera = scene.camera.trim();
  return { title: scene.title.trim(), visual: scene.visual.trim(), ...(camera && { camera_direction: camera }),
    ...(speaker && speech && { characters: [speaker], dialogue: [{ character_id: speaker, text: speech }] }) };
}

function StudioReviews({ api, order, operator = false, onPublished }: {
  api: AccountApi; order: FulfillmentOrder; operator?: boolean; onPublished?: (order: OperatorOrder) => void;
}) {
  const request = useRequest();
  const [items, setItems] = useState<Review[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [proposal, setProposal] = useState("");
  const [video, selectVideo] = useState<File>();
  const [scenes, setScenes] = useState<SceneFields[]>([emptyScene()]);
  const [sceneError, setSceneError] = useState("");
  const [loadError, setLoadError] = useState("");
  const latest = new Map(items.map(item => [item.stage, item]));
  const activeStage = (Object.keys(studioSteps) as StudioStage[]).find(stage => latest.get(stage)?.decision !== "approve");
  const pending = activeStage && latest.get(activeStage);
  useEffect(() => {
    let active = true;
    setLoadError("");
    api.studioGet<ReviewList>(order.id, operator).then(result => {
      if (active) { setItems(result.items); setLoaded(true); }
    }).catch(error => { if (active) setLoadError(errorMessage(error)); });
    return () => { active = false; };
  }, [api, order.id, order.stage, operator]);
  function received(result: ReviewList) {
    setItems(result.items);
    setLoaded(true);
    setLoadError("");
  }
  function updateScene(index: number, field: keyof SceneFields, value: string) {
    setSceneError("");
    setScenes(previous => previous.map((scene, position) => position === index ? { ...scene, [field]: value } : scene));
  }

  return <section className="account-card account-stack">
    <h3>Согласование Мультстудии</h3>
    {(request.error || loadError) && <p role="alert" className="account-error">{request.error || loadError}</p>}
    <button className="text-link" type="button" disabled={request.busy} onClick={() =>
      void request.run(async () => received(await api.studioGet<ReviewList>(order.id, operator)))}>Обновить версии</button>
    {loaded && items.length === 0 && <p>Оператор ещё не предложил первую версию.</p>}
    {items.map(item => <article key={item.stage + "-" + item.revision}>
      <h4>{studioSteps[item.stage]} · версия {item.revision}</h4>
      {item.body?.description && <p>{item.body.description}</p>}
      {item.body?.scenes && <ol>{item.body.scenes.map((scene, index) => <li key={index}>
        <h5>{scene.title}{scene.duration ? ` · ${scene.duration} с` : ""}</h5><p>{scene.visual}</p>
        {scene.camera_direction && <p>Ракурс — {scene.camera_direction}</p>}
        {scene.dialogue?.map((line, at) => <p key={at}><strong>{line.character_id}</strong> — {line.text}</p>)}
      </li>)}</ol>}
      {!operator && item.video_ready && <video className="studio-review-video" controls playsInline preload="metadata" aria-label={`${studioSteps[item.stage]} · версия ${item.revision}`}
        src={`/api/v1/commerce/fulfillment/${encodeURIComponent(order.id)}/studio-video/${item.stage}/${item.revision}`} />}
      {operator && item === pending && item.body?.checksum && !item.video_ready && item.decision === null &&
        (item.stage === "preview" || item.stage === "final" && item.body.video) && <label className="account-field">Загрузить исходный MP4 редакции
          <input type="file" accept="video/mp4" disabled={request.busy} onChange={event => {
            const file = event.target.files?.[0], stage = item.stage;
            if (file && (stage === "preview" || stage === "final")) void request.run(async controller => received(
              await api.studioVideoUpload<ReviewList>(order.id, stage, item.revision, file, controller.signal, request.setProgress)));
          }} /></label>}
      {operator && item.stage === "final" && item.video_ready && item.decision === "approve" &&
        <button className="button" type="button" disabled={request.busy} onClick={() => void request.run(async () =>
          onPublished?.(await api.studioPublish<OperatorOrder>(order.id, item.revision)))}>Выдать согласованное видео</button>}
      {item.decision && <Status>{item.decision === "approve" ? "Согласовано" : "Запрошены правки"}</Status>}
      {!operator && order.stage === "manual" && item === pending && item.decision === null && <div className="account-actions">
        {(["approve", "changes"] as const).map(action => <button key={action} type="button" className="button secondary"
          disabled={request.busy || action === "approve" && Boolean(item.body?.checksum) && (item.stage === "preview" || item.body?.video === true) && !item.video_ready}
          onClick={() => void request.run(async () => received(await api.studioPost<ReviewList>(order.id, false, {
            stage: item.stage, revision: item.revision, digest: item.digest, action,
          })))}>{action === "approve" ? "Согласовать" : "Запросить правки"}</button>)}
      </div>}
    </article>)}
    {loaded && operator && order.stage === "manual" && activeStage && (!pending || pending.decision === "changes") &&
      <label className="account-field">Импортировать этап из Мультстудии MAX
        <input type="file" accept=".json,application/json" disabled={request.busy} onChange={event => {
          const input = event.currentTarget;
          const file = input.files?.[0];
          input.value = "";
          if (!file) return;
          void request.run(async () => {
            if (file.size > 25_000) { setSceneError("Файл согласования больше 25 КБ."); return; }
            try {
              const manifest = JSON.parse(await file.text());
              if (!manifest || manifest.stage !== activeStage) {
                setSceneError("Выберите экспорт для текущего этапа согласования."); return;
              }
              received(await api.studioImport<ReviewList>(order.id, manifest));
              setSceneError("");
            } catch (error) {
              if (error instanceof SyntaxError) setSceneError("Файл согласования не читается. Проверьте формат JSON.");
              else throw error;
            }
          });
        }} />
      </label>}
    {loaded && operator && order.stage === "manual" && activeStage && (!pending || pending.decision === "changes") &&
      <form className="account-form" onSubmit={event => {
        event.preventDefault();
        if (activeStage === "scenes" && scenes.some(scene => !scene.title.trim() || !scene.visual.trim()
            || Boolean(scene.speaker.trim()) !== Boolean(scene.speech.trim()))) {
          setSceneError("У каждой сцены должны быть название и описание. Для говорящей сцены заполните персонажа и реплику.");
          return;
        }
        void request.run(async controller => {
          const videoStage = activeStage === "preview" || activeStage === "final" ? activeStage : undefined;
          if (videoStage && (!video || video.size > 32 * 1024 ** 2)) {
            setSceneError("Выберите MP4 размером до 32 МБ.");
            return;
          }
          const checksum = videoStage && video ? Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", await video.arrayBuffer())),
            value => value.toString(16).padStart(2, "0")).join("") : undefined;
          const content = activeStage === "scenes" ? { scenes: scenes.map(scenePayload) }
            : { description: proposal, ...(checksum && { checksum }), ...(activeStage === "final" && { video: true }) };
          const versions = await api.studioPost<ReviewList>(order.id, true, { stage: activeStage, content });
          received(versions);
          if (videoStage && video) {
            const current = versions.items.filter(item => item.stage === videoStage).at(-1);
            if (current) received(await api.studioVideoUpload<ReviewList>(order.id, videoStage, current.revision,
              video, controller.signal, request.setProgress));
          }
          setProposal(""); selectVideo(undefined); setSceneError("");
          setScenes([emptyScene()]);
        });
      }}>
        {activeStage === "scenes" ? <div className="account-stack">
          <p>Сцена длится 5 секунд. В одной сцене можно указать реплику одного персонажа.</p>
          {pending?.body?.scenes && <button className="text-link" type="button" disabled={request.busy}
            onClick={() => { setSceneError(""); setScenes(pending.body!.scenes!.map(sceneDraft)); }}>Загрузить предыдущую редакцию</button>}
          {scenes.map((scene, index) => <fieldset className="account-card account-stack" key={index} disabled={request.busy}>
            <legend>Сцена {index + 1}</legend>
            <label className="account-field">Название сцены<input required maxLength={100} value={scene.title}
              onChange={event => updateScene(index, "title", event.target.value)} /></label>
            <label className="account-field">Что происходит<textarea required maxLength={400} value={scene.visual}
              onChange={event => updateScene(index, "visual", event.target.value)} /></label>
            <label className="account-field">Ракурс<input maxLength={150} value={scene.camera}
              onChange={event => updateScene(index, "camera", event.target.value)} /></label>
            <label className="account-field">Говорящий персонаж<input maxLength={80} value={scene.speaker}
              onChange={event => updateScene(index, "speaker", event.target.value)} /></label>
            <label className="account-field">Реплика<input maxLength={150} value={scene.speech}
              onChange={event => updateScene(index, "speech", event.target.value)} /></label>
            {scenes.length > 1 && <button className="text-link" type="button" onClick={() => {
              setSceneError(""); setScenes(previous => previous.filter((_, position) => index !== position));
            }}>Удалить сцену {index + 1}</button>}
          </fieldset>)}
          <button type="button" className="button secondary" disabled={request.busy || scenes.length >= 24}
            onClick={() => setScenes(previous => [...previous, emptyScene()])}>Добавить сцену</button>
          {sceneError && <p role="alert" className="account-error">{sceneError}</p>}
        </div> : <label className="account-field">{studioSteps[activeStage]}
          <textarea required maxLength={2800} value={proposal} onChange={event => setProposal(event.target.value)} />
        </label>}
        {(activeStage === "preview" || activeStage === "final") && <label className="account-field">Видео этой редакции
          <input required type="file" accept="video/mp4" onChange={event => { setSceneError(""); selectVideo(event.target.files?.[0]); }} />
        </label>}
        {activeStage !== "scenes" && sceneError && <p role="alert" className="account-error">{sceneError}</p>}
        <button className="button" disabled={request.busy}>Предложить редакцию</button>
      </form>}
  </section>;
}
