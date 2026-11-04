(() => {
  const el = (id) => document.getElementById(id);
  let messages = [];
  let selected = null;
  function chooseMessage() {
    selected = messages[Number(el("messageSelect").value)];
    el("messageVariants").replaceChildren();
    el("messageSource").textContent = selected?.source || "";
    el("messageThai").value = selected?.thai || "";
    el("messageApproved").checked = selected?.approved || false;
    if (!selected) return;
    for (const variant of selected.variants) {
      const card = document.createElement("div"); card.className = "example";
      const text = document.createElement("p"); text.textContent = variant.thai;
      const use = document.createElement("button"); use.type = "button";
      use.textContent = `เลือกคำแปลนี้ · พบ ${variant.count} ครั้ง`;
      use.addEventListener("click", () => { el("messageThai").value = variant.thai; });
      card.append(text, use); el("messageVariants").append(card);
    }
  }
  async function loadMessages(source) {
    el("messageFields").disabled = true;
    const data = await jsonResponse(await fetch("api/messages"));
    messages = data.messages;
    el("messageSelect").replaceChildren();
    messages.forEach((message, index) => {
      const option = document.createElement("option"); option.value = index;
      option.textContent = `${message.approved ? "✓ " : ""}${message.source.slice(0, 140)} · ${message.count} ครั้ง`;
      el("messageSelect").append(option);
    });
    const index = messages.findIndex((message) => message.source === source);
    if (index >= 0) el("messageSelect").value = index;
    chooseMessage();
    el("messageFields").disabled = !messages.length;
    el("messageStatus").textContent = messages.length ? `พบ ${messages.length} ข้อความที่ใช้ซ้ำหรือบันทึกไว้` : "ยังไม่พบข้อความระบบที่ซ้ำกัน";
  }
  el("messagesRefresh").addEventListener("click", async () => {
    el("messagesRefresh").disabled = true;
    try { await loadMessages(); }
    catch (error) { el("messageStatus").textContent = error.message; }
    finally { el("messagesRefresh").disabled = false; }
  });
  el("messageSelect").addEventListener("change", chooseMessage);
  el("messageForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!selected) return;
    const data = { source: selected.source, thai: el("messageThai").value,
      approved: el("messageApproved").checked, version: selected.version };
    el("messageFields").disabled = true; el("messagesRefresh").disabled = true;
    try {
      await jsonResponse(await fetch("api/messages", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data) }));
      await loadMessages(data.source);
      el("messageStatus").textContent = "บันทึกแล้ว ใช้กับงานแปลถัดไป";
    } catch (error) { el("messageStatus").textContent = error.message; }
    finally { el("messageFields").disabled = !messages.length; el("messagesRefresh").disabled = false; }
  });
})();
