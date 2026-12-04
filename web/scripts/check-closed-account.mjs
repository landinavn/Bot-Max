import { readdir, readFile } from "node:fs/promises";
import assert from "node:assert/strict";

const directory = new URL("../dist-account-closed/", import.meta.url);
assert.deepEqual((await readdir(directory)).sort(), ["assets", "closed-account"]);
const pages = await readdir(new URL("closed-account/", directory));
assert.deepEqual(pages, ["index.html"]);
const html = await readFile(new URL("closed-account/index.html", directory), "utf8");
assert.match(html, /noindex,nofollow/);
const assets = await readdir(new URL("assets/", directory));
assert.ok(assets.length >= 2 && assets.every(name => /^index-[a-zA-Z0-9_-]+\.(js|css)$/.test(name)));
for (const name of assets) {
  assert.ok(html.includes('/account/assets/' + name));
  const body = await readFile(new URL("assets/" + name, directory), "utf8");
  assert.doesNotMatch(body, /__account-test|example\.test|TEST MAX|\/fixtures\/|mc\.yandex\.ru|\.payform\.ru/);
}
