const $ = (id) => document.getElementById(id);
let chapters = [];
let sections = [];
let titles = {};
let readChapters = new Set();
let current = null;
let pendingChapter = null;
let book = "";
let scrollTimer;
let syncTimer;
let searchTimer;
let syncAvailable = false;
let syncPending = [];
let syncFlushing = false;
let remotePosition = null;
let lastSyncTimestamp = 0;
let loadSeq = 0;
let userNavigated = false;
let userScrolled = false;
let initialDirect = false;
let programmaticScrollTarget = null;
let tocRendered = false;
let activeTocChapter = null;
const BOOTSTRAP_CHUNK = 500;
const SEARCH_DEBOUNCE_MS = 150;
const openGroups = new Map();
const tocButtons = new Map();
const tocGroups = new Map();

function saved(key, fallback) {
  try { return localStorage.getItem(key) ?? fallback; } catch { return fallback; }
}
function remember(key, value) {
  try { localStorage.setItem(key, String(value)); } catch { /* private mode */ }
}
function storageKey(part) { return `novel-reader:${book}:${part}`; }
function nextTimestamp() {
  lastSyncTimestamp = Math.max(Date.now(), lastSyncTimestamp + 1);
  remember(storageKey("updated-at"), lastSyncTimestamp);
  return lastSyncTimestamp;
}
async function syncRequest(method, data, { keepalive = false } = {}) {
  const url = `/api/sync${method === "GET" ? `?book=${encodeURIComponent(book)}` : ""}`;
  const init = method === "GET"
    ? undefined
    : {
        method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ book, ...data }),
        ...(keepalive ? { keepalive: true } : {})
      };
  const response = await fetch(url, init);
  if (!response.ok) {
    const error = new Error(`sync ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}
function enqueueSync(data) {
  const payload = data.type === "position"
    ? { ...data, updated_at: data.updated_at ?? nextTimestamp() }
    : data;
  if (payload.type === "position") syncPending = syncPending.filter((item, index) =>
    (syncFlushing && index === 0) || item.type !== "position");
  syncPending.push(payload);
  remember(storageKey("sync-pending"), JSON.stringify(syncPending));
  return payload;
}
async function flushSync({ keepalive = false } = {}) {
  if (!syncAvailable) return;
  if (syncFlushing) {
    if (keepalive && syncPending.length) {
      syncRequest("POST", syncPending[syncPending.length - 1], { keepalive: true }).catch(() => {});
    }
    return;
  }
  syncFlushing = true;
  try {
    while (syncPending.length) {
      try {
        await syncRequest("POST", syncPending[0], { keepalive });
      } catch (error) {
        if (error?.status === 400 || error?.status === 413) {
          syncPending.shift();
          remember(storageKey("sync-pending"), JSON.stringify(syncPending));
          continue;
        }
        throw error;
      }
      syncPending.shift();
      remember(storageKey("sync-pending"), JSON.stringify(syncPending));
    }
    $("syncStatus").textContent = "ตำแหน่งอ่านและอ่านจบซิงก์แล้ว";
  } catch {
    $("syncStatus").textContent = "รอซิงก์เมื่อเชื่อมต่อได้";
  } finally { syncFlushing = false; }
}
function queueSync(data) {
  if (!syncAvailable) return;
  enqueueSync(data);
  flushSync();
}
function flushOnHide() {
  if (current === null) return;
  const hadPendingScroll = scrollTimer !== undefined;
  const hadPendingSync = syncTimer !== undefined;
  if (hadPendingScroll) {
    clearTimeout(scrollTimer);
    scrollTimer = undefined;
  }
  if (hadPendingSync) {
    clearTimeout(syncTimer);
    syncTimer = undefined;
  }
  const pos = Math.round(scrollY);
  if (hadPendingScroll || hadPendingSync) {
    remember(storageKey(`scroll:${current}`), pos);
  }
  if (!syncAvailable) return;
  if (hadPendingScroll || hadPendingSync) {
    enqueueSync({ type: "position", chapter: current, scroll: pos });
  }
  if (syncPending.length) {
    flushSync({ keepalive: true });
  }
}
async function initializeSync() {
  let remote;
  try { remote = await syncRequest("GET"); }
  catch { return false; }
  syncAvailable = true;
  setInterval(flushSync, 10000);
  const remoteUpdatedAt = Number(remote.updated_at) || 0;
  lastSyncTimestamp = Math.max(Number(saved(storageKey("updated-at"), 0)) || 0, remoteUpdatedAt);
  try {
    const pending = JSON.parse(saved(storageKey("sync-pending"), "[]"));
    syncPending = Array.isArray(pending) ? pending.filter((item) => item && ["position", "read"].includes(item.type)) : [];
  } catch { syncPending = []; }
  if (!remote.initialized) {
    const previous = Number(saved(storageKey("chapter"), 0));
    const chapter = chapters.includes(previous) ? previous : chapters[0];
    if (chapter) {
      const allRead = [...readChapters];
      const scroll = Number(saved(storageKey(`scroll:${chapter}`), 0)) || 0;
      const updatedAt = nextTimestamp();
      try {
        for (let offset = 0; offset < Math.max(allRead.length, 1); offset += BOOTSTRAP_CHUNK) {
          await syncRequest("POST", {
            type: "bootstrap",
            chapter,
            scroll,
            updated_at: updatedAt,
            read: allRead.slice(offset, offset + BOOTSTRAP_CHUNK)
          });
        }
      } catch { $("syncStatus").textContent = "รอซิงก์เมื่อเชื่อมต่อได้"; return false; }
    }
  } else if (syncPending.length) {
    syncPending = syncPending.filter((item) =>
      item.type !== "position" || (Number(item.updated_at) || 0) >= remoteUpdatedAt);
    remember(storageKey("sync-pending"), JSON.stringify(syncPending));
  }
  await flushSync();
  if (syncPending.length) return false;
  try { remote = await syncRequest("GET"); } catch { return false; }
  lastSyncTimestamp = Math.max(lastSyncTimestamp, Number(remote.updated_at) || 0);
  remember(storageKey("updated-at"), lastSyncTimestamp);
  readChapters = new Set(remote.read.filter((number) => chapters.includes(number)));
  remember(storageKey("read"), JSON.stringify([...readChapters]));
  if (chapters.includes(remote.chapter)) {
    remotePosition = remote.chapter;
    remember(storageKey(`scroll:${remote.chapter}`), remote.scroll);
  }
  $("syncStatus").textContent = "ตำแหน่งอ่านและอ่านจบซิงก์แล้ว";
  return true;
}
function chapterLabel(number) {
  return `ตอนที่ ${number}${titles[number]?.title ? ` · ${titles[number].title}` : ""}`;
}
function updateReadState() {
  const read = readChapters.has(current);
  $("markReadButton").setAttribute("aria-pressed", String(read));
  $("markReadButton").textContent = read ? "✓ อ่านจบแล้ว · กดเพื่อยกเลิก" : "ทำเครื่องหมายว่าอ่านจบแล้ว";
  $("chapterCount").textContent = `${readChapters.size} / ${chapters.length} ตอนที่อ่านจบ`;
}
function closeDrawer() {
  document.body.classList.remove("drawer-open");
  $("menuButton").setAttribute("aria-expanded", "false");
}
function updateTocCurrent() {
  if (!tocRendered) return;
  if (activeTocChapter !== null && activeTocChapter !== current) {
    tocButtons.get(activeTocChapter)?.removeAttribute?.("aria-current");
  }
  if (current !== null) {
    tocButtons.get(current)?.setAttribute("aria-current", "page");
  }
  activeTocChapter = current;
}
function updateTocRead(number) {
  if (!tocRendered) return;
  const button = tocButtons.get(number);
  if (!button) return;
  if (readChapters.has(number)) button.classList.add("is-read");
  else button.classList.remove("is-read");
}
function updateTocState() {
  if (!tocRendered) return;
  for (const [number, button] of tocButtons) {
    if (readChapters.has(number)) button.classList.add("is-read");
    else button.classList.remove("is-read");
  }
  updateTocCurrent();
}
function renderList() {
  const query = $("search").value.trim().toLowerCase();
  const fragment = document.createDocumentFragment();
  tocButtons.clear();
  tocGroups.clear();
  let count = 0;
  for (const section of sections) {
    const titleMatches = section.title.toLowerCase().includes(query);
    const visible = section.chapters.filter((number) => titleMatches || chapterLabel(number).toLowerCase().includes(query));
    if (!visible.length) continue;
    count += visible.length;
    const group = document.createElement("details");
    group.className = "chapter-group";
    group.open = query ? true : (openGroups.get(section.id) ?? false);
    const heading = document.createElement("summary");
    const title = document.createElement("span");
    title.className = "group-title";
    title.textContent = section.title;
    const size = document.createElement("span");
    size.className = "group-size";
    size.textContent = `${visible.length} ตอน`;
    heading.append(title, size);
    group.append(heading);
    const items = document.createElement("div");
    items.className = "group-items";
    for (const number of visible) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "chapter-link";
      button.dataset.chapter = String(number);
      button.textContent = chapterLabel(number);
      if (readChapters.has(number)) button.classList.add("is-read");
      if (number === current) button.setAttribute("aria-current", "page");
      button.addEventListener("click", () => loadChapter(number));
      tocButtons.set(number, button);
      items.append(button);
    }
    group.append(items);
    group.addEventListener("toggle", () => {
      if (!$("search").value.trim()) openGroups.set(section.id, group.open);
    });
    tocGroups.set(section.id, group);
    fragment.append(group);
  }
  tocRendered = true;
  activeTocChapter = current;
  $("filteredCount").textContent = `${count}`;
  $("chapterList").replaceChildren(fragment);
}
function updateNavigation() {
  const index = chapters.indexOf(current);
  const previous = chapters[index - 1];
  const next = chapters[index + 1];
  $("previousButton").disabled = previous === undefined;
  $("nextButton").disabled = next === undefined;
  $("previousLabel").textContent = previous === undefined ? "—" : `ตอนที่ ${previous}`;
  $("nextLabel").textContent = next === undefined ? "—" : `ตอนที่ ${next}`;
  $("previousButton").onclick = () => previous !== undefined && loadChapter(previous);
  $("nextButton").onclick = () => next !== undefined && loadChapter(next);
  $("chapterPosition").textContent = `ตอนที่ ${index + 1} จาก ${chapters.length}`;
}
function updateProgressBar() {
  const available = document.documentElement.scrollHeight - innerHeight;
  const percent = available > 0 ? Math.min(100, scrollY / available * 100) : 0;
  $("progress").style.width = `${percent}%`;
}
function scrollToInstant(top) {
  const target = Math.max(0, Number(top) || 0);
  programmaticScrollTarget = target;
  window.scrollTo({ top: target, behavior: "instant" });
  updateProgressBar();
}
async function loadChapter(number, options = false) {
  if (!chapters.includes(number)) return;
  const restore = typeof options === "object" && options !== null ? Boolean(options.restore) : Boolean(options);
  const userAction = typeof options === "object" && options !== null ? (options.userAction ?? !restore) : !restore;
  if (userAction) userNavigated = true;
  const seq = ++loadSeq;
  pendingChapter = number;
  clearTimeout(scrollTimer);
  scrollTimer = undefined;
  clearTimeout(syncTimer);
  syncTimer = undefined;
  const response = await fetch(`api/chapter/${number}.txt`);
  if (seq !== loadSeq) return;
  if (!response.ok) {
    $("chapterContent").textContent = "เปิดตอนนี้ไม่สำเร็จ ลองเลือกตอนอีกครั้ง";
    return;
  }
  const text = await response.text();
  if (seq !== loadSeq) return;
  const parts = text.trim().split(/\n\s*\n/).map((part) => part.trim()).filter(Boolean);
  if (/^บทที่\s*\d+\s*$/.test(parts[0] || "")) parts.shift();
  if (parts[0] === titles[number]?.line) parts.shift();
  const fragment = document.createDocumentFragment();
  for (const part of parts) {
    const paragraph = document.createElement("p");
    paragraph.textContent = part;
    fragment.append(paragraph);
  }
  $("chapterContent").replaceChildren(fragment);
  current = number;
  pendingChapter = null;
  $("chapterHeading").textContent = chapterLabel(number);
  $("chapterIntro").textContent = `เรื่อง ${book.replaceAll("_", " ")}`;
  $("toolbarChapter").textContent = `ตอนที่ ${number}`;
  document.title = `${chapterLabel(number)} · ${book.replaceAll("_", " ")}`;
  history.replaceState(null, "", `?chapter=${number}`);
  remember(storageKey("chapter"), number);
  if (!restore) queueSync({ type: "position", chapter: number, scroll: 0 });
  const section = sections.find((item) => item.chapters.includes(number));
  if (section && !restore) {
    openGroups.set(section.id, true);
    const group = tocGroups.get(section.id);
    if (group) group.open = true;
  }
  if (!tocRendered) renderList();
  else updateTocCurrent();
  updateNavigation();
  updateReadState();
  closeDrawer();
  const targetScroll = restore ? (Number(saved(storageKey(`scroll:${number}`), 0)) || 0) : 0;
  scrollToInstant(targetScroll);
}
function updateProgress() {
  updateProgressBar();
  if (current === null) return;
  if (programmaticScrollTarget !== null) {
    const expected = programmaticScrollTarget;
    programmaticScrollTarget = null;
    if (Math.abs(scrollY - expected) <= 2) return;
  }
  userScrolled = true;
  clearTimeout(scrollTimer);
  scrollTimer = setTimeout(() => {
    scrollTimer = undefined;
    remember(storageKey(`scroll:${current}`), Math.round(scrollY));
  }, 250);
  clearTimeout(syncTimer);
  syncTimer = setTimeout(() => {
    syncTimer = undefined;
    queueSync({ type: "position", chapter: current, scroll: Math.round(scrollY) });
  }, 2000);
}
function setFont(size) {
  const next = Math.max(17, Math.min(30, size));
  document.documentElement.style.setProperty("--reading-size", `${next}px`);
  remember("novel-reader:font", next);
}
function setTheme(theme) {
  document.body.dataset.theme = theme;
  $("themeButton").textContent = theme === "dark" ? "☀" : "☾";
  remember("novel-reader:theme", theme);
}

$("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(renderList, SEARCH_DEBOUNCE_MS);
});
$("fontDown").addEventListener("click", () => setFont(parseInt(saved("novel-reader:font", 21), 10) - 2));
$("fontUp").addEventListener("click", () => setFont(parseInt(saved("novel-reader:font", 21), 10) + 2));
$("themeButton").addEventListener("click", () => setTheme(document.body.dataset.theme === "dark" ? "light" : "dark"));
$("markReadButton").addEventListener("click", () => {
  if (current === null) return;
  if (readChapters.has(current)) readChapters.delete(current);
  else readChapters.add(current);
  remember(storageKey("read"), JSON.stringify([...readChapters]));
  queueSync({ type: "read", chapter: current, read: readChapters.has(current) });
  updateReadState();
  updateTocRead(current);
});
$("menuButton").addEventListener("click", () => {
  const open = document.body.classList.toggle("drawer-open");
  $("menuButton").setAttribute("aria-expanded", String(open));
});
$("scrim").addEventListener("click", closeDrawer);
window.addEventListener("scroll", updateProgress, { passive: true });
window.addEventListener("resize", updateProgress);
window.addEventListener("pagehide", flushOnHide);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") flushOnHide();
});
function isEditableTarget(node) {
  if (!node) return false;
  if (node.isContentEditable || node.contentEditable === "true") return true;
  const tag = typeof node.tagName === "string" ? node.tagName.toUpperCase() : "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (typeof HTMLInputElement !== "undefined" && node instanceof HTMLInputElement) return true;
  return false;
}
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeDrawer();
  if (event.key === "/" && !event.altKey && !event.ctrlKey && !event.metaKey
      && !isEditableTarget(event.target) && !isEditableTarget(document.activeElement)
      && document.activeElement !== $("search")) {
    event.preventDefault();
    $("search").focus();
  }
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  if (isEditableTarget(event.target) || isEditableTarget(document.activeElement)) return;
  const index = chapters.indexOf(current);
  if (event.key === "ArrowLeft" && index > 0) loadChapter(chapters[index - 1]);
  if (event.key === "ArrowRight" && index < chapters.length - 1) loadChapter(chapters[index + 1]);
});

setFont(parseInt(saved("novel-reader:font", 21), 10) || 21);
setTheme(saved("novel-reader:theme", "light"));
fetch("api/chapters.json").then(async (response) => {
  if (!response.ok) throw new Error(await response.text());
  return response.json();
}).then((data) => {
  book = data.book;
  chapters = data.chapters;
  sections = data.sections;
  titles = data.titles || {};
  try {
    const stored = JSON.parse(saved(storageKey("read"), "[]"));
    readChapters = new Set(Array.isArray(stored) ? stored.filter((number) => chapters.includes(number)) : []);
  } catch { readChapters = new Set(); }
  $("bookTitle").textContent = book.replaceAll("_", " ");
  $("toolbarBook").textContent = book.replaceAll("_", " ").toUpperCase();
  updateReadState();
  if (!chapters.length) {
    $("chapterHeading").textContent = "ยังไม่มีตอนที่ส่งออก";
    $("chapterIntro").textContent = "รันคำสั่ง export ก่อน แล้วเปิดหน้านี้อีกครั้ง";
    return;
  }
  const requested = Number(new URLSearchParams(location.search).get("chapter"));
  const previous = Number(saved(storageKey("chapter"), 0));
  const direct = chapters.includes(requested);
  initialDirect = direct;
  const initialChapter = direct ? requested : (chapters.includes(previous) ? previous : chapters[0]);
  renderList();
  loadChapter(initialChapter, { restore: !direct, userAction: false });
  initializeSync().then((applied) => {
    if (!applied) return;
    updateReadState();
    updateTocState();
    if (!initialDirect && !userNavigated && chapters.includes(remotePosition)) {
      const activeChapter = current ?? pendingChapter;
      if (remotePosition !== activeChapter) {
        loadChapter(remotePosition, { restore: true, userAction: false });
      } else if (current === remotePosition && !userScrolled) {
        const remoteScroll = Number(saved(storageKey(`scroll:${remotePosition}`), 0)) || 0;
        if (Math.abs(scrollY - remoteScroll) > 2) scrollToInstant(remoteScroll);
      }
    }
  });
}).catch((error) => {
  $("chapterHeading").textContent = "เชื่อมต่อเครื่องอ่านไม่สำเร็จ";
  $("chapterIntro").textContent = error.message || "ลองปิดแล้วเปิดคำสั่ง read อีกครั้ง";
});
