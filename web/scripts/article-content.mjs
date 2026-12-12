import { readFileSync } from "node:fs";
import { products } from "../src/catalog.ts";
import seeds from "../content/articles.json" with { type: "json" };

export function readPublishedArticles(file = process.env.WISH_ARTICLES_EXPORT) {
  const values = file ? JSON.parse(readFileSync(file, "utf8")) : [];
  if (!Array.isArray(values) || values.length > 200) throw Error("Invalid published articles list");
  const registry = JSON.parse(readFileSync(new URL("../media/manifest.json", import.meta.url), "utf8"));
  const covers = new Set(registry.filter(item => ["image", "poster", "brand"].includes(item.kind)).map(item => item.file));
  const links = new Set(products.map(product => product.path));
  const slugs = new Set();
  const text = (value, min, max) => typeof value === "string" && value.trim().length >= min &&
    value.length <= max && !/[\u0000-\u0008\u000b-\u001f]/u.test(value);
  for (const article of [...seeds, ...values]) {
    const keys = ["slug","title","seoTitle","description","cover","published","sections","products"];
    if (!article || Object.keys(article).length !== keys.length || keys.some(key => !Object.hasOwn(article, key)) ||
        typeof article.slug !== "string" || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(article.slug) ||
        article.slug.length > 70 || slugs.has(article.slug) ||
        !text(article.title, 8, 120) || !text(article.seoTitle, 8, 90) || !text(article.description, 45, 180) ||
        !covers.has(article.cover) || typeof article.published !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(article.published) ||
        !Number.isFinite(Date.parse(article.published)) || new Date(article.published).toISOString().slice(0, 10) !== article.published ||
        !Array.isArray(article.sections) || article.sections.length < 2 || article.sections.length > 12 ||
        !article.sections.every(part => part && Object.keys(part).length === 2 && text(part.heading, 3, 120) && text(part.text, 40, 3500)) ||
        !Array.isArray(article.products) || !article.products.length || article.products.length > 6 ||
        new Set(article.products).size !== article.products.length || !article.products.every(link => links.has(link))) {
      throw Error("Invalid published article or unregistered public cover");
    }
    slugs.add(article.slug);
  }
  return values;
}
