import { useState } from "react";
import type { AccountApi } from "./api.ts";
import { errorMessage } from "./api.ts";
import type { Article } from "../articles.ts";

type Draft = Omit<Article, "published">;
type Saved = { id: string; revision: number; draft: Draft; live: boolean; first_published: string | null };
type Catalog = { articles: Saved[]; covers: string[]; products: string[] };
const fresh = (): Draft => ({
  slug: "", title: "", seoTitle: "", description: "", cover: "",
  sections: [{ heading: "", text: "" }, { heading: "", text: "" }], products: [],
});

export type ArticleCatalog = Catalog;

export function ArticleEditor({ api, initial }: { api: AccountApi; initial: Catalog }) {
  const [catalog, setCatalog] = useState(initial);
  const [selected, setSelected] = useState<Saved>();
  const [draft, setDraft] = useState<Draft>(fresh);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [failure, setFailure] = useState("");
  const dirty = JSON.stringify(draft) !== JSON.stringify(selected?.draft ?? fresh());

  function pick(entry?: Saved) {
    setSelected(entry);
    setDraft(entry?.draft ?? fresh());
    setFeedback("");
    setFailure("");
  }

  async function run(action: () => Promise<{ id: string }>, success: string) {
    if (busy) return;
    setBusy(true);
    setFeedback("");
    setFailure("");
    try {
      const updated = await action();
      const current = await api.articleDashboard<Catalog>();
      setCatalog(current);
      pick(current.articles.find(entry => entry.id === updated.id));
      setFeedback(success);
    } catch (error) {
      setFailure(errorMessage(error));
    } finally { setBusy(false); }
  }

  return <section className="account-card account-stack">
    <h2>Редактор статей</h2>
    <label className="account-field">Материал
      <select value={selected?.id ?? ""} disabled={busy} onChange={event => {
        if (dirty && !window.confirm("Открыть другой материал без сохранения изменений?")) return;
        pick(catalog.articles.find(entry => entry.id === event.target.value));
      }}>
        <option value="">Новая статья</option>
        {catalog.articles.map(entry => <option key={entry.id} value={entry.id}>
          {entry.draft.title} · {entry.live ? "опубликована" : "черновик"}
        </option>)}
      </select>
    </label>
    {selected?.live && <p>Публичная версия доступна по адресу /blog/{selected.draft.slug} после сборки и размещения.</p>}
    <form className="account-form" onSubmit={event => {
      event.preventDefault();
      void run(() => api.saveArticle({ id: selected?.id ?? null, revision: selected?.revision ?? 0, draft }), "Черновик сохранён.");
    }}>
      <label className="account-field">Адрес статьи
        <input required pattern="[a-z0-9]+(?:-[a-z0-9]+)*" maxLength={70} readOnly={Boolean(selected?.first_published)}
          value={draft.slug} onChange={event => setDraft({ ...draft, slug: event.target.value })} />
      </label>
      <label className="account-field">Заголовок на странице
        <input required minLength={8} maxLength={120} value={draft.title}
          onChange={event => setDraft({ ...draft, title: event.target.value })} />
      </label>
      <label className="account-field">SEO Title
        <input required minLength={8} maxLength={90} value={draft.seoTitle}
          onChange={event => setDraft({ ...draft, seoTitle: event.target.value })} />
      </label>
      <label className="account-field">SEO Description
        <textarea required minLength={45} maxLength={180} value={draft.description}
          onChange={event => setDraft({ ...draft, description: event.target.value })} />
      </label>
      <label className="account-field">Обложка из публичной галереи
        <select required value={draft.cover} onChange={event => setDraft({ ...draft, cover: event.target.value })}>
          <option value="">Выберите изображение</option>
          {catalog.covers.map(cover => <option key={cover} value={cover}>{cover.split("/").at(-1)}</option>)}
        </select>
      </label>
      {draft.cover && <img className="article-cover-preview" src={draft.cover} alt="Выбранная обложка" width={160} loading="lazy" />}
      <fieldset><legend>Связанные услуги</legend>
        {catalog.products.map(path => <label key={path} className="article-service-option">
          <input type="checkbox" checked={draft.products.includes(path)}
            disabled={!draft.products.includes(path) && draft.products.length >= 6}
            onChange={event => setDraft({ ...draft, products: event.target.checked
              ? [...draft.products, path] : draft.products.filter(item => item !== path) })} /> {path}
        </label>)}
      </fieldset>
      {draft.sections.map((section, index) => <fieldset key={index}><legend>Раздел {index + 1}</legend>
        <label className="account-field">Подзаголовок
          <input required minLength={3} maxLength={120} value={section.heading} onChange={event => {
            const heading = event.target.value;
            setDraft({ ...draft, sections: draft.sections.map((entry, i) => i === index ? { ...entry, heading } : entry) });
          }} />
        </label>
        <label className="account-field">Текст
          <textarea required minLength={40} maxLength={3500} value={section.text} onChange={event => {
            const text = event.target.value;
            setDraft({ ...draft, sections: draft.sections.map((entry, i) => i === index ? { ...entry, text } : entry) });
          }} />
        </label>
        {draft.sections.length > 2 && <button className="text-link" type="button" onClick={() =>
          setDraft({ ...draft, sections: draft.sections.filter((_, i) => i !== index) })}>Удалить раздел</button>}
      </fieldset>)}
      {draft.sections.length < 12 && <button className="text-link" type="button" onClick={() =>
        setDraft({ ...draft, sections: [...draft.sections, { heading: "", text: "" }] })}>Добавить раздел</button>}
      <button className="button" disabled={busy || !draft.products.length}>Сохранить черновик</button>
    </form>
    {selected && <div className="account-actions">
      <button className="button" type="button" disabled={busy || dirty} onClick={() => void run(
        () => api.publishArticle({ id: selected.id, revision: selected.revision, action: "publish" }),
        "Редакция готова для включения в следующую статическую сборку.",
      )}>Опубликовать редакцию</button>
      {selected.live && <button className="text-link" type="button" disabled={busy || dirty} onClick={() => void run(
        () => api.publishArticle({ id: selected.id, revision: selected.revision, action: "unpublish" }),
        "Статья исключена из следующей статической сборки.",
      )}>Снять с публикации</button>}
    </div>}
    {feedback && <p role="status">{feedback}</p>}
    {failure && <p className="account-error" role="alert">{failure}</p>}
  </section>;
}
