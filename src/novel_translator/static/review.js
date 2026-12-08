const select = document.getElementById("chapterSelect");
const prevButton = document.getElementById("prevChapter");
const nextButton = document.getElementById("nextChapter");
const paragraphs = document.getElementById("paragraphs");
const status = document.getElementById("status");
let requestNumber = 0;
let chapters = [];
let currentChapter = null;
let saving = 0;
let checking = 0;
window.isChecking = () => checking > 0;
window.setChecking = (delta) => { checking = Math.max(0, checking + delta); };
const hasUnsaved = () => [...paragraphs.querySelectorAll("textarea")]
  .some((field) => !field.disabled && field.value !== field.dataset.saved);

function updateChapterNav() {
  const index = chapters.indexOf(currentChapter);
  if (prevButton) prevButton.disabled = index <= 0;
  if (nextButton) nextButton.disabled = index < 0 || index >= chapters.length - 1;
}

function syncChapterUrl(number) {
  if (typeof history === "undefined" || typeof history.replaceState !== "function") return;
  const params = new URLSearchParams(typeof location !== "undefined" ? location.search : "");
  params.set("chapter", String(number));
  history.replaceState(null, "", `?${params.toString()}`);
}

function canSwitchChapter() {
  if (saving || checking) {
    if (currentChapter !== null) select.value = String(currentChapter);
    status.textContent = saving ? "รอบันทึกให้เสร็จก่อนเปลี่ยนตอน" : "รอการตรวจปัจจุบันให้เสร็จก่อนเปลี่ยนตอน";
    return false;
  }
  if (hasUnsaved() && !confirm("มีคำแปลที่ยังไม่ได้บันทึก ต้องการเปลี่ยนตอนหรือไม่?")) {
    if (currentChapter !== null) select.value = String(currentChapter);
    return false;
  }
  return true;
}

function stepChapter(delta) {
  const index = chapters.indexOf(currentChapter);
  const target = index >= 0 ? chapters[index + delta] : undefined;
  if (target === undefined) return;
  if (!canSwitchChapter()) return;
  loadChapter(target);
}

async function jsonResponse(response) {
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "โหลดข้อมูลไม่สำเร็จ");
  return data;
}

async function loadChapter(number) {
  const request = ++requestNumber;
  status.textContent = `กำลังโหลดตอนที่ ${number}…`;
  try {
    const data = await jsonResponse(await fetch(`api/review/${number}`));
    if (request !== requestNumber) return;
    const fragment = document.createDocumentFragment();
    for (const item of data.paragraphs) {
      const pair = document.createElement("section");
      pair.className = "pair";
      pair.id = `paragraph-${item.id}`;
      const source = document.createElement("p");
      source.className = "source";
      source.textContent = item.source;
      const translation = document.createElement("div");
      translation.className = "translation";
      const field = document.createElement("textarea");
      field.value = item.translation ?? "";
      field.dataset.paragraphId = item.id;
      field.dataset.saved = field.value;
      field.setAttribute("aria-label", `คำแปลย่อหน้า ${item.id}`);
      if (item.translation === null) {
        field.disabled = true;
        field.placeholder = "ยังไม่ได้แปลย่อหน้านี้";
      }
      const actions = document.createElement("div");
      actions.className = "actions";
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "บันทึก";
      button.disabled = item.translation === null;
      const note = document.createElement("span");
      note.className = "note";
      const historyButton = document.createElement("button");
      historyButton.type = "button";
      historyButton.textContent = "ประวัติ / ย้อนกลับ";
      historyButton.disabled = item.translation === null;
      const history = document.createElement("div");
      history.className = "history";
      historyButton.addEventListener("click", async () => {
        if (history.childNodes.length) { history.replaceChildren(); return; }
        try {
          const data = await jsonResponse(await fetch(`api/review/${number}/${item.id}`));
          if (!data.revisions.length) { history.textContent = "ยังไม่มีประวัติการแก้"; return; }
          for (const revision of data.revisions) {
            const entry = document.createElement("div");
            entry.className = "revision";
            const label = document.createElement("span");
            label.textContent = `${new Date(revision.at).toLocaleString("th-TH")} · ${revision.previous.slice(0, 90)}`;
            const restore = document.createElement("button");
            restore.type = "button";
            restore.textContent = "คืนข้อความนี้";
            restore.addEventListener("click", async () => {
              if (field.disabled || checking) {
                if (checking) note.textContent = "รอการตรวจปัจจุบันให้เสร็จก่อนย้อนกลับ";
                return;
              }
              if (field.value !== item.translation && !confirm("ข้อความที่ยังไม่ได้บันทึกจะหายไป ย้อนกลับหรือไม่?")) return;
              saving++;
              restore.disabled = true;
              try {
                const result = await jsonResponse(await fetch(`api/review/${number}/${item.id}/restore`, {
                  method: "POST", headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ revision_id: revision.id, expected: item.translation })
                }));
                item.translation = result.text;
                field.value = result.text;
                field.dataset.saved = result.text;
                button.disabled = true;
                note.textContent = "คืนข้อความแล้ว";
                note.classList.remove("error");
                history.replaceChildren();
              } catch (error) {
                note.textContent = error.message;
                note.classList.add("error");
              } finally { saving--; restore.disabled = false; }
            });
            entry.append(label, restore);
            history.append(entry);
          }
        } catch (error) { history.textContent = error.message; }
      });
      field.addEventListener("input", () => {
        button.disabled = item.translation === null || field.value === item.translation;
        note.textContent = field.value === item.translation ? "" : "ยังไม่ได้บันทึก";
        note.classList.remove("error");
      });
      button.addEventListener("click", async () => {
        if (checking) {
          note.textContent = "รอการตรวจปัจจุบันให้เสร็จก่อนบันทึก";
          return;
        }
        saving++;
        button.disabled = true;
        field.disabled = true;
        note.textContent = "กำลังบันทึก…";
        try {
          const result = await jsonResponse(await fetch(`api/review/${number}/${item.id}`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: field.value, expected: item.translation })
          }));
          item.translation = result.text;
          field.value = result.text;
          field.dataset.saved = result.text;
          note.textContent = "บันทึกแล้ว";
          note.classList.remove("error");
        } catch (error) {
          note.textContent = error.message;
          note.classList.add("error");
        } finally {
          saving--;
          field.disabled = false;
          button.disabled = field.value === item.translation;
        }
      });
      const exampleButton = document.createElement("button");
      exampleButton.type = "button";
      exampleButton.textContent = "ใช้เป็นตัวอย่างสำนวน";
      exampleButton.disabled = item.translation === null;
      exampleButton.addEventListener("click", () => {
        if (window.addStyleExample) window.addStyleExample(item.source, field.value);
      });
      actions.append(button, historyButton, exampleButton, note);
      translation.append(field, actions, history);
      if (item.translation !== null) translation.append(window.revisionTools({
        number, item, field,
        busy: (active) => {
          checking = Math.max(0, checking + (active ? 1 : -1));
          field.disabled = active;
          historyButton.disabled = active;
          button.disabled = active || field.value === item.translation;
        }
      }));
      pair.append(source, translation);
      fragment.append(pair);
    }
    paragraphs.replaceChildren(fragment);
    currentChapter = number;
    select.value = String(number);
    updateChapterNav();
    syncChapterUrl(number);
    if (window.setQualityChapter) window.setQualityChapter(number, data.paragraphs);
    if (window.setSceneChapter) window.setSceneChapter(number, data.paragraphs, data.scenes);
    status.textContent = `ตอนที่ ${number} · ${data.paragraphs.length} ย่อหน้า`;
  } catch (error) {
    if (request === requestNumber) {
      if (currentChapter !== null) select.value = String(currentChapter);
      updateChapterNav();
      status.textContent = error.message;
    }
  }
}

select.addEventListener("change", () => {
  if (!canSwitchChapter()) return;
  loadChapter(Number(select.value));
});
if (prevButton) prevButton.addEventListener("click", () => stepChapter(-1));
if (nextButton) nextButton.addEventListener("click", () => stepChapter(1));
window.addEventListener("beforeunload", (event) => {
  if (saving || hasUnsaved()) event.preventDefault();
});
fetch("api/review.json").then(jsonResponse).then((data) => {
  document.getElementById("bookTitle").textContent = data.book;
  chapters = Array.isArray(data.chapters) ? data.chapters : [];
  for (const number of chapters) {
    const option = document.createElement("option");
    option.value = number;
    option.textContent = `ตอนที่ ${number}`;
    select.append(option);
  }
  updateChapterNav();
  if (chapters.length) {
    const raw = typeof location !== "undefined" ? new URLSearchParams(location.search).get("chapter") : null;
    const requested = raw !== null && /^\d+$/.test(raw) ? Number(raw) : NaN;
    const initial = chapters.includes(requested) ? requested : chapters[0];
    loadChapter(initial);
  } else {
    status.textContent = "ยังไม่มีตอนในเล่มนี้";
  }
}).catch((error) => { status.textContent = error.message; });
