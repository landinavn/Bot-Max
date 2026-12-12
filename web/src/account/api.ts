import type { Entitlements, Order, Overview, Page, Product, Work } from "./data.ts";

const prefix = "/api/v1";
const privacy = "/account/privacy";
const linking = "/account/max-link";
const fixture = import.meta.env.DEV && import.meta.env.MODE === "account-test";

export interface Account { id: string; created_at: string }
export interface Identity { provider: string; verified: boolean }
export interface EmailChallenge { challenge_id: string; expires_in: number }
export interface LinkOperation {
  operation_id: string;
  status: "pending" | "max_confirmed" | "completed" | "cancelled" | "expired" | "conflict";
  expires_at: number;
  max_confirmed: boolean;
  max_hint: string | null;
}
export interface LinkStatus { operation: LinkOperation | null; terms?: (DocumentRef & { text: string }) | null }
export interface LinkStart extends LinkStatus { code: string; bot_url: string; command: string }
export const permissions = [
  "personal_data_processing", "terms_acceptance", "photo_processing", "third_party_photo_authorization",
  "child_data_representative_confirmation", "marketing_messages", "analytics", "portfolio_publication",
] as const;
export type Permission = typeof permissions[number];
export type Action = "grant" | "accept" | "attest" | "decline" | "revoke";
export interface Scope { kind: "global" | "product" | "order" | "material"; purpose: "general" | "browser_analytics" | "offline_conversions" }
export interface DocumentRef { id: string; version: string; sha256: string }
export interface DocumentSummary extends DocumentRef { permission: Permission; language: string; status: "active" | "retired" }
export interface DocumentDetail extends DocumentSummary { text: string }
export interface PermissionStatus {
  permission: Permission;
  scope: Scope | null;
  state: "not_provided" | "provided" | "declined" | "withdrawn" | "reconfirmation_required" | "documents_unavailable" | "scope_unavailable";
  allowed: boolean;
  can_decide: boolean;
  last_action: Action | null;
  withdraw_document: DocumentSummary | null;
}
export interface PrivacyChallenge {
  challenge: string; expires_at: string; permission: Permission; action: Action; document: DocumentSummary; scope: Scope;
}
export interface Receipt {
  id: string; permission: Permission; scope: Scope; action: Action; document: DocumentRef; occurred_at: string; channel: "web";
}
export interface Decision { receipt: Receipt; replayed: boolean; current: PermissionStatus }
export interface History { events: Receipt[]; next_before: string | null }
export interface DeletionInfo { available: false; message: string }

const messages: Record<string, string> = {
  terms_required: "Сначала подтвердите условия тестовой покупки.",
  trial_unavailable: "Для этого аккаунта пробное право недоступно.",
  insufficient_image_credits: "Нет доступных генераций. Выберите пакет или проверьте пробное право.",
  generation_busy: "Тестовый генератор занят. Повторите запрос чуть позже.",
  web_sales_paused: "Оформление новых заказов приостановлено.",
  checkout_expired: "Срок тестовой оплаты истёк. Создайте новый заказ.",
  payment_response_unknown: "Ответ симулятора потерян. Проверьте статус этого заказа.",
  payment_conflict: "Заказ уже обработан или условия оплаты изменились. Проверьте его статус.",
  idempotency_conflict: "Этот запрос уже связан с другим выбором. Обновите страницу.",
  unauthenticated: "Сессия закончилась. Войдите снова.",
  stale_session: "Аккаунт изменился. Войдите снова.",
  invalid_code: "Код неверный или больше не действует.",
  expired_code: "Срок действия кода закончился. Запросите новый.",
  rate_limited: "Слишком много запросов. Подождите и попробуйте позже.",
  link_rate_limited: "Слишком много запросов на привязку. Подождите и попробуйте позже.",
  csrf_denied: "Подтверждение безопасности истекло. Повторите действие.",
  preauth_required: "Контекст входа истёк. Запросите новый код.",
  already_authenticated: "В этой вкладке уже есть вход. Обновите страницу.",
  origin_denied: "Запрос с этой страницы отклонён.",
  invalid_request: "Не удалось принять эти данные. Проверьте ввод.",
  fresh_auth_required: "Для этого действия нужен свежий вход. Войдите по почте заново.",
  link_denied: "Привязку не удалось подтвердить.",
  link_conflict: "К этому аккаунту уже привязан профиль MAX. Обновите страницу для проверки.",
  link_terms_changed: "Условия привязки обновились. Прочитайте новую редакцию и подтвердите её.",
  link_unavailable: "Не удалось связаться с MAX. Попробуйте позже.",
  image_balance_unavailable: "Не удалось загрузить баланс генераций. Попробуйте ещё раз.",
  access_denied: "Этот документ или действие недоступны.",
  challenge_expired: "Время подтверждения истекло. Откройте документ ещё раз.",
  document_changed: "Версия документа изменилась. Откройте актуальный текст.",
  privacy_unavailable: "Раздел конфиденциальности сейчас недоступен.",
  withdrawal_unconfirmed: "Отзыв пока не подтверждён. Проверьте текущий статус и историю.",
  unavailable: "Сервис сейчас недоступен. Попробуйте ещё раз позже.",
  account_data_unavailable: "Данные кабинета недоступны. Попробуйте загрузить их снова.",
  ownership_unverified: "Принадлежность материала не подтверждена.",
  material_unavailable: "Материал сейчас недоступен.",
  quote_changed: "Стоимость изменилась или ещё не согласована. Обновите заказ перед оплатой.",
  invalid_service_options: "Проверьте выбранный сюжет и данные заказа.",
  article_conflict: "Проверьте адрес, обложку и версию статьи. Откройте редактор заново, если материал изменился.",
  invalid_service_result: "Не удалось принять готовый файл. Проверьте формат и размер.",
  studio_review_out_of_sequence: "Дождитесь согласования текущего этапа.",
  studio_revision_changed: "Редакция изменилась. Обновите список версий.",
  studio_final_approval_required: "Для выдачи нужен согласованный файл итоговой версии.",
  invalid_studio_stage: "Проверьте описание и контрольную сумму файла.",
  invalid_studio_scenes: "Проверьте состав сцен и реплики персонажей.",
  photo_permission_required: "Откройте документы заказа и подтвердите необходимые согласия.",
  invalid_cursor: "Эта страница больше недоступна. Откройте список снова.",
  not_found: "Объект не найден.",
};

export class ApiError extends Error {
  constructor(public readonly code: string, public readonly status = 0) {
    super(Object.hasOwn(messages, code) ? messages[code] : messages.unavailable);
  }
}

export function errorMessage(error: unknown) {
  return error instanceof ApiError ? error.message : messages.unavailable;
}

export async function sameOrigin<T>(path: string, signal?: AbortSignal, body?: object, csrf?: string): Promise<T> {
  if (!path.startsWith("/") || new URL(path, location.origin).origin !== location.origin) throw new ApiError("invalid_request");
  let response: Response;
  try {
    response = await fetch(path, {
      credentials: "same-origin", cache: "no-store", redirect: "error", signal,
      ...(body !== undefined && {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf ?? "" },
        body: JSON.stringify(body),
      }),
    });
  } catch {
    throw new ApiError("unavailable");
  }
  if (response.status === 401) throw new ApiError("unauthenticated", 401);
  let result;
  try {
    result = await response.json();
  } catch {
    throw new ApiError("unavailable", response.status);
  }
  if (!response.ok) {
    const code = result?.error?.code;
    throw new ApiError(typeof code === "string" && /^[a-z_]{1,40}$/.test(code) ? code : "unavailable", response.status);
  }
  if (!result || typeof result !== "object" || Array.isArray(result)) throw new ApiError("unavailable");
  return result as T;
}

export function createAccountApi(onExpired: () => void, onAccountChanged: () => void) {
  let session = new AbortController();
  let csrf: string | undefined;
  // Tie authenticated UI requests to the cookie owner, including changes made in another tab.
  let accountId: string | undefined;
  function clear() {
    session.abort();
    session = new AbortController();
    csrf = undefined;
    accountId = undefined;
  }
  async function ensureAccount(signal: AbortSignal, expectedAccount: string | undefined) {
    const owner = await sameOrigin<Account>(prefix + "/me", signal);
    if (!expectedAccount || owner.id !== expectedAccount || accountId !== expectedAccount) {
      if (!signal.aborted) onAccountChanged();
      throw new ApiError("stale_session");
    }
  }
  async function request<T>(path: string, body?: object, protectedRequest = true): Promise<T> {
    const signal = session.signal;
    const expectedAccount = accountId;
    try {
      if (protectedRequest) await ensureAccount(signal, expectedAccount);
      let token = csrf;
      if (body !== undefined && !token) {
        token = (await sameOrigin<{ csrf_token: string }>(prefix + "/auth/csrf", signal)).csrf_token;
        if (!/^[a-f0-9]{64}$/.test(token) || signal.aborted) throw new ApiError("unavailable");
        csrf = token;
        if (protectedRequest) await ensureAccount(signal, expectedAccount);
      }
      const result = await sameOrigin<T>(path, signal, body, token);
      if (protectedRequest && path !== prefix + "/me" &&
          (body === undefined || path.startsWith(prefix + "/commerce/") || path.startsWith(prefix + "/admin/") ||
            ((import.meta.env.DEV && import.meta.env.MODE === "account-test")
              && path.startsWith("/__account-test/payments/")))) {
        await ensureAccount(signal, expectedAccount);
      }
      if (signal.aborted) throw new ApiError("unavailable");
      return result;
    } catch (error) {
      if (!signal.aborted && error instanceof ApiError) {
        if (error.code === "csrf_denied" || error.code === "preauth_required") csrf = undefined;
        if (error.status === 401 && protectedRequest) onExpired();
      }
      throw error;
    }
  }
  async function privateMedia<T>(
    path: string, local: AbortSignal,
    upload?: { file: File; progress: (percent: number) => void },
  ): Promise<T | Blob> {
    const signal = AbortSignal.any([session.signal, local]);
    const expectedAccount = accountId;
    try {
      await ensureAccount(signal, expectedAccount);
      let result: T | Blob;
      if (upload) {
        const token = (await sameOrigin<{ csrf_token: string }>(prefix + "/auth/csrf", signal)).csrf_token;
        if (!/^[a-f0-9]{64}$/.test(token)) throw new ApiError("unavailable");
        await ensureAccount(signal, expectedAccount);
        result = await new Promise<T>((resolve, reject) => {
          if (signal.aborted) { reject(new ApiError("upload_interrupted")); return; }
          const xhr = new XMLHttpRequest();
          const abort = () => xhr.abort();
          signal.addEventListener("abort", abort, { once: true });
          xhr.addEventListener("loadend", () => signal.removeEventListener("abort", abort), { once: true });
          xhr.open("POST", path);
          xhr.timeout = 45000;
          xhr.responseType = "json";
          xhr.setRequestHeader("Content-Type", upload.file.type || "application/octet-stream");
          xhr.setRequestHeader("X-CSRF-Token", token);
          xhr.upload.onprogress = event => {
            if (event.lengthComputable && !signal.aborted) upload.progress(Math.round(event.loaded / event.total * 100));
          };
          xhr.onload = () => xhr.status >= 200 && xhr.status < 300
            ? resolve(xhr.response as T)
            : reject(new ApiError(xhr.status === 401 ? "unauthenticated" : xhr.response?.error?.code ?? "unavailable", xhr.status));
          xhr.onabort = () => reject(new ApiError("upload_interrupted"));
          xhr.ontimeout = () => reject(new ApiError("upload_timed_out"));
          xhr.onerror = () => reject(new ApiError("unavailable"));
          xhr.send(upload.file);
        });
      } else {
        const response = await fetch(path + "/preview", { credentials: "same-origin", cache: "no-store",
          redirect: "error", signal });
        if (!response.ok || response.headers.get("content-type") !== "image/webp") {
          throw new ApiError(response.status === 401 ? "unauthenticated" : "material_unavailable", response.status);
        }
        result = await response.blob();
      }
      await ensureAccount(signal, expectedAccount);
      if (signal.aborted) throw new ApiError("upload_interrupted");
      return result;
    } catch (error) {
      if (!signal.aborted && error instanceof ApiError && error.status === 401) onExpired();
      throw error;
    }
  }
  const get = <T,>(path: string) => request<T>(prefix + path);
  const post = <T,>(path: string, body: object) => request<T>(prefix + path, body);
  const photoPath = (id: string, slot: string) => prefix + "/commerce/editor/" + encodeURIComponent(id) + "/photo/" + encodeURIComponent(slot);
  async function me() {
    const signal = session.signal;
    const account = await sameOrigin<Account>(prefix + "/me", signal);
    if (signal.aborted || !/^[0-9a-f-]{36}$/.test(account.id)) throw new ApiError("unavailable");
    accountId = account.id;
    return account;
  }
  return {
    clear, me,
    editorUpload: <T,>(id: string, slot: string, file: File, signal: AbortSignal, progress: (percent: number) => void) =>
      privateMedia<T>(photoPath(id, slot), signal, { file, progress }) as Promise<T>,
    editorPreview: (id: string, slot: string, signal: AbortSignal) =>
      privateMedia<never>(photoPath(id, slot), signal) as Promise<Blob>,
    fulfillmentUpload: <T,>(id: string, slot: number, file: File, signal: AbortSignal, progress: (percent: number) => void) =>
      privateMedia<T>(prefix + "/commerce/fulfillment/" + encodeURIComponent(id) + "/photo/" + slot,
        signal, { file, progress }) as Promise<T>,
    operatorResult: <T,>(id: string, slot: number, file: File, signal: AbortSignal, progress: (percent: number) => void) =>
      privateMedia<T>(prefix + "/admin/fulfillment/" + encodeURIComponent(id) + "/results/" + slot,
        signal, { file, progress }) as Promise<T>,
    fulfillmentAdminGet: <T,>(id?: string) => get<T>("/admin/fulfillment" + (id ? "/" + encodeURIComponent(id) : "")),
    studioGet: <T,>(id: string, operator: boolean) =>
      get<T>((operator ? "/admin" : "/commerce") + "/fulfillment/" + encodeURIComponent(id) + "/studio"),
    studioPost: <T,>(id: string, operator: boolean, value: object) =>
      post<T>((operator ? "/admin" : "/commerce") + "/fulfillment/" + encodeURIComponent(id) + "/studio", value),
    studioImport: <T,>(id: string, manifest: object) =>
      post<T>("/admin/fulfillment/" + encodeURIComponent(id) + "/studio-import", manifest),
    studioVideoUpload: <T,>(id: string, stage: "preview" | "final", revision: number, file: File,
      signal: AbortSignal, progress: (percent: number) => void) =>
      privateMedia<T>(prefix + "/admin/fulfillment/" + encodeURIComponent(id) + `/studio-video/${stage}/${revision}`,
        signal, { file, progress }) as Promise<T>,
    studioPublish: <T,>(id: string, revision: number) =>
      post<T>("/admin/fulfillment/" + encodeURIComponent(id) + `/studio-publish/${revision}`, {}),
    fulfillmentQuote: <T,>(id: string, amount: number) => post<T>("/admin/fulfillment/" + encodeURIComponent(id) + "/quote", { amount_kopecks: amount }),
    articleDashboard: <T,>() => get<T>("/admin/articles"),
    saveArticle: (body: object) => post<{ id: string }>("/admin/articles", body),
    publishArticle: (body: object) => post<{ id: string }>("/admin/articles/publish", body),
    adminGet: <T,>(query: string) => get<T>("/admin/commerce" + (query ? "?" + query : "")),
    siteStats: <T,>(query = "") => get<T>("/admin/site-stats" + (query ? "?" + query : "")),
    commerceGet: <T,>(path: string) => get<T>("/commerce" + path),
    commercePost: <T,>(path: string, body: object) => post<T>("/commerce" + path, body),
    fixturePayment: <T,>(id: string, token: string, scenario: string) => fixture
      ? request<T>("/__account-test/payments/" + encodeURIComponent(id), { token, scenario })
      : Promise.reject(new ApiError("not_found")),
    requestCode: (email: string) => request<EmailChallenge>(prefix + "/auth/email/request", { email }, false),
    async verify(challenge_id: string, code: string) {
      const signal = session.signal;
      const result = await request<{ account: Account; csrf_token: string }>(prefix + "/auth/email/verify", { challenge_id, code }, false);
      if (signal.aborted || !/^[a-f0-9]{64}$/.test(result.csrf_token)) throw new ApiError("unavailable");
      csrf = result.csrf_token;
      const account = await me();
      if (account.id !== result.account?.id) {
        onAccountChanged();
        throw new ApiError("stale_session");
      }
      return account;
    },
    validateSession: () => get<Account>("/me"),
    logout: () => post<{ status: "ok" }>("/auth/logout", {}),
    logoutAll: () => post<{ status: "ok" }>("/auth/logout-all", {}),
    ownerMode: () => get<{ admin: boolean; max_linking?: boolean; image_commerce?: boolean }>("/account/owner-mode"),
    ownerSummary: () => get<{ accounts: number; orders: number; works: number }>("/admin/owner-cabinet"),
    accessPrivacy: () => request<{ version: string; text: string }>(prefix + "/auth/privacy-notice", undefined, false),
    identities: () => get<{ identities: Identity[] }>("/account/identities"),
    startLink: () => post<LinkStart>(linking + "/start", {}),
    linkStatus: () => get<LinkStatus>(linking + "/status"),
    confirmLink: (operation_id: string, accepted?: DocumentRef) => post<LinkStatus>(linking + "/confirm", { operation_id, accepted }),
    cancelLink: (operation_id: string) => post<LinkStatus>(linking + "/cancel", { operation_id }),
    status: () => get<{ permissions: PermissionStatus[] }>(privacy + "/status"),
    documents: () => get<{ documents: DocumentSummary[] }>(privacy + "/documents"),
    document: (id: string) => get<DocumentDetail>(privacy + "/documents/" + encodeURIComponent(id)),
    challenge: (permission: Permission, action: Action, { id, version, sha256 }: DocumentRef) =>
      post<PrivacyChallenge>(privacy + "/challenge", { permission, action, document: { id, version, sha256 } }),
    decision: (challenge: string, action: Action) =>
      post<Decision>(privacy + (action === "revoke" ? "/withdraw" : "/decision"), { challenge }),
    history: (before?: string) => get<History>(privacy + "/history?" + new URLSearchParams({ limit: "5", ...(before && { before }) })),
    deletionInfo: () => get<DeletionInfo>(privacy + "/deletion-info"),
    fixtureInbox: (challenge_id: string) => fixture
      ? request<{ code: string }>("/__account-test/inbox", { challenge_id }, false)
      : Promise.reject(new ApiError("not_found")),
    overview: () => get<Overview>("/account/overview"),
    imageBalance: () => get<{ available: number }>("/account/image-balance"),
    entitlements: () => get<Entitlements>("/account/entitlements"),
    orders: (cursor?: string) => get<Page<Order>>("/account/orders" + (cursor ? "?" + new URLSearchParams({ cursor }) : "")),
    order: (id: string) => get<Order>("/account/orders/" + encodeURIComponent(id)),
    works: (cursor?: string, product?: Product) => {
      const query = new URLSearchParams({ ...(cursor && { cursor }), ...(product && { product }) });
      return get<Page<Work>>("/account/works" + (query.size ? "?" + query : ""));
    },
    work: (id: string) => get<Work>("/account/works/" + encodeURIComponent(id)),
    fixtureMax: (code: string, operation_id: string) => fixture
      ? request<{ status: "ok" }>("/__account-test/max", { code, operation_id })
      : Promise.reject(new ApiError("not_found")),
  };
}
export type AccountApi = ReturnType<typeof createAccountApi>;

export async function readDeletionInfo(signal: AbortSignal) {
  const result = await sameOrigin<DeletionInfo>(prefix + privacy + "/deletion-info", signal);
  if (result.available !== false || typeof result.message !== "string") throw new ApiError("unavailable");
  return result;
}
