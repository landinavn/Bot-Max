import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { errorMessage } from "./api.ts";

type State<T> = { value: T } | { error: string } | null;

export function DataQuery<T>({ load, children, refreshMs }: {
  load: () => Promise<T>; children: (value: T) => ReactNode; refreshMs?: number;
}) {
  const [attempt, setAttempt] = useState(0);
  const [response, setResponse] = useState<{ load: () => Promise<T>; state: State<T> }>();
  useEffect(() => {
    let live = true;
    let version = 0;
    const refresh = () => {
      const pending = ++version;
      setResponse(undefined);
      load().then(value => {
        if (live && pending === version) setResponse({ load, state: { value } });
      }, error => {
        if (live && pending === version) setResponse({ load, state: { error: errorMessage(error) } });
      });
    };
    refresh();
    if (!refreshMs) return () => { live = false; };
    const whenVisible = () => { if (!document.hidden) refresh(); };
    window.addEventListener("focus", whenVisible);
    document.addEventListener("visibilitychange", whenVisible);
    const timer = window.setInterval(whenVisible, refreshMs);
    return () => {
      live = false;
      window.clearInterval(timer);
      window.removeEventListener("focus", whenVisible);
      document.removeEventListener("visibilitychange", whenVisible);
    };
  }, [load, attempt, refreshMs]);
  const state = response?.load === load ? response.state : null;
  if (!state) return <p role="status">Загружаем данные кабинета…</p>;
  if ("error" in state) return <div className="account-stack">
    <p role="alert" className="account-error">{state.error}</p>
    <button type="button" className="button secondary" onClick={() => { setResponse(undefined); setAttempt(n => n + 1); }}>
      Повторить загрузку
    </button>
  </div>;
  return children(state.value);
}
