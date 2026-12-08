import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

function makeFakeElement(id = "", tagName = "div") {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    id,
    tagName: tagName.toUpperCase(),
    textContent: "",
    value: "",
    disabled: false,
    hidden: false,
    open: false,
    type: "",
    className: "",
    isContentEditable: false,
    dataset: {},
    children: [],
    parent: null,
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
      const ev = { type, preventDefault() { this.defaultPrevented = true; }, ...event };
      for (const fn of listeners.get(type) ?? []) fn(ev);
      return ev;
    },
    click() {
      if (this.disabled) return;
      this.dispatch("click");
    },
    append(...nodes) {
      for (const node of nodes) {
        if (node && node._isFragment) {
          for (const child of node.children) {
            child.parent = this;
            this.children.push(child);
          }
        } else {
          node.parent = this;
          this.children.push(node);
        }
      }
    },
    replaceChildren(...nodes) {
      for (const child of this.children) child.parent = null;
      this.children = [];
      this.append(...nodes);
    },
    remove() {
      if (!this.parent) return;
      this.parent.children = this.parent.children.filter((c) => c !== this);
      this.parent = null;
    },
    querySelectorAll(selector) {
      const results = [];
      const tag = selector.toUpperCase();
      const walk = (node) => {
        for (const child of node.children ?? []) {
          if (child.tagName === tag) results.push(child);
          walk(child);
        }
      };
      walk(this);
      return results;
    },
    scrollIntoView() {},
    focus() { this.focused = true; },
    onclick: null
  };
  return el;
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

function createReaderHarness() {
  const storage = new Map();
  const elements = new Map();
  for (const id of [
    "syncStatus", "markReadButton", "chapterCount", "menuButton", "search",
    "filteredCount", "chapterList", "previousButton", "nextButton",
    "previousLabel", "nextLabel", "chapterPosition", "chapterContent",
    "chapterHeading", "chapterIntro", "toolbarChapter", "progress",
    "themeButton", "fontDown", "fontUp", "scrim", "bookTitle", "toolbarBook"
  ]) {
    elements.set(id, makeFakeElement(id, id === "search" ? "input" : "div"));
  }

  const docListeners = new Map();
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
    location: { search: "?chapter=2" },
    history: { replaceState() {} },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v))
    },
    setInterval: () => 0,
    setTimeout: () => 1,
    clearTimeout: () => {},
    window: {
      addEventListener() {},
      scrollTo() {}
    },
    document: {
      title: "",
      visibilityState: "visible",
      activeElement: null,
      body: makeFakeElement("body", "body"),
      documentElement: { scrollHeight: 2000, style: { setProperty() {} } },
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
    fetch: async (url) => {
      if (url === "api/chapters.json") {
        return new Response(JSON.stringify({
          book: "shortcut_book",
          chapters: [1, 2, 3],
          sections: [{ id: "all", title: "All", chapters: [1, 2, 3] }],
          titles: {}
        }), { status: 200 });
      }
      if (url.startsWith("api/chapter/")) {
        const num = url.match(/(\d+)\.txt$/)[1];
        return new Response(`บทที่ ${num}\n\nข้อความตอนที่ ${num}`, { status: 200 });
      }
      return new Response("not found", { status: 404 });
    }
  };

  const source = fs.readFileSync(path.resolve("src/novel_translator/static/reader.js"), "utf8");
  vm.runInNewContext(source, context);

  return {
    context,
    elements,
    keydown(event) {
      const ev = { preventDefault() { this.defaultPrevented = true; }, ...event };
      for (const fn of docListeners.get("keydown") ?? []) fn(ev);
      return ev;
    }
  };
}

test("reader.js ignores ArrowLeft/ArrowRight with Alt/Ctrl/Meta modifiers or inside editable targets", async () => {
  const harness = createReaderHarness();
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 2");

  // Modifier keys (browser back/forward Alt+ArrowLeft, Ctrl+ArrowRight, Meta+ArrowLeft) must NOT navigate chapters.
  for (const mod of ["altKey", "ctrlKey", "metaKey"]) {
    harness.keydown({ key: "ArrowLeft", [mod]: true });
    harness.keydown({ key: "ArrowRight", [mod]: true });
  }
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 2");

  // Editable targets (INPUT, TEXTAREA, SELECT, contentEditable) must NOT navigate chapters.
  for (const target of [
    makeFakeElement("", "input"),
    makeFakeElement("", "textarea"),
    makeFakeElement("", "select"),
    Object.assign(makeFakeElement("", "div"), { isContentEditable: true })
  ]) {
    harness.keydown({ key: "ArrowRight", target });
    harness.keydown({ key: "ArrowLeft", target });
  }
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 2");

  // Also check document.activeElement fallback when event.target is omitted.
  harness.context.document.activeElement = makeFakeElement("", "textarea");
  harness.keydown({ key: "ArrowRight" });
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 2");

  // Plain ArrowRight / ArrowLeft on non-editable target still navigates chapters.
  harness.context.document.activeElement = harness.context.document.body;
  harness.keydown({ key: "ArrowRight", target: harness.context.document.body });
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 3");

  harness.keydown({ key: "ArrowLeft", target: harness.context.document.body });
  await flushMicrotasks();
  assert.equal(harness.elements.get("toolbarChapter").textContent, "ตอนที่ 2");
});

test("style.js shows retry control on initial load failure and recovers without page reload", async () => {
  const elements = new Map();
  const stylePanel = makeFakeElement("stylePanel", "details");
  const styleForm = makeFakeElement("styleForm", "form");
  const styleFields = makeFakeElement("styleFields", "fieldset");
  styleFields.disabled = true;
  const styleGuide = makeFakeElement("styleGuide", "textarea");
  const styleExamples = makeFakeElement("styleExamples", "div");
  const styleAdd = makeFakeElement("styleAdd", "button");
  const styleStatus = makeFakeElement("styleStatus", "p");
  const styleRetry = makeFakeElement("styleRetry", "button");
  styleRetry.hidden = true;

  for (const el of [stylePanel, styleForm, styleFields, styleGuide, styleExamples, styleAdd, styleStatus, styleRetry]) {
    elements.set(el.id, el);
  }

  let attempts = 0;
  const context = {
    Object,
    Array,
    Error,
    JSON,
    window: { addEventListener() {} },
    document: {
      getElementById: (id) => elements.get(id) ?? null,
      createElement: (tag) => makeFakeElement("", tag)
    },
    fetch: async () => {
      attempts += 1;
      if (attempts === 1) {
        return new Response(JSON.stringify({ error: "Database busy; please retry" }), { status: 503 });
      }
      return new Response(JSON.stringify({
        version: 2,
        guide: "กระชับ เป็นธรรมชาติ",
        examples: [{ source: "Rain fell.", thai: "สายฝนโปรยปราย" }]
      }), { status: 200 });
    }
  };

  const source = fs.readFileSync(path.resolve("src/novel_translator/static/style.js"), "utf8");
  vm.runInNewContext(source, context);
  await flushMicrotasks();

  // Initial failure keeps fields disabled and exposes retry button.
  assert.equal(attempts, 1);
  assert.equal(styleFields.disabled, true);
  assert.equal(styleStatus.textContent, "Database busy; please retry");
  assert.equal(styleRetry.hidden, false);
  assert.equal(styleRetry.disabled, false);

  // Clicking retry reloads book style cleanly and enables editing.
  styleRetry.click();
  await flushMicrotasks();

  assert.equal(attempts, 2);
  assert.equal(styleFields.disabled, false);
  assert.equal(styleRetry.hidden, true);
  assert.equal(styleGuide.value, "กระชับ เป็นธรรมชาติ");
  assert.equal(styleExamples.children.length, 1);
  assert.match(styleStatus.textContent, /เลือกแนวสำนวนและตัวอย่าง/);
});

test("review.html includes prev/next chapter controls and style retry button", () => {
  const html = fs.readFileSync(path.resolve("src/novel_translator/static/review.html"), "utf8");
  assert.match(html, /id="prevChapter"/);
  assert.match(html, /id="nextChapter"/);
  assert.match(html, /id="chapterSelect"/);
  assert.match(html, /id="styleRetry"/);
});

function createReviewHarness({ search = "", chapters = [1, 2, 3], confirmResult = true } = {}) {
  const elements = new Map();
  const select = makeFakeElement("chapterSelect", "select");
  const prevChapter = makeFakeElement("prevChapter", "button");
  prevChapter.disabled = true;
  const nextChapter = makeFakeElement("nextChapter", "button");
  nextChapter.disabled = true;
  const paragraphs = makeFakeElement("paragraphs", "div");
  const status = makeFakeElement("status", "p");
  const bookTitle = makeFakeElement("bookTitle", "p");

  for (const el of [select, prevChapter, nextChapter, paragraphs, status, bookTitle]) {
    elements.set(el.id, el);
  }

  const replaceStateCalls = [];
  const locationObj = { search };
  const confirmCalls = [];

  const context = {
    URLSearchParams,
    Array,
    Number,
    String,
    Math,
    Error,
    JSON,
    Date,
    location: locationObj,
    history: {
      replaceState(_state, _title, url) {
        replaceStateCalls.push(url);
        locationObj.search = url.startsWith("?") ? url : "";
      }
    },
    confirm(msg) {
      confirmCalls.push(msg);
      return confirmResult;
    },
    window: {
      addEventListener() {},
      revisionTools: () => makeFakeElement("", "div")
    },
    document: {
      getElementById: (id) => elements.get(id) ?? null,
      createElement: (tag) => makeFakeElement("", tag),
      createDocumentFragment: () => {
        const frag = makeFakeElement("", "#fragment");
        frag._isFragment = true;
        return frag;
      }
    },
    fetch: async (url) => {
      if (url === "api/review.json") {
        return new Response(JSON.stringify({ book: "Test Novel", chapters }), { status: 200 });
      }
      const match = /^api\/review\/(\d+)$/.exec(url);
      if (match) {
        const num = Number(match[1]);
        return new Response(JSON.stringify({
          number: num,
          scenes: [{ id: num * 10, paragraph_ids: [num * 10] }],
          paragraphs: [{ id: num * 10, source: `Chapter ${num} source`, translation: `คำแปลตอน ${num}` }]
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ error: "Not found" }), { status: 404 });
    }
  };

  const source = fs.readFileSync(path.resolve("src/novel_translator/static/review.js"), "utf8");
  vm.runInNewContext(source, context);

  return { select, prevChapter, nextChapter, paragraphs, status, replaceStateCalls, confirmCalls };
}

test("review.js loads initial ?chapter= from URL and navigates with Prev/Next while syncing URL", async () => {
  const harness = createReviewHarness({ search: "?chapter=2", chapters: [1, 2, 3] });
  await flushMicrotasks();

  assert.equal(harness.select.value, "2");
  assert.equal(harness.prevChapter.disabled, false);
  assert.equal(harness.nextChapter.disabled, false);
  assert.equal(harness.replaceStateCalls.at(-1), "?chapter=2");

  // Click Next -> chapter 3 (next becomes disabled)
  harness.nextChapter.click();
  await flushMicrotasks();
  assert.equal(harness.select.value, "3");
  assert.equal(harness.prevChapter.disabled, false);
  assert.equal(harness.nextChapter.disabled, true);
  assert.equal(harness.replaceStateCalls.at(-1), "?chapter=3");

  // Click Prev -> chapter 2 -> chapter 1 (prev becomes disabled)
  harness.prevChapter.click();
  await flushMicrotasks();
  assert.equal(harness.select.value, "2");
  assert.equal(harness.replaceStateCalls.at(-1), "?chapter=2");

  harness.prevChapter.click();
  await flushMicrotasks();
  assert.equal(harness.select.value, "1");
  assert.equal(harness.prevChapter.disabled, true);
  assert.equal(harness.nextChapter.disabled, false);
  assert.equal(harness.replaceStateCalls.at(-1), "?chapter=1");
});

test("review.js falls back to first chapter on invalid ?chapter= and respects unsaved-edit guard on Prev/Next", async () => {
  const harness = createReviewHarness({ search: "?chapter=999", chapters: [2, 5, 9], confirmResult: false });
  await flushMicrotasks();

  assert.equal(harness.select.value, "2");
  assert.equal(harness.prevChapter.disabled, true);
  assert.equal(harness.nextChapter.disabled, false);
  assert.equal(harness.replaceStateCalls.at(-1), "?chapter=2");

  // Simulate unsaved edit in textarea -> clicking Next prompts confirm and stays on chapter 2 when cancelled.
  const textarea = harness.paragraphs.querySelectorAll("textarea")[0];
  textarea.value = "ข้อความที่แก้แต่ยังไม่บันทึก";
  harness.nextChapter.click();
  await flushMicrotasks();

  assert.equal(harness.confirmCalls.length, 1);
  assert.equal(harness.select.value, "2");
  assert.equal(harness.replaceStateCalls.at(-1), "?chapter=2");
});
