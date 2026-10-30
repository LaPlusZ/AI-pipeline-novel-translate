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
