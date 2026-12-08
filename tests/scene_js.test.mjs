import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName.toUpperCase();
    this.id = "";
    this.className = "";
    this.textContent = "";
    this.value = "";
    this.disabled = false;
    this.type = "";
    this.dataset = {};
    this.children = [];
    this.parent = null;
    this.listeners = new Map();
    this.scrolled = false;
    this.focused = false;
  }

  append(...nodes) {
    for (const node of nodes) {
      node.parent = this;
      this.children.push(node);
    }
  }

  replaceChildren(...nodes) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this.append(...nodes);
  }

  remove() {
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((child) => child !== this);
    this.parent = null;
  }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }

  removeEventListener(type, fn) {
    const list = this.listeners.get(type);
    if (!list) return;
    this.listeners.set(type, list.filter((item) => item !== fn));
  }

  dispatchEvent(event) {
    for (const fn of [...(this.listeners.get(event.type) ?? [])]) {
      fn(event);
    }
  }

  scrollIntoView() {
    this.scrolled = true;
  }

  focus() {
    this.focused = true;
  }

  click() {
    if (this.disabled) return;
    this.dispatchEvent(new Event("click"));
  }
}

function setupSceneHarness(responsePayload) {
  const byId = new Map();
  const fields = new Map();
  const register = (id, tag) => {
    const node = new FakeElement(tag);
    node.id = id;
    byId.set(id, node);
    return node;
  };

  const sceneSelect = register("sceneSelect", "select");
  const sceneRun = register("sceneRun", "button");
  const sceneStatus = register("sceneStatus", "p");
  const sceneFindings = register("sceneFindings", "div");

  const addParagraph = (id, initialText) => {
    const section = register(`paragraph-${id}`, "section");
    const textarea = new FakeElement("textarea");
    textarea.dataset.paragraphId = String(id);
    textarea.value = initialText;
    section.append(textarea);
    fields.set(String(id), textarea);
    return textarea;
  };

  const f1 = addParagraph(101, "อลิซรออย่างเงียบงัน");
  const f2 = addParagraph(102, "เธอรออย่างเงียบเชียบ");
  const f3 = addParagraph(103, "เสียงฝีเท้าดังใกล้เข้ามา");

  const document = {
    getElementById: (id) => byId.get(id) ?? null,
    querySelector: (selector) => {
      const match = /^textarea\[data-paragraph-id="(\d+)"\]$/.exec(selector);
      return match ? (fields.get(match[1]) ?? null) : null;
    },
    createElement: (tag) => new FakeElement(tag)
  };

  const windowObj = {};
  const context = {
    window: windowObj,
    document,
    Event,
    saving: 0,
    hasUnsaved: () => false,
    jsonResponse: async (res) => res.json(),
    fetch: async () => ({ ok: true, json: async () => responsePayload })
  };

  const source = fs.readFileSync(
    path.resolve("src/novel_translator/static/scene.js"),
    "utf8"
  );
  vm.runInNewContext(source, context);

  windowObj.setSceneChapter(
    1,
    [
      { id: 101, translation: "อลิซรออย่างเงียบงัน" },
      { id: 102, translation: "เธอรออย่างเงียบเชียบ" },
      { id: 103, translation: "เสียงฝีเท้าดังใกล้เข้ามา" }
    ],
    [{ id: 101, paragraph_ids: [101, 102, 103] }]
  );
  sceneSelect.value = "101";

  return { sceneRun, sceneStatus, sceneFindings, f1, f2, f3 };
}

function getSuggestionCards(sceneFindings) {
  return sceneFindings.children.map((card) => {
    const actions = card.children.find((c) => c.className === "actions");
    const note = card.children.find((c) => c.className === "note");
    const [accept, dismiss] = actions.children;
    return { card, accept, dismiss, note };
  });
}

test("accepting one scene suggestion keeps remaining suggestions in the batch clickable", async () => {
  const harness = setupSceneHarness({
    checked: 3,
    model: "fake",
    input_tokens: 10,
    output_tokens: 20,
    dismissed: [],
    suggestions: [
      {
        id: 101,
        expected: "อลิซรออย่างเงียบงัน",
        text: "อลิซเฝ้ารอเงียบ ๆ",
        reason: "ปรับจังหวะให้กระชับ",
        findings: [{ category: "rhythm", confidence: "likely", reason: "จังหวะสะดุด", translation_quote: "รออย่างเงียบงัน", related: [] }]
      },
      {
        id: 102,
        expected: "เธอรออย่างเงียบเชียบ",
        text: "เธอไม่เอ่ยคำใด",
        reason: "ลดคำซ้ำ",
        findings: [{ category: "repetition", confidence: "possible", reason: "คำซ้ำ", translation_quote: "รออย่างเงียบเชียบ", related: [] }]
      }
    ]
  });

  harness.sceneRun.click();
  await new Promise((resolve) => setImmediate(resolve));

  const [first, second] = getSuggestionCards(harness.sceneFindings);
  assert.equal(first.accept.disabled, false);
  assert.equal(second.accept.disabled, false);

  first.accept.click();
  assert.equal(harness.f1.value, "อลิซเฝ้ารอเงียบ ๆ");
  assert.equal(first.accept.disabled, true);
  assert.match(first.note.textContent, /นำข้อเสนอไปใส่ในช่องแก้ไขแล้ว/);
  assert.equal(second.accept.disabled, false);
  assert.equal(second.note.textContent, "");

  second.accept.click();
  assert.equal(harness.f2.value, "เธอไม่เอ่ยคำใด");
  assert.equal(second.accept.disabled, true);
  assert.match(second.note.textContent, /นำข้อเสนอไปใส่ในช่องแก้ไขแล้ว/);
});

test("manual edit in scene still marks unaccepted suggestions stale and disables accept", async () => {
  const harness = setupSceneHarness({
    checked: 3,
    model: "fake",
    input_tokens: 10,
    output_tokens: 20,
    dismissed: [],
    suggestions: [
      {
        id: 101,
        expected: "อลิซรออย่างเงียบงัน",
        text: "อลิซเฝ้ารอเงียบ ๆ",
        reason: "ปรับจังหวะ",
        findings: [{ category: "rhythm", confidence: "likely", reason: "จังหวะสะดุด", translation_quote: "รออย่างเงียบงัน", related: [] }]
      },
      {
        id: 102,
        expected: "เธอรออย่างเงียบเชียบ",
        text: "เธอไม่เอ่ยคำใด",
        reason: "ลดคำซ้ำ",
        findings: [{ category: "repetition", confidence: "possible", reason: "คำซ้ำ", translation_quote: "รออย่างเงียบเชียบ", related: [] }]
      }
    ]
  });

  harness.sceneRun.click();
  await new Promise((resolve) => setImmediate(resolve));

  const [first, second] = getSuggestionCards(harness.sceneFindings);
  first.accept.click();
  assert.equal(second.accept.disabled, false);

  // Manual edit on another paragraph in the same scene invalidates remaining suggestions
  harness.f3.value = "เสียงฝีเท้าก้องใกล้เข้ามา";
  harness.f3.dispatchEvent(new Event("input", { bubbles: true }));

  assert.equal(second.accept.disabled, true);
  assert.match(second.note.textContent, /ข้อความในฉากเปลี่ยนแล้ว/);
  assert.equal(first.accept.disabled, true);
  assert.match(first.note.textContent, /นำข้อเสนอไปใส่ในช่องแก้ไขแล้ว/);

  // Reverting the manual edit restores eligibility for unaccepted suggestion
  harness.f3.value = "เสียงฝีเท้าดังใกล้เข้ามา";
  harness.f3.dispatchEvent(new Event("input", { bubbles: true }));
  assert.equal(second.accept.disabled, false);
  assert.equal(second.note.textContent, "");
});
