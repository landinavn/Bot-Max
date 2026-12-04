import { useEffect, useState } from "react";
import { applyAnalyticsChoice, savedAnalyticsChoice } from "./analytics.ts";
import { imageExamplesNotice } from "./config.ts";
import { OrderAction } from "./components.tsx";
import { legalPages, publicHref, release } from "./release.ts";

export function AnalyticsControls({ settings }: { settings: boolean }) {
  const [choice, setChoice] = useState<ReturnType<typeof savedAnalyticsChoice>>();
  const [ready, setReady] = useState(false);
  useEffect(() => {
    if (!release.metrikaCounterId) return;
    const saved = savedAnalyticsChoice();
    if (saved) applyAnalyticsChoice(saved);
    setChoice(saved);
    setReady(true);
  }, []);
  if (!release.metrikaCounterId || !ready || (!settings && choice)) return null;
  function choose(value: "allowed" | "denied") {
    applyAnalyticsChoice(value);
    setChoice(value);
  }
  return <section className={settings ? "analytics-settings" : "analytics-notice"} aria-label="Настройки аналитики">
    <p>{settings
      ? (choice === "allowed" ? "Аналитика разрешена." : "Аналитика выключена.")
      : <>С вашего разрешения Яндекс Метрика учитывает переходы в MAX. <a href={publicHref("/legal/cookies")}>Подробнее</a></>}</p>
    <div>
      <button className="button button-outline" type="button" onClick={() => choose("denied")}>Отключить</button>
      <button className="button" type="button" onClick={() => choose("allowed")}>Разрешить аналитику</button>
    </div>
  </section>;
}

export function LegalPage({ path }: { path: keyof typeof legalPages }) {
  const documents = {
    "/legal/offer": release.offer, "/legal/privacy": release.privacy, "/legal/consent": release.consent,
    "/legal/photo-rules": release.photoRules, "/legal/cookies": release.cookies, "/contacts": undefined,
  };
  const document = documents[path];
  return <section className="section container legal-page">
    <h1>{legalPages[path]}</h1>
    {document && ("url" in document
      ? <p><a className="text-link" href={document.url}>Открыть утверждённый документ</a></p>
      : <div className="legal-text">{document.text}</div>)}
    {path === "/legal/consent" && !document && <>
      <p>Информационная витрина работает без регистрации. Заказы оформляются в личном диалоге MAX.</p>
      <p>Управление согласием на веб-аналитику доступно в <a className="text-link" href={publicHref("/legal/cookies")}>настройках аналитики</a>.</p>
      <OrderAction label="Открыть MAX-бота" />
    </>}
    {path !== "/contacts" && path !== "/legal/consent" && !document &&
      <p>Утверждённый документ появится здесь перед публичным запуском.</p>}
    {path === "/contacts" && <>
      {release.operator && <p>{release.operator}</p>}
      {release.contactEmail &&
        <p>Вопросы о сервисе и обращения по данным: <a href={"mailto:" + release.contactEmail}>{release.contactEmail}</a>.</p>}
      {release.contactUrl && <p><a className="text-link" href={release.contactUrl}>Контакт для обращений</a></p>}
      <p>По вопросам о заказах обращайтесь в действующий MAX-бот.</p>
      <OrderAction label="Открыть MAX-бота" />
    </>}
    {path === "/legal/photo-rules" && !document && <>
      <p><strong>Примеры с отметкой «ИИ»</strong><br />{imageExamplesNotice}. В видеопримерах с этой отметкой показаны вымышленные персонажи, созданные с использованием искусственного интеллекта.</p>
      <p>Для заказа отправляйте фотографии в MAX. Выбирайте чёткое изображение, на котором хорошо видно лицо.</p>
      <p>Используйте фотографии, которыми вы вправе делиться. Перед отправкой фото других людей проверьте право на использование изображения и получите требуемое согласие на обработку. Для фото ребёнка учитываются возраст и полномочия законного представителя.</p>
      <p>Размещение реальных фото клиентов или результатов с их узнаваемыми изображениями требует отдельного разрешения на использование изображения и согласия на распространение, когда это предусмотрено законом.</p>
      <p>Условия обработки данных приведены в <a className="text-link" href={publicHref("/legal/privacy")}>политике конфиденциальности</a>.</p>
    </>}
    {path === "/legal/cookies" && release.metrikaCounterId && <>
      <p>Когда вы разрешаете аналитику, сайт загружает Яндекс Метрику и передаёт событие при переходе в MAX. Метрика может использовать cookie. В браузере сохраняется ваш выбор, а рекламная метка хранится в рамках вкладки.</p>
      <p>Управление аналитикой доступно на этой странице. Ссылки на бота работают при любом выборе.</p>
      <p><a className="text-link" href={publicHref("/legal/privacy")}>Политика конфиденциальности</a></p>
    </>}
  </section>;
}
