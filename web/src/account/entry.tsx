import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { OrderAction } from "../components.tsx";
import type { Route } from "../site.ts";
import { legalTitles } from "../site.ts";
import { errorMessage, readDeletionInfo } from "./api.ts";
import "./account.css";

declare const __ACCOUNT_PREVIEW__: boolean;

const Preview = __ACCOUNT_PREVIEW__ && import.meta.env.DEV
  ? lazy(() => import("./preview.tsx"))
  : null;

export function PrivateEntry({ route }: { route: Route }) {
  return Preview && typeof window !== "undefined" && location.hostname === "127.0.0.1"
    ? <Suspense fallback={<section className="section container"><h1>Личный кабинет</h1><p role="status">Загрузка…</p></section>}>
        <Preview route={route} />
      </Suspense>
    : <Unavailable route={route} />;
}

function Unavailable({ route }: { route: Route }) {
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const controller = useRef(new AbortController());
  useEffect(() => {
    const current = controller.current;
    return () => current.abort();
  }, []);
  async function loadInfo() {
    setBusy(true);
    try {
      setMessage((await readDeletionInfo(controller.current.signal)).message);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      if (!controller.current.signal.aborted) setBusy(false);
    }
  }
  if (route.kind === "legal") {
    const title = legalTitles[route.path as keyof typeof legalTitles];
    return <section className="section container private-page">
      <h1>{title}</h1>
      <p>{route.path === "/contacts" ? "Веб-контакты пока не опубликованы." : "Документ пока недоступен. Здесь появится утверждённая версия."}</p>
      <a href="/" className="text-link">На главную</a>
    </section>;
  }
  return <section className="section container private-page">
    <h1>{route.path === "/account/data-requests" ? "Запросы о моих данных" : "Личный кабинет пока закрыт."}</h1>
    <p>Создавать подарки и получать результаты можно в действующем MAX-боте.</p>
    {route.path === "/account/data-requests" &&
      <div className="account-stack">
        <button type="button" className="button secondary" onClick={loadInfo} disabled={busy}>Узнать, как обратиться по поводу данных</button>
        {message && <p role="status">{message}</p>}
      </div>}
    <OrderAction label="Перейти в MAX" />
    <a href="/#catalog" className="text-link">Вернуться к каталогу</a>
  </section>;
}
