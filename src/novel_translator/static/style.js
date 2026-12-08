(() => {
  const el = (id) => document.getElementById(id);
  let version = 0, ready = false, dirty = false;
  const message = (text) => { el("styleStatus").textContent = text; };
  const changed = () => { dirty = true; message("ยังไม่ได้บันทึกสำนวน กดอนุมัติและบันทึกเพื่อใช้แปลครั้งถัดไป"); };
  function add(source = "", thai = "") {
    if (!ready || el("styleFields").disabled) { message("รอโหลดหรือบันทึกสำนวนให้เสร็จก่อน"); return; }
    if (el("styleExamples").children.length >= 5) { message("เพิ่มได้สูงสุด 5 ตัวอย่าง ลบตัวอย่างเดิมก่อน"); return; }
    if (source.length > 1500 || thai.length > 1500) { message("ย่อหน้านี้ยาวเกิน 1,500 ตัวอักษร กรุณาเพิ่มตัวอย่างสั้นด้วยตนเอง"); return; }
    const pair = document.createElement("div");
    pair.className = "style-example";
    for (const [key, title, value] of [["source", "ต้นฉบับอังกฤษ", source], ["thai", "คำแปลไทยที่ต้องการใช้เป็นตัวอย่าง", thai]]) {
      const label = document.createElement("label");
      label.textContent = title;
      const field = document.createElement("textarea");
      field.dataset.key = key;
      field.maxLength = 1500;
      field.required = true;
      field.value = value;
      label.append(field);
      pair.append(label);
    }
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "ลบตัวอย่างนี้";
    remove.addEventListener("click", () => { pair.remove(); changed(); });
    pair.append(remove);
    el("styleExamples").append(pair);
    changed();
  }
  window.addStyleExample = (source, thai) => {
    el("stylePanel").open = true;
    add(source, thai);
    el("stylePanel").scrollIntoView({ behavior: "smooth" });
  };
  el("styleAdd").addEventListener("click", () => add());
  el("styleForm").addEventListener("input", changed);
  el("styleForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const examples = [...el("styleExamples").children].map((pair) => Object.fromEntries(
      [...pair.querySelectorAll("textarea")].map((field) => [field.dataset.key, field.value])));
    el("styleFields").disabled = true;
    message("กำลังบันทึก…");
    try {
      const response = await fetch("api/style", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ guide: el("styleGuide").value, examples, version }) });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      version = data.version;
      dirty = false;
      message("บันทึกสำนวนและอนุมัติตัวอย่างแล้ว ใช้กับงานแปลครั้งถัดไป");
    } catch (error) { message(error.message); }
    finally { el("styleFields").disabled = false; }
  });
  window.addEventListener("beforeunload", (event) => { if (dirty) event.preventDefault(); });
  let loading = false;
  function getRetryButton() {
    let button = el("styleRetry");
    if (!button && el("styleForm")) {
      button = document.createElement("button");
      button.id = "styleRetry";
      button.type = "button";
      button.textContent = "ลองโหลดสำนวนอีกครั้ง";
      button.hidden = true;
      el("styleForm").append(button);
    }
    return button;
  }
  const retryButton = getRetryButton();
  async function loadStyle() {
    if (loading) return;
    loading = true;
    if (retryButton) {
      retryButton.hidden = true;
      retryButton.disabled = true;
    }
    message("กำลังโหลดสำนวน…");
    try {
      const response = await fetch("api/style");
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "โหลดสำนวนไม่สำเร็จ");
      ready = true;
      el("styleFields").disabled = false;
      version = data.version;
      el("styleGuide").value = data.guide;
      const examplesEl = el("styleExamples");
      if (typeof examplesEl.replaceChildren === "function") examplesEl.replaceChildren();
      else examplesEl.innerHTML = "";
      data.examples.forEach((example) => add(example.source, example.thai));
      dirty = false;
      if (retryButton) retryButton.hidden = true;
      message("เลือกแนวสำนวนและตัวอย่าง แล้วกดอนุมัติและบันทึก");
    } catch (error) {
      ready = false;
      el("styleFields").disabled = true;
      message(error?.message || "โหลดสำนวนไม่สำเร็จ");
      if (retryButton) {
        retryButton.hidden = false;
        retryButton.disabled = false;
      }
    } finally {
      loading = false;
    }
  }
  if (retryButton) retryButton.addEventListener("click", () => { loadStyle(); });
  loadStyle();
})();
