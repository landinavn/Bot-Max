import seeds from "../content/articles.json" with { type: "json" };
export interface Article {
  slug: string;
  title: string;
  seoTitle: string;
  description: string;
  cover: string;
  published: string;
  sections: { heading: string; text: string }[];
  products: string[];
}

declare const __WISH_ARTICLES__: Article[];
export const articles: Article[] = [
  ...seeds,
  ...(typeof __WISH_ARTICLES__ === "undefined" ? [] : __WISH_ARTICLES__),
].sort((a, b) => b.published.localeCompare(a.published));
