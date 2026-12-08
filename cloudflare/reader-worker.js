const json = (body, status = 200) => Response.json(body, {
  status, headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" }
});

export default {
  async fetch(request, env, ctx) {
    if (!ctx?.access) return json({ error: "Access required" }, 403);
    const url = new URL(request.url);
    if (url.pathname !== "/api/sync") return env.ASSETS.fetch(request);
    if (!env.PROGRESS) return json({ error: "Reader sync unavailable" }, 503);
    const identity = await ctx.access.getIdentity();
    const email = identity?.email?.toLowerCase();
    if (!email) return json({ error: "Email identity required" }, 403);
    if (request.method === "GET") {
      const book = url.searchParams.get("book");
      if (!book || book.length > 255) return json({ error: "Invalid book" }, 400);
      const state = await env.PROGRESS.prepare(
        "SELECT chapter, scroll FROM reader_state WHERE email = ? AND book = ?"
      ).bind(email, book).first();
      const rows = await env.PROGRESS.prepare(
        "SELECT chapter FROM reader_read WHERE email = ? AND book = ? AND is_read = 1"
      ).bind(email, book).all();
      return json({ initialized: Boolean(state), chapter: state?.chapter ?? null,
        scroll: state?.scroll ?? 0, read: rows.results.map((row) => row.chapter) });
    }
    if (request.method !== "POST") return json({ error: "Method not allowed" }, 405);
    const origin = request.headers.get("Origin");
    const contentType = (request.headers.get("Content-Type") ?? "").split(";", 1)[0].trim().toLowerCase();
    if (origin !== url.origin || contentType !== "application/json") {
      return json({ error: "Same-origin JSON required" }, 403);
    }
    if (Number(request.headers.get("Content-Length")) > 12000) return json({ error: "Request too large" }, 413);
    let data;
    try {
      const body = await request.text();
      if (body.length > 12000) return json({ error: "Request too large" }, 413);
      data = JSON.parse(body);
    } catch { return json({ error: "Invalid JSON" }, 400); }
    const validChapter = (value) => Number.isSafeInteger(value) && value > 0 && value <= 1000000;
    if (!data || typeof data.book !== "string" || !data.book || data.book.length > 255) {
      return json({ error: "Invalid book" }, 400);
    }
    if (data.type === "position" && validChapter(data.chapter) && Number.isSafeInteger(data.scroll)
        && data.scroll >= 0 && data.scroll <= 10000000) {
      await env.PROGRESS.prepare("INSERT INTO reader_state (email, book, chapter, scroll) VALUES (?, ?, ?, ?) " +
        "ON CONFLICT(email, book) DO UPDATE SET chapter = excluded.chapter, scroll = excluded.scroll")
        .bind(email, data.book, data.chapter, data.scroll).run();
    } else if (data.type === "read" && validChapter(data.chapter) && typeof data.read === "boolean") {
      await env.PROGRESS.prepare("INSERT INTO reader_read (email, book, chapter, is_read) VALUES (?, ?, ?, ?) " +
        "ON CONFLICT(email, book, chapter) DO UPDATE SET is_read = excluded.is_read")
        .bind(email, data.book, data.chapter, Number(data.read)).run();
    } else if (data.type === "bootstrap" && validChapter(data.chapter) && Number.isSafeInteger(data.scroll)
        && data.scroll >= 0 && data.scroll <= 10000000 && Array.isArray(data.read)
        && data.read.length <= 1000 && data.read.every(validChapter)) {
      await env.PROGRESS.batch([
        env.PROGRESS.prepare("INSERT OR IGNORE INTO reader_state (email, book, chapter, scroll) VALUES (?, ?, ?, ?)")
          .bind(email, data.book, data.chapter, data.scroll),
        ...data.read.map((chapter) => env.PROGRESS.prepare(
          "INSERT OR IGNORE INTO reader_read (email, book, chapter, is_read) VALUES (?, ?, ?, 1)"
        ).bind(email, data.book, chapter))
      ]);
    } else return json({ error: "Invalid progress" }, 400);
    return json({ saved: true });
  }
};
