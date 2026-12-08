import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { DatabaseSync } from "node:sqlite";
import worker from "../cloudflare/reader-worker.js";

function createD1() {
  const sqlite = new DatabaseSync(":memory:");
  const migrationDir = path.resolve("cloudflare/migrations");
  const sqlFiles = fs.readdirSync(migrationDir).filter((f) => f.endsWith(".sql")).sort();
  assert.ok(sqlFiles.length >= 2);
  // Run migrations twice to prove idempotency on repeated deploy-reader runs.
  for (let pass = 0; pass < 2; pass++) {
    for (const file of sqlFiles) {
      sqlite.exec(fs.readFileSync(path.join(migrationDir, file), "utf8"));
    }
  }
  return {
    sqlite,
    prepare(sql) {
      return {
        bind(...args) {
          return {
            async first() {
              const row = sqlite.prepare(sql).get(...args);
              return row ?? null;
            },
            async all() {
              return { results: sqlite.prepare(sql).all(...args) };
            },
            async run() {
              sqlite.prepare(sql).run(...args);
              return { success: true };
            }
          };
        }
      };
    },
    async batch(statements) {
      sqlite.exec("BEGIN");
      try {
        for (const statement of statements) await statement.run();
        sqlite.exec("COMMIT");
      } catch (err) {
        sqlite.exec("ROLLBACK");
        throw err;
      }
    }
  };
}

test("progress is private to each Access email and rejects cross-origin writes", async () => {
  const db = createD1();
  const env = { PROGRESS: db, ASSETS: { fetch: async () => new Response("asset") } };
  const alice = { access: { getIdentity: async () => ({ email: "alice@example.com" }) } };
  const bob = { access: { getIdentity: async () => ({ email: "bob@example.com" }) } };
  const url = "https://reader.example/api/sync";
  const send = (ctx, data, origin = "https://reader.example") => worker.fetch(new Request(url, {
    method: "POST", headers: { Origin: origin, "Content-Type": "application/json" },
    body: JSON.stringify({ book: "story", ...data })
  }), env, ctx);
  assert.equal((await worker.fetch(new Request(url), env, {})).status, 403);
  assert.equal((await send(alice, { type: "read", chapter: 1, read: true }, "https://evil.example")).status, 403);
  assert.equal((await send(alice, { type: "bootstrap", chapter: 2, scroll: 120, updated_at: 1000, read: [1] })).status, 200);
  const result = await worker.fetch(new Request(`${url}?book=story`), env, alice);
  assert.deepEqual(await result.json(), { initialized: true, chapter: 2, scroll: 120, updated_at: 1000, read: [1] });
  const other = await worker.fetch(new Request(`${url}?book=story`), env, bob);
  assert.deepEqual(await other.json(), { initialized: false, chapter: null, scroll: 0, updated_at: 0, read: [] });
});

test("worker enforces Access on assets and validates Content-Type safely", async () => {
  let assetCalls = 0;
  const db = createD1();
  const env = {
    PROGRESS: db,
    ASSETS: { fetch: async () => { assetCalls += 1; return new Response("chapter prose"); } }
  };
  const alice = { access: { getIdentity: async () => ({ email: "alice@example.com" }) } };

  const unauthAsset = await worker.fetch(new Request("https://reader.example/api/chapter/1.txt"), env, {});
  assert.equal(unauthAsset.status, 403);
  assert.equal(assetCalls, 0);

  const authAsset = await worker.fetch(new Request("https://reader.example/api/chapter/1.txt"), env, alice);
  assert.equal(authAsset.status, 200);
  assert.equal(await authAsset.text(), "chapter prose");
  assert.equal(assetCalls, 1);

  const missingType = await worker.fetch(new Request("https://reader.example/api/sync", {
    method: "POST",
    headers: { Origin: "https://reader.example" },
    body: JSON.stringify({ book: "story", type: "read", chapter: 1, read: true })
  }), env, alice);
  assert.equal(missingType.status, 403);

  const upperType = await worker.fetch(new Request("https://reader.example/api/sync", {
    method: "POST",
    headers: { Origin: "https://reader.example", "Content-Type": " Application/JSON; charset=utf-8" },
    body: JSON.stringify({ book: "story", type: "read", chapter: 1, read: true })
  }), env, alice);
  assert.equal(upperType.status, 200);
});

test("worker enforces monotonic updated_at on position updates and supports chunked bootstrap", async () => {
  const db = createD1();
  const env = { PROGRESS: db, ASSETS: { fetch: async () => new Response("asset") } };
  const alice = { access: { getIdentity: async () => ({ email: "alice@example.com" }) } };
  const url = "https://reader.example/api/sync";
  const post = (data) => worker.fetch(new Request(url, {
    method: "POST",
    headers: { Origin: "https://reader.example", "Content-Type": "application/json" },
    body: JSON.stringify({ book: "story", ...data })
  }), env, alice);

  // Newer position accepted
  const r1 = await post({ type: "position", chapter: 50, scroll: 300, updated_at: 5000 });
  assert.equal(r1.status, 200);
  assert.deepEqual(await r1.json(), { saved: true, updated_at: 5000 });

  // Older stale position ignored cleanly without overwriting chapter 50
  const r2 = await post({ type: "position", chapter: 12, scroll: 10, updated_at: 2000 });
  assert.equal(r2.status, 200);
  assert.deepEqual(await r2.json(), { saved: false, stale: true, updated_at: 5000 });

  const stateAfterStale = await (await worker.fetch(new Request(`${url}?book=story`), env, alice)).json();
  assert.equal(stateAfterStale.chapter, 50);
  assert.equal(stateAfterStale.scroll, 300);
  assert.equal(stateAfterStale.updated_at, 5000);

  // Invalid updated_at returns 400
  const badTs = await post({ type: "position", chapter: 51, scroll: 0, updated_at: -5 });
  assert.equal(badTs.status, 400);

  // Backward compatibility when updated_at is omitted (uses current clock >= 5000)
  const compat = await post({ type: "position", chapter: 55, scroll: 42 });
  assert.equal(compat.status, 200);
  const compatBody = await compat.json();
  assert.equal(compatBody.saved, true);
  assert.ok(compatBody.updated_at >= 5000);

  // Single bootstrap > 1000 chapters returns 400
  const oversized = Array.from({ length: 1001 }, (_, i) => i + 1);
  const tooMany = await post({ type: "bootstrap", chapter: 1, scroll: 0, read: oversized });
  assert.equal(tooMany.status, 400);

  // Chunked bootstrap > 1000 chapters succeeds across calls
  const allRead = Array.from({ length: 1250 }, (_, i) => i + 1);
  for (let i = 0; i < allRead.length; i += 500) {
    const chunk = await worker.fetch(new Request(url, {
      method: "POST",
      headers: { Origin: "https://reader.example", "Content-Type": "application/json" },
      body: JSON.stringify({ book: "long_novel", type: "bootstrap", chapter: 1250, scroll: 88, updated_at: 7000, read: allRead.slice(i, i + 500) })
    }), env, alice);
    assert.equal(chunk.status, 200);
  }
  const longState = await (await worker.fetch(new Request(`${url}?book=long_novel`), env, alice)).json();
  assert.equal(longState.initialized, true);
  assert.equal(longState.chapter, 1250);
  assert.equal(longState.updated_at, 7000);
  assert.equal(longState.read.length, 1250);
});

function runReaderClient({ db, bookName, chapterCount, initialStorage }) {
  const env = { PROGRESS: db, ASSETS: { fetch: async () => new Response("asset") } };
  const alice = { access: { getIdentity: async () => ({ email: "alice@example.com" }) } };
  const storage = new Map(Object.entries(initialStorage));
  const elements = new Map();
  const makeEl = (id = "") => ({
    id,
    textContent: "",
    value: "",
    disabled: false,
    dataset: {},
    style: { setProperty() {} },
    classList: { add() {}, remove() {}, toggle() { return false; } },
    setAttribute() {},
    addEventListener() {},
    replaceChildren() {},
    append() {},
    onclick: null
  });
  for (const id of [
    "syncStatus", "markReadButton", "chapterCount", "menuButton", "search",
    "filteredCount", "chapterList", "previousButton", "nextButton",
    "previousLabel", "nextLabel", "chapterPosition", "chapterContent",
    "chapterHeading", "chapterIntro", "toolbarChapter", "progress",
    "themeButton", "fontDown", "fontUp", "scrim", "bookTitle", "toolbarBook"
  ]) {
    elements.set(id, makeEl(id));
  }

  const chapters = Array.from({ length: chapterCount }, (_, i) => i + 1);
  const bootstrapCalls = [];

  const context = {
    URLSearchParams,
    Set,
    Map,
    JSON,
    Math,
    Number,
    String,
    Array,
    Error,
    Date,
    parseInt,
    encodeURIComponent,
    innerHeight: 800,
    scrollY: 0,
    location: { search: "" },
    history: { replaceState() {} },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v))
    },
    setInterval: () => 0,
    setTimeout: () => 0,
    clearTimeout: () => {},
    window: { addEventListener() {}, scrollTo() {} },
    document: {
      title: "",
      activeElement: null,
      body: makeEl("body"),
      documentElement: { scrollHeight: 1600, style: { setProperty() {} } },
      getElementById: (id) => elements.get(id) ?? makeEl(id),
      createElement: () => makeEl(),
      createDocumentFragment: () => makeEl(),
      addEventListener() {}
    },
    HTMLInputElement: class {},
    fetch: async (target, options) => {
      if (target === "api/chapters.json") {
        return new Response(JSON.stringify({
          book: bookName,
          chapters,
          sections: [{ id: "all", title: "All", chapters }],
          titles: {}
        }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (target.startsWith("api/chapter/")) {
        return new Response("บทที่ 1\n\nเนื้อหา", { status: 200 });
      }
      if (target.startsWith("/api/sync")) {
        if (options?.method === "POST") {
          const parsed = JSON.parse(options.body);
          if (parsed.type === "bootstrap") bootstrapCalls.push(parsed.read.length);
        }
        const headers = options?.headers ? { Origin: "https://reader.example", ...options.headers } : {};
        return worker.fetch(new Request(`https://reader.example${target}`, {
          method: options?.method ?? "GET",
          headers,
          body: options?.body
        }), env, alice);
      }
      return new Response("not found", { status: 404 });
    }
  };

  const source = fs.readFileSync(path.resolve("src/novel_translator/static/reader.js"), "utf8");
  vm.runInNewContext(source, context);
  return { storage, elements, bootstrapCalls };
}

test("reader.js chunks >1,000-chapter bootstrap, ignores stale offline position, and un-wedges 4xx queue", async () => {
  // 1. Chunked bootstrap for 1,250 locally read chapters
  const db1 = createD1();
  const read1250 = Array.from({ length: 1250 }, (_, i) => i + 1);
  const run1 = runReaderClient({
    db: db1,
    bookName: "epic",
    chapterCount: 1250,
    initialStorage: {
      "novel-reader:epic:chapter": "1250",
      "novel-reader:epic:scroll:1250": "450",
      "novel-reader:epic:read": JSON.stringify(read1250)
    }
  });
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.deepEqual(run1.bootstrapCalls, [500, 500, 250]);
  const env1 = { PROGRESS: db1, ASSETS: { fetch: async () => new Response("asset") } };
  const alice = { access: { getIdentity: async () => ({ email: "alice@example.com" }) } };
  const remote1 = await (await worker.fetch(new Request("https://reader.example/api/sync?book=epic"), env1, alice)).json();
  assert.equal(remote1.initialized, true);
  assert.equal(remote1.chapter, 1250);
  assert.equal(remote1.read.length, 1250);

  // 2. Stale offline position does not clobber newer remote state, and 400/413 items are discarded without wedging
  const db2 = createD1();
  const env2 = { PROGRESS: db2, ASSETS: { fetch: async () => new Response("asset") } };
  await worker.fetch(new Request("https://reader.example/api/sync", {
    method: "POST",
    headers: { Origin: "https://reader.example", "Content-Type": "application/json" },
    body: JSON.stringify({ book: "story", type: "position", chapter: 80, scroll: 500, updated_at: 9000 })
  }), env2, alice);

  const run2 = runReaderClient({
    db: db2,
    bookName: "story",
    chapterCount: 100,
    initialStorage: {
      "novel-reader:story:chapter": "10",
      "novel-reader:story:sync-pending": JSON.stringify([
        { type: "position", chapter: 10, scroll: 50, updated_at: 1000 }, // stale -> pruned
        { type: "position", chapter: 11, scroll: 99999999, updated_at: 9500 }, // invalid 400 -> dropped
        { type: "read", chapter: 42, read: true, pad: "x".repeat(13000) }, // oversized 413 -> dropped
        { type: "read", chapter: 43, read: true } // valid -> must flush!
      ])
    }
  });
  await new Promise((resolve) => setTimeout(resolve, 60));

  const remote2 = await (await worker.fetch(new Request("https://reader.example/api/sync?book=story"), env2, alice)).json();
  assert.equal(remote2.chapter, 80);
  assert.equal(remote2.scroll, 500);
  assert.deepEqual(remote2.read, [43]);
  assert.equal(run2.storage.get("novel-reader:story:sync-pending"), "[]");
});
