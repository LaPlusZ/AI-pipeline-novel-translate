import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeFakeElement(id = "", tagName = "div") {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    id,
    tagName,
    textContent: "",
    value: "",
    disabled: false,
    open: false,
    dataset: {},
    children: [],
    replaceChildrenCalls: 0,
    style: {
      props: {},
      setProperty(k, v) { this.props[k] = v; }
    },
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
      toggle(c) {
        if (classes.has(c)) { classes.delete(c); return false; }
        classes.add(c); return true;
      }
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of listeners.get(type) ?? []) fn(event);
    },
    append(...nodes) {
      for (const node of nodes) {
        if (node && node._isFragment) this.children.push(...node.children);
        else this.children.push(node);
      }
    },
    replaceChildren(...nodes) {
      this.replaceChildrenCalls += 1;
      this.children = [];
      this.append(...nodes);
    },
    onclick: null,
    focus() {}
  };
  return el;
}

function createReaderHarness({
  bookName = "test_book",
  chapterCount = 5,
  initialStorage = {},
  search = "",
  fetchHandler
}) {
  const storage = new Map(Object.entries(initialStorage));
  const elements = new Map();
  for (const id of [
    "syncStatus", "markReadButton", "chapterCount", "menuButton", "search",
    "filteredCount", "chapterList", "previousButton", "nextButton",
    "previousLabel", "nextLabel", "chapterPosition", "chapterContent",
    "chapterHeading", "chapterIntro", "toolbarChapter", "progress",
    "themeButton", "fontDown", "fontUp", "scrim", "bookTitle", "toolbarBook"
  ]) {
    elements.set(id, makeFakeElement(id));
  }

  const windowListeners = new Map();
  const docListeners = new Map();
  const scrollCalls = [];
  let nextTimerId = 1;
  const timers = new Map();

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
    location: { search },
    history: { replaceState() {} },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v))
    },
    setInterval: () => 0,
    setTimeout: (fn, delay) => {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout: (id) => {
      timers.delete(id);
    },
    window: {
      addEventListener(type, fn) {
        if (!windowListeners.has(type)) windowListeners.set(type, []);
        windowListeners.get(type).push(fn);
      },
      scrollTo(arg1, arg2) {
        if (typeof arg1 === "object" && arg1 !== null) {
          scrollCalls.push({ top: arg1.top, behavior: arg1.behavior });
          context.scrollY = arg1.top ?? 0;
        } else {
          scrollCalls.push({ left: arg1, top: arg2 });
          context.scrollY = arg2 ?? 0;
        }
      }
    },
    document: {
      title: "",
      visibilityState: "visible",
      activeElement: null,
      body: makeFakeElement("body", "body"),
      documentElement: { scrollHeight: 3000, style: { setProperty() {} } },
      getElementById: (id) => elements.get(id) ?? makeFakeElement(id),
      createElement: (tag) => makeFakeElement("", tag),
      createDocumentFragment: () => {
        const frag = makeFakeElement("", "#fragment");
        frag._isFragment = true;
        return frag;
      },
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      }
    },
    HTMLInputElement: class {},
    fetch: fetchHandler
  };

  const chapters = Array.from({ length: chapterCount }, (_, i) => i + 1);
  if (!context.fetch) {
    context.fetch = async (url) => {
      if (url === "api/chapters.json") {
        return new Response(JSON.stringify({
          book: bookName,
          chapters,
          sections: [{ id: "all", title: "All", chapters }],
          titles: {}
        }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (url.startsWith("api/chapter/")) {
        const num = url.match(/(\d+)\.txt$/)[1];
        return new Response(`บทที่ ${num}\n\nเนื้อหาตอนที่ ${num}`, { status: 200 });
      }
      return new Response("not found", { status: 404 });
    };
  }

  const source = fs.readFileSync(path.resolve("src/novel_translator/static/reader.js"), "utf8");
  vm.runInNewContext(source, context);

  return {
    context,
    storage,
    elements,
    scrollCalls,
    timers,
    flushTimers(maxDelay = Infinity) {
      for (const [id, timer] of [...timers.entries()]) {
        if (timer.delay <= maxDelay) {
          timers.delete(id);
          timer.fn();
        }
      }
    },
    dispatchWindow(type, event = {}) {
      for (const fn of windowListeners.get(type) ?? []) fn(event);
    },
    dispatchDocument(type, event = {}) {
      for (const fn of docListeners.get(type) ?? []) fn(event);
    },
    findChapterButtons() {
      const buttons = new Map();
      const list = elements.get("chapterList");
      for (const group of list.children) {
        for (const child of group.children) {
          if (child.className === "group-items") {
            for (const btn of child.children) {
              buttons.set(Number(btn.dataset.chapter), btn);
            }
          }
        }
      }
      return buttons;
    }
  };
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

test("reader.css avoids global smooth scroll-behavior that breaks instant scroll restore", () => {
  const css = fs.readFileSync(path.resolve("src/novel_translator/static/reader.css"), "utf8");
  assert.doesNotMatch(css, /scroll-behavior\s*:\s*smooth/i);
});

test("reader starts loading local chapter immediately without awaiting initializeSync and applies remote state cleanly", async () => {
  const syncGate = deferred();
  const chapters = [1, 2, 3, 4, 5];
  const requestedUrls = [];

  const harness = createReaderHarness({
    bookName: "saga",
    chapterCount: 5,
    initialStorage: {
      "novel-reader:saga:chapter": "2",
      "novel-reader:saga:scroll:2": "150"
    },
    fetchHandler: async (url) => {
      requestedUrls.push(url);
      if (url === "api/chapters.json") {
        return new Response(JSON.stringify({
          book: "saga",
          chapters,
          sections: [{ id: "all", title: "All", chapters }],
          titles: {}
        }), { status: 200 });
      }
      if (url.startsWith("api/chapter/")) {
        const num = url.match(/(\d+)\.txt$/)[1];
        return new Response(`บทที่ ${num}\n\nเนื้อหาตอน ${num}`, { status: 200 });
      }
      if (url.startsWith("/api/sync")) {
        const payload = await syncGate.promise;
        return new Response(JSON.stringify(payload), { status: 200 });
      }
      return new Response("not found", { status: 404 });
    }
  });

  await flushMicrotasks();
  // Local chapter 2 rendered immediately even though /api/sync has not resolved yet!
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 2");
  assert.deepEqual(harness.scrollCalls[0], { top: 150, behavior: "instant" });
  assert.ok(requestedUrls.includes("api/chapter/2.txt"));

  // Now resolve /api/sync with remote chapter 5, scroll 420, read [1, 2, 3, 4]
  syncGate.resolve({
    initialized: true,
    chapter: 5,
    scroll: 420,
    updated_at: 9000,
    read: [1, 2, 3, 4]
  });
  await flushMicrotasks();

  // Remote position is applied cleanly because user has not navigated away
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 5");
  assert.deepEqual(harness.scrollCalls.at(-1), { top: 420, behavior: "instant" });
  const buttons = harness.findChapterButtons();
  assert.equal(buttons.get(4).classList.contains("is-read"), true);
  assert.equal(buttons.get(5).getAttribute("aria-current"), "page");
  assert.equal(buttons.get(2).getAttribute("aria-current"), null);
});

test("reader does not clobber user chapter navigation when delayed initializeSync resolves", async () => {
  const syncGate = deferred();
  const chapters = [1, 2, 3, 4, 5];

  const harness = createReaderHarness({
    bookName: "saga",
    chapterCount: 5,
    initialStorage: { "novel-reader:saga:chapter": "1" },
    fetchHandler: async (url) => {
      if (url === "api/chapters.json") {
        return new Response(JSON.stringify({
          book: "saga",
          chapters,
          sections: [{ id: "all", title: "All", chapters }],
          titles: {}
        }), { status: 200 });
      }
      if (url.startsWith("api/chapter/")) {
        const num = url.match(/(\d+)\.txt$/)[1];
        return new Response(`บทที่ ${num}\n\nเนื้อหาตอน ${num}`, { status: 200 });
      }
      if (url.startsWith("/api/sync")) {
        const payload = await syncGate.promise;
        return new Response(JSON.stringify(payload), { status: 200 });
      }
      return new Response("not found", { status: 404 });
    }
  });

  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 1");

  // User navigates to chapter 3 while sync is still pending
  const buttons = harness.findChapterButtons();
  buttons.get(3).dispatch("click");
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 3");

  // Remote sync resolves pointing to chapter 5, but must NOT override user's chapter 3
  syncGate.resolve({
    initialized: true,
    chapter: 5,
    scroll: 300,
    updated_at: 9000,
    read: [1, 2]
  });
  await flushMicrotasks();

  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 3");
  assert.equal(buttons.get(2).classList.contains("is-read"), true);
});

test("loadChapter monotonic loadSeq guard ignores out-of-order slow chapter responses", async () => {
  const chapters = [1, 2, 3];
  const ch2Gate = deferred();
  const ch3Gate = deferred();

  const harness = createReaderHarness({
    bookName: "race",
    chapterCount: 3,
    fetchHandler: async (url) => {
      if (url === "api/chapters.json") {
        return new Response(JSON.stringify({
          book: "race",
          chapters,
          sections: [{ id: "all", title: "All", chapters }],
          titles: {}
        }), { status: 200 });
      }
      if (url === "api/chapter/1.txt") return new Response("บทที่ 1\n\nหนึ่ง", { status: 200 });
      if (url === "api/chapter/2.txt") return ch2Gate.promise;
      if (url === "api/chapter/3.txt") return ch3Gate.promise;
      return new Response("not found", { status: 404 });
    }
  });

  await flushMicrotasks();
  const buttons = harness.findChapterButtons();

  // Click chapter 2 (slow), then quickly click chapter 3 (fast)
  buttons.get(2).dispatch("click");
  buttons.get(3).dispatch("click");

  ch3Gate.resolve(new Response("บทที่ 3\n\nเนื้อหาสาม", { status: 200 }));
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 3");

  // Slow chapter 2 response arrives afterwards and MUST be ignored
  ch2Gate.resolve(new Response("บทที่ 2\n\nเนื้อหาสอง", { status: 200 }));
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 3");
  assert.equal(harness.elements.get("chapterContent").children[0].textContent, "เนื้อหาสาม");
});

test("chapter switch clears pending scroll/sync timers, and pagehide/visibilitychange flush with keepalive", async () => {
  const chapters = [1, 2, 3];
  const syncPosts = [];

  const harness = createReaderHarness({
    bookName: "flushbook",
    chapterCount: 3,
    initialStorage: { "novel-reader:flushbook:chapter": "1", "novel-reader:flushbook:scroll:1": "240" },
    fetchHandler: async (url, options) => {
      if (url === "api/chapters.json") {
        return new Response(JSON.stringify({
          book: "flushbook",
          chapters,
          sections: [{ id: "all", title: "All", chapters }],
          titles: {}
        }), { status: 200 });
      }
      if (url.startsWith("api/chapter/")) {
        const num = url.match(/(\d+)\.txt$/)[1];
        return new Response(`บทที่ ${num}\n\nเนื้อหาตอน ${num}`, { status: 200 });
      }
      if (url.startsWith("/api/sync")) {
        if (options?.method === "POST") {
          syncPosts.push({ body: JSON.parse(options.body), keepalive: Boolean(options.keepalive) });
          return new Response(JSON.stringify({ saved: true, updated_at: 10000 }), { status: 200 });
        }
        return new Response(JSON.stringify({
          initialized: true,
          chapter: 1,
          scroll: 240,
          updated_at: 1000,
          read: []
        }), { status: 200 });
      }
      return new Response("not found", { status: 404 });
    }
  });

  await flushMicrotasks();
  // Instant scroll restore did not call scrollTo(0) first
  assert.equal(harness.scrollCalls.length, 1);
  assert.deepEqual(harness.scrollCalls[0], { top: 240, behavior: "instant" });

  // Simulate user scroll on chapter 1 -> arms scrollTimer (250ms) and syncTimer (2000ms)
  harness.context.scrollY = 610;
  harness.dispatchWindow("scroll");
  assert.equal(harness.timers.size, 2);

  // Switch to chapter 2 BEFORE timers fire -> timers must be cleared
  const buttons = harness.findChapterButtons();
  buttons.get(2).dispatch("click");
  await flushMicrotasks();
  assert.equal(harness.timers.size, 0);
  // Chapter 1 scroll was NOT overwritten with 610 after switching, and chapter 2 reset to 0
  assert.equal(harness.storage.get("novel-reader:flushbook:scroll:2"), undefined);
  assert.deepEqual(harness.scrollCalls.at(-1), { top: 0, behavior: "instant" });

  // Now scroll on chapter 2 to 777 and trigger pagehide before timers fire
  syncPosts.length = 0;
  harness.context.scrollY = 777;
  harness.dispatchWindow("scroll");
  harness.dispatchWindow("pagehide");
  await flushMicrotasks();

  assert.equal(harness.storage.get("novel-reader:flushbook:scroll:2"), "777");
  assert.equal(syncPosts.length, 1);
  assert.equal(syncPosts[0].keepalive, true);
  assert.equal(syncPosts[0].body.type, "position");
  assert.equal(syncPosts[0].body.chapter, 2);
  assert.equal(syncPosts[0].body.scroll, 777);

  // Scroll again to 888 and trigger visibilitychange (hidden)
  syncPosts.length = 0;
  harness.context.scrollY = 888;
  harness.dispatchWindow("scroll");
  harness.context.document.visibilityState = "hidden";
  harness.dispatchDocument("visibilitychange");
  await flushMicrotasks();

  assert.equal(harness.storage.get("novel-reader:flushbook:scroll:2"), "888");
  assert.equal(syncPosts.length, 1);
  assert.equal(syncPosts[0].keepalive, true);
  assert.equal(syncPosts[0].body.scroll, 888);
});

test("TOC updates aria-current and .is-read in place without DOM rebuild and debounces search input", async () => {
  const harness = createReaderHarness({
    bookName: "tocbook",
    chapterCount: 4
  });

  await flushMicrotasks();
  const chapterList = harness.elements.get("chapterList");
  assert.equal(chapterList.replaceChildrenCalls, 1);

  const buttons = harness.findChapterButtons();
  assert.equal(buttons.get(1).getAttribute("aria-current"), "page");

  // Switching chapter updates aria-current in place (no TOC rebuild)
  buttons.get(2).dispatch("click");
  await flushMicrotasks();
  assert.equal(chapterList.replaceChildrenCalls, 1);
  assert.equal(buttons.get(1).getAttribute("aria-current"), null);
  assert.equal(buttons.get(2).getAttribute("aria-current"), "page");

  // Toggling read state updates .is-read in place (no TOC rebuild)
  harness.elements.get("markReadButton").dispatch("click");
  assert.equal(chapterList.replaceChildrenCalls, 1);
  assert.equal(buttons.get(2).classList.contains("is-read"), true);

  harness.elements.get("markReadButton").dispatch("click");
  assert.equal(chapterList.replaceChildrenCalls, 1);
  assert.equal(buttons.get(2).classList.contains("is-read"), false);

  // Rapid search input is debounced (~150ms) and triggers a single rebuild
  const search = harness.elements.get("search");
  search.value = "ตอน";
  search.dispatch("input");
  search.value = "ตอนที่ 3";
  search.dispatch("input");
  assert.equal(chapterList.replaceChildrenCalls, 1);
  assert.equal(harness.timers.size, 1);
  const [timer] = [...harness.timers.values()];
  assert.equal(timer.delay, 150);

  harness.flushTimers(150);
  assert.equal(chapterList.replaceChildrenCalls, 2);
  assert.equal(harness.elements.get("filteredCount").textContent, "1");
});
