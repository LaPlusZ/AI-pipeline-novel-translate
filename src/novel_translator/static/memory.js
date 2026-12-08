const memory = (id) => document.getElementById(id);
const memoryForm = memory("memoryForm");
let selectedOriginal = null;
let selectedSnapshot = null;
function voiceRule(rule = {}) {
  if (memory("voiceRules").children.length >= 10) return;
  const row = document.createElement("div"); row.className = "voice-rule";
  for (const [key, title] of [["counterpart", "เมื่อพูดกับ"], ["self", "แทนตัวเองว่า"], ["other", "เรียกอีกฝ่ายว่า"], ["tone", "น้ำเสียง"], ["start", "เริ่มตอน"], ["end", "ถึงตอน (ว่าง = ต่อไป)"]]) {
    const label = document.createElement("label"); label.textContent = title;
    const field = document.createElement("input"); field.dataset.key = key;
    if (["start", "end"].includes(key)) { field.type = "number"; field.min = "1"; field.step = "1"; }
    else field.maxLength = 255;
    field.required = ["counterpart", "start"].includes(key);
    field.value = rule[key] ?? (key === "start" ? 1 : "");
    label.append(field); row.append(label);
  }
  const remove = document.createElement("button"); remove.type = "button"; remove.textContent = "ลบกฎ";
  remove.addEventListener("click", () => row.remove()); row.append(remove); memory("voiceRules").append(row);
}
function showVoice(kind) {
  memory("glossaryFields").hidden = kind !== "glossary";
  memory("voiceFields").hidden = kind !== "character";
  memory("voiceFields").querySelectorAll("input, textarea, button").forEach((field) => { field.disabled = kind !== "character"; });
}
memory("voiceAdd").addEventListener("click", () => voiceRule());

function memoryData(includeGuard = false) {
  const kind = memory("memoryKind").value;
  const payload = {
    kind,
    original: memory("memoryOriginal").value.trim(),
    thai: memory("memoryThai").value.trim(),
    aliases: kind === "character"
      ? memory("memoryAliases").value.split(",").map((part) => part.trim()).filter(Boolean) : [],
    approved: memory("memoryApproved").checked,
    ...(kind === "character" ? {
      voice: memory("memoryVoice").value,
      voice_rules: [...memory("voiceRules").children].map((row) => Object.fromEntries(
        [...row.querySelectorAll("input")].map((field) => [field.dataset.key,
          ["start", "end"].includes(field.dataset.key) ? (field.value ? Number(field.value) : null) : field.value])))
    } : { use_when: memory("glossaryUse").value, avoid_when: memory("glossaryAvoid").value })
  };
  if (includeGuard) {
    if (selectedOriginal === null) {
      payload.create_only = true;
    } else if (selectedSnapshot !== null) {
      payload.expected = selectedSnapshot;
      payload.expected_thai = selectedSnapshot.thai;
      payload.expected_approved = selectedSnapshot.approved;
    }
  }
  return payload;
}
function snapshotFor(kind, item) {
  return kind === "character"
    ? {
        thai: item.thai || "",
        approved: Boolean(item.approved),
        aliases: [...(item.aliases || [])],
        voice: item.voice || "",
        voice_rules: (item.voice_rules || []).map((rule) => ({ ...rule }))
      }
    : {
        thai: item.thai || "",
        approved: Boolean(item.approved),
        use_when: item.use_when || "",
        avoid_when: item.avoid_when || ""
      };
}
function clearMemory() {
  memoryForm.reset();
  memory("voiceRules").replaceChildren();
  showVoice("character");
  selectedOriginal = null;
  selectedSnapshot = null;
  memory("memoryOriginal").readOnly = false;
  memory("memoryExamples").replaceChildren();
  memory("memoryStatus").textContent = "";
  memory("aliasesLabel").hidden = false;
}
function selectMemory(kind, item) {
  clearMemory();
  memory("memoryKind").value = kind;
  memory("memoryOriginal").value = kind === "character" ? item.name : item.term;
  memory("memoryThai").value = item.thai;
  memory("memoryAliases").value = (item.aliases || []).join(", ");
  memory("memoryVoice").value = item.voice || "";
  memory("glossaryUse").value = item.use_when || "";
  memory("glossaryAvoid").value = item.avoid_when || "";
  (item.voice_rules || []).forEach(voiceRule);
  showVoice(kind);
  memory("memoryApproved").checked = item.approved;
  memory("memoryOriginal").readOnly = true;
  selectedOriginal = memory("memoryOriginal").value;
  selectedSnapshot = snapshotFor(kind, item);
  memory("aliasesLabel").hidden = kind !== "character";
}
async function loadMemory() {
  const data = await jsonResponse(await fetch("api/memory"));
  for (const [kind, id] of [["character", "characters"], ["glossary", "glossary"]]) {
    const list = memory(id);
    const fragment = document.createDocumentFragment();
    for (const item of data[id]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "memory-item";
      button.textContent = `${kind === "character" ? item.name : item.term} → ${item.thai || "—"}${item.approved ? " ✓" : " (รออนุมัติ)"}`;
      button.title = `พบครั้งแรกในตอนที่ ${item.source_chapter}`;
      button.addEventListener("click", () => selectMemory(kind, item));
      fragment.append(button);
    }
    list.replaceChildren(fragment);
  }
  return data;
}
async function sendMemory(path, includeGuard = false) {
  const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(memoryData(includeGuard)) });
  return jsonResponse(response);
}
memory("memoryKind").addEventListener("change", () => {
  const kind = memory("memoryKind").value;
  clearMemory();
  memory("memoryKind").value = kind;
  memory("aliasesLabel").hidden = kind !== "character";
  showVoice(kind);
});
memory("memoryNew").addEventListener("click", clearMemory);
memory("memoryPreview").addEventListener("click", async () => {
  if (!memoryForm.reportValidity()) return;
  const output = memory("memoryExamples");
  output.replaceChildren();
  try {
    const data = await sendMemory("api/memory/preview");
    memory("memoryStatus").textContent = data.note;
    for (const item of data.examples) {
      const block = document.createElement("div");
      block.className = "example";
      const before = document.createElement("span");
      before.textContent = item.before;
      const after = document.createElement("strong");
      after.textContent = `→ ${item.after}`;
      block.append(before, after);
      output.append(block);
    }
    if (!data.examples.length && memoryData().kind === "character") output.textContent = "ไม่พบชื่อที่ต้องแทนในคำแปลปัจจุบัน";
  } catch (error) { memory("memoryStatus").textContent = error.message; }
});
memoryForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (selectedOriginal && selectedOriginal !== memory("memoryOriginal").value) return;
  const submitted = memoryData(true);
  try {
    await sendMemory("api/memory", true);
    const loaded = await loadMemory();
    const bucket = submitted.kind === "character" ? loaded.characters : loaded.glossary;
    const savedItem = bucket.find((item) => (submitted.kind === "character" ? item.name : item.term) === submitted.original);
    if (savedItem) {
      selectedOriginal = submitted.original;
      selectedSnapshot = snapshotFor(submitted.kind, savedItem);
      memory("memoryOriginal").readOnly = true;
    }
    memory("memoryStatus").textContent = submitted.kind === "glossary"
      ? "บันทึกแล้ว · ใช้ศัพท์และเงื่อนไขกับงานแปลและตรวจครั้งถัดไป"
      : "บันทึกแล้ว · export อีกครั้งเพื่ออัปเดตไฟล์อ่าน";
    memory("memoryExamples").replaceChildren();
  } catch (error) { memory("memoryStatus").textContent = error.message; }
});
loadMemory().catch((error) => { memory("memoryStatus").textContent = error.message; });
