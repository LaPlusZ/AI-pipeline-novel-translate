import test from "node:test";
import assert from "node:assert/strict";
import worker from "../cloudflare/reader-worker.js";

test("progress is private to each Access email and rejects cross-origin writes", async () => {
  const states = new Map();
  const reads = new Map();
  const db = {
    prepare(sql) {
      return { bind(...args) {
        const key = args.slice(0, 2).join("|");
        const readKey = `${key}|${args[2]}`;
        return {
          async first() { return states.get(key) ?? null; },
          async all() { return { results: [...reads].filter(([name, value]) => name.startsWith(`${key}|`) && value)
            .map(([name]) => ({ chapter: Number(name.split("|")[2]) })) }; },
          async run() {
            if (sql.includes("reader_state")) states.set(key, { chapter: args[2], scroll: args[3] });
            else reads.set(readKey, args.length === 3 ? true : Boolean(args[3]));
          }
        };
      } };
    },
    async batch(statements) { for (const statement of statements) await statement.run(); }
  };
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
  assert.equal((await send(alice, { type: "bootstrap", chapter: 2, scroll: 120, read: [1] })).status, 200);
  const result = await worker.fetch(new Request(`${url}?book=story`), env, alice);
  assert.deepEqual(await result.json(), { initialized: true, chapter: 2, scroll: 120, read: [1] });
  const other = await worker.fetch(new Request(`${url}?book=story`), env, bob);
  assert.deepEqual(await other.json(), { initialized: false, chapter: null, scroll: 0, read: [] });
});

test("worker enforces Access on assets and validates Content-Type safely", async () => {
  let assetCalls = 0;
  const db = {
    prepare() {
      return { bind() { return { async first() { return null; }, async all() { return { results: [] }; }, async run() {} }; } };
    },
    async batch(statements) { for (const statement of statements) await statement.run(); }
  };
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
