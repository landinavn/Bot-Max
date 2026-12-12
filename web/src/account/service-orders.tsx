import { useEffect, useRef, useState } from "react";
import { errorMessage } from "./api.ts";
import type { AccountApi } from "./api.ts";
import { Notice, ProdamusLink, Status, WorkList } from "./panels.tsx";
import type { PaymentLink } from "./panels.tsx";
import { DataQuery } from "./query.tsx";
import type { Work } from "./data.ts";

export type ServiceOrder = {
  id: string;
  product: string;
  stage: "review" | "checkout" | "queued" | "submitting" | "polling" | "held" | "ready" | "failed" | "expired";
  lyrics: string | null;
  source_ready: boolean;
  source_work: string | null;
  audio_reused: boolean;
  audio_work: string | null;
  work_id: string | null;
  available_until: number | null;
  checkout: (PaymentLink & { id: string; amount_kopecks: number; simulator: string | null }) | null;
};

type Offer = { product: string; code: string; amount_kopecks: number; name: string };
const path = "/services";
const prices = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB", maximumFractionDigits: 2 });
const captions: Record<ServiceOrder["stage"], string> = {
  review: "Подготовка текста", checkout: "Подтверждение заказа", queued: "В очереди", submitting: "Отправляем на обработку",
  polling: "Проверяем готовность", held: "Требуется сверка", ready: "Готово", failed: "Сервис подтвердил ошибку",
  expired: "Срок неоплаченного черновика истёк",
};

export function ServiceStudio({ api, initial, working = false }: { api: AccountApi; initial?: ServiceOrder; working?: boolean }) {
  const params = new URLSearchParams(location.search);
  const preferred = params.get("service");
  const source = params.get("work");
  const [offers, setOffers] = useState<Offer[]>([]);
  const [draft, setDraft] = useState<ServiceOrder>();
  const [product, setProduct] = useState(preferred === "musical_upsell" && source ? preferred : "song_short");
  const [details, setDetails] = useState("");
  const [occasion, setOccasion] = useState("");
  const [style, setStyle] = useState("");
  const [voice, setVoice] = useState("female");
  const [lyrics, setLyrics] = useState("");
  const [photo, setPhoto] = useState("");
  const [imageDraft, setImageDraft] = useState<string>();
  const [audio, setAudio] = useState("");
  const [songs, setSongs] = useState<Work[]>();
  const [nextSongPage, setNextSongPage] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const command = useRef(crypto.randomUUID());

  function update(value: ServiceOrder) {
    setDraft(value);
    if (value.lyrics) setLyrics(value.lyrics);
  }
  useEffect(() => {
    let mounted = true;
    api.commerceGet<{ offers: Offer[]; latest: ServiceOrder | null }>(path).then(value => {
      if (!mounted) return;
      setOffers(value.offers);
      if (initial) update(initial);
      else if (value.latest && (!preferred || value.latest.source_work === source)) update(value.latest);
    }, failure => { if (mounted) setError(errorMessage(failure)); });
    return () => { mounted = false; };
  }, [api, initial, preferred, source]);
  useEffect(() => {
    if (!draft || !["queued", "submitting", "polling"].includes(draft.stage)) return;
    const id = draft.id;
    let mounted = true;
    const timer = window.setInterval(() => {
      api.commerceGet<ServiceOrder>(path + "/" + id).then(value => {
        if (mounted) setDraft(value);
      }, failure => { if (mounted) setError(errorMessage(failure)); });
    }, 1400);
    return () => { mounted = false; window.clearInterval(timer); };
  }, [api, draft?.id, draft?.stage]);
  const route = path + "/" + draft?.id;
  async function run(action: () => Promise<void>) {
    setBusy(true); setError("");
    try { await action(); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }
  async function post(suffix: string, value: Record<string, unknown> = {}) {
    update(await api.commercePost<ServiceOrder>(route + suffix, value));
  }
  function loadSongs(cursor?: string) {
    return run(async () => {
      const page = await api.works(cursor, "songs");
      const available = page.items.filter(item => item.kind === "audio" && item.content_available);
      setSongs(previous => cursor ? [...(previous ?? []), ...available] : available);
      setNextSongPage(page.next_cursor ?? undefined);
    });
  }
  const offer = offers.find(item => item.product === product);
  const musical = draft?.product.startsWith("musical_");
  const direct = (draft?.product ?? product) === "musical_direct";
  const paid = draft?.checkout?.state === "paid";
  const canEdit = draft?.stage === "review" && (!direct || paid);
  return <section className="account-card account-stack">
    <h2>Песни и музыкальные открытки</h2>
    {!working && <Notice>Тестовый кабинет. Используйте синтетические данные.</Notice>}
    {error && <p role="alert" className="account-error">{error}</p>}
    {!draft && <form className="account-form" onSubmit={event => {
      event.preventDefault();
      if (offer) void run(async () => update(await api.commercePost<ServiceOrder>(path, {
        idempotency_key: command.current, product, offer: offer.code, voice, style,
        details: direct ? "Музыкальное поздравление" : details,
        occasion: direct ? "Музыкальная открытка" : occasion,
        ...(product === "musical_upsell" && source ? { source_work: source } : {}),
      })));
    }}>
      <label className="account-field">Услуга
        <select value={product} onChange={event => { setProduct(event.target.value); command.current = crypto.randomUUID(); }}>
          {offers.filter(item => item.product !== "musical_upsell" || source).map(item =>
            <option key={item.product} value={item.product}>{item.name} · {prices.format(item.amount_kopecks / 100)}</option>)}
        </select>
      </label>
      {!direct && <>
        <label className="account-field">Повод<input required maxLength={60} value={occasion} onChange={event => setOccasion(event.target.value)} /></label>
        <label className="account-field">О получателе<textarea required maxLength={1000} value={details} onChange={event => setDetails(event.target.value)} /></label>
      </>}
      <label className="account-field">Жанр и настроение<input maxLength={100} value={style} onChange={event => setStyle(event.target.value)} /></label>
      <label className="account-field">Голос<select value={voice} onChange={event => setVoice(event.target.value)}>
        <option value="female">Женский</option><option value="male">Мужской</option><option value="mixed">Дуэт</option>
      </select></label>
      <p>Перед оформлением примите условия и согласие на обработку данных в разделе «Конфиденциальность».</p>
      <button className="button" disabled={busy || !offer}>Сохранить заказ</button>
    </form>}
    {draft && <>
      <div><Status>{captions[draft.stage]}</Status></div>
      {(canEdit || (musical && paid && draft.stage === "checkout")) && musical && <>
        <div className="account-actions">
          <button type="button" className="button secondary" disabled={busy} onClick={() => void run(async () => {
            const options = await api.commerceGet<{ latest: { id: string; photo_ready: boolean } | null }>("/editor");
            setImageDraft(options.latest?.photo_ready ? options.latest.id : undefined);
            setPhoto(options.latest?.photo_ready ? options.latest.id : "");
          })}>Найти загруженное фото</button>
          {imageDraft && <button className="text-link" disabled={busy} onClick={() => void run(() => post("/media", { source_draft: photo }))}>
            Использовать фото
          </button>}
        </div>
        {draft.source_ready ? <p>Фото привязано к заказу.</p> :
          <p>Загрузите фото в редакторе открытки. Можно использовать ранее скачанную открытку.</p>}
        {songs === undefined
          ? <button className="text-link" type="button" disabled={busy} onClick={() => void loadSongs()}>
            Выбрать из готовых песен
          </button>
          : <>
            {songs.length > 0
              ? <label className="account-field">Готовая песня
                <select value={audio} onChange={event => setAudio(event.target.value)} disabled={busy}>
                  <option value="">Выберите песню</option>
                  {songs.map(song => <option value={song.id} key={song.id}>{song.title}</option>)}
                </select>
              </label>
              : <p>Пока нет доступных песен в разделе «Мои работы».</p>}
            {nextSongPage && <button className="text-link" type="button" disabled={busy}
              onClick={() => void loadSongs(nextSongPage)}>Показать ещё песни</button>}
            <button className="text-link" type="button" disabled={busy || !audio} onClick={() => void run(() => post("/media", { audio_work: audio }))}>
              Привязать готовую песню
            </button>
          </>}
      </>}
      {canEdit && draft.audio_work && <button className="button" disabled={busy}
        onClick={() => void run(() => post("/approve-audio", { audio_work: draft.audio_work }))}>Подтвердить готовую песню</button>}
      {canEdit && !draft.audio_reused && <>
        <button className="button secondary" disabled={busy || !!lyrics} onClick={() => void run(() => post("/lyrics"))}>
          {working ? "Подготовить текст" : "Подготовить тестовый текст"}
        </button>
        <label className="account-field">Текст песни
          <textarea maxLength={5000} rows={10} value={lyrics} onChange={event => setLyrics(event.target.value)} />
        </label>
        <button className="button" disabled={busy || !lyrics.trim()} onClick={() => void run(() => post("/approve", { lyrics }))}>
          Подтвердить текст
        </button>
      </>}
      {!draft.checkout && (draft.stage === "checkout" || (direct && draft.stage === "review")) &&
        <button className="button" disabled={busy} onClick={() => void run(() => post("/checkout", { idempotency_key: command.current }))}>
          Выставить счёт
        </button>}
      {draft.checkout && <>
        <p>{prices.format(draft.checkout.amount_kopecks / 100)} · {paid ? "Оплата подтверждена" : "Проверка оплаты"}</p>
        <ProdamusLink checkout={draft.checkout} />
        {!paid && draft.checkout.simulator && <button className="button secondary" disabled={busy} onClick={() => void run(async () => {
          await api.fixturePayment(draft.checkout!.id, draft.checkout!.simulator!, "approve");
          update(await api.commerceGet<ServiceOrder>(route));
        })}>Подтвердить TEST-оплату</button>}
        {!paid && <button className="text-link" disabled={busy} onClick={() => void run(async () => update(await api.commerceGet<ServiceOrder>(route)))}>
          Проверить оплату
        </button>}
      </>}
      {paid && draft.stage === "checkout" && <button className="button" disabled={busy || Boolean(musical && !draft.source_ready)}
        onClick={() => void run(() => post("/start"))}>Начать выполнение</button>}
      {draft.work_id && <>
        <DataQuery key={draft.work_id} load={() => api.work(draft.work_id!)}>{work => <WorkList api={api} works={[work]} />}</DataQuery>
        {draft.available_until && <p>Скачать до {new Date(draft.available_until * 1000).toLocaleString("ru-RU")}.</p>}
      </>}
      <button className="text-link" disabled={busy} onClick={() => { setDraft(undefined); setLyrics(""); command.current = crypto.randomUUID(); }}>
        Новый заказ
      </button>
    </>}
  </section>;
}
