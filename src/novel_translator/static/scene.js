(() => {
  const el = (id) => document.getElementById(id);
  let chapter = null, items = [], scenes = [], listeners = [], localChecking = 0;
  const fieldFor = (id) => document.querySelector(`textarea[data-paragraph-id="${id}"]`);
  const isChecking = () => (window.isChecking ? window.isChecking() : localChecking > 0);
  const addChecking = (delta) => {
    if (window.setChecking) window.setChecking(delta);
    else localChecking = Math.max(0, localChecking + delta);
  };
  function clear() {
    listeners.forEach(([field, listener]) => field.removeEventListener("input", listener));
    listeners = [];
    el("sceneFindings").replaceChildren();
  }
  window.setSceneChapter = (number, paragraphs, groups) => {
    chapter = number; items = paragraphs; scenes = groups;
    clear(); el("sceneSelect").replaceChildren();
    for (const [index, scene] of scenes.entries()) {
      const option = document.createElement("option"); option.value = scene.id;
      option.textContent = `ฉากที่ ${index + 1} · ${scene.paragraph_ids.length} ย่อหน้า`;
      el("sceneSelect").append(option);
    }
    el("sceneRun").disabled = !scenes.length;
    el("sceneStatus").textContent = "บันทึกคำแปลทุกย่อหน้าในฉากก่อนตรวจ";
  };
  el("sceneSelect").addEventListener("change", () => {
    clear(); el("sceneStatus").textContent = "ยังไม่ได้ตรวจฉากที่เลือก";
  });
  el("sceneRun").addEventListener("click", async () => {
    if (saving || isChecking() || hasUnsaved()) { el("sceneStatus").textContent = "บันทึกคำแปลที่แก้และรอคำขอปัจจุบันก่อนตรวจ"; return; }
    const scene = scenes.find((group) => group.id === Number(el("sceneSelect").value));
    if (!scene) return;
    const selected = items.filter((item) => scene.paragraph_ids.includes(item.id));
    if (selected.some((item) => item.translation === null)) {
      el("sceneStatus").textContent = "แปลทุกย่อหน้าในฉากนี้ให้เสร็จก่อนตรวจ"; return;
    }
    const snapshots = selected.map((item) => ({ id: item.id, expected: item.translation }));
    clear(); addChecking(1); el("sceneRun").disabled = true; el("sceneSelect").disabled = true;
    el("sceneStatus").textContent = "กำลังอ่านภาษาไทยทั้งฉากและเทียบต้นฉบับเฉพาะจุดที่พบ…";
    try {
      const data = await jsonResponse(await fetch(`api/review/${chapter}/scene-check`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scene: scene.id, paragraphs: snapshots })
      }));
      const expectedValues = new Map(snapshots.map((item) => [item.id, item.expected]));
      const acceptedIds = new Set();
      const stale = () => snapshots.some((item) => fieldFor(item.id)?.value !== expectedValues.get(item.id));
      const staleNotes = [];
      const refresh = () => {
        const changed = stale();
        staleNotes.forEach(([id, note, accept]) => {
          if (acceptedIds.has(id)) {
            accept.disabled = true;
            note.textContent = "นำข้อเสนอไปใส่ในช่องแก้ไขแล้ว ตรวจข้อความและกดบันทึก";
            return;
          }
          accept.disabled = changed;
          note.textContent = changed ? "ข้อความในฉากเปลี่ยนแล้ว บันทึกและตรวจใหม่ก่อนรับข้อเสนอ" : "";
        });
      };
      for (const suggestion of data.suggestions) {
        const card = document.createElement("section"); card.className = "quality-finding";
        const heading = document.createElement("strong"); heading.textContent = "ข้อเสนอหลังเทียบต้นฉบับ"; card.append(heading);
        const categories = { rhythm: "จังหวะ", repetition: "คำซ้ำ", dialogue: "บทสนทนา", register: "ระดับภาษา", cohesion: "ความต่อเนื่อง" };
        for (const finding of suggestion.findings) {
          const detail = document.createElement("p");
          detail.textContent = `${categories[finding.category]} · ${finding.confidence === "likely" ? "น่าสงสัยมาก" : "อาจมีปัญหา"} · ${finding.reason} · “${finding.translation_quote}”`;
          card.append(detail);
          for (const related of finding.related) {
            const evidence = document.createElement("p"); evidence.textContent = `ข้อความที่เกี่ยวข้อง · “${related.translation_quote}”`; card.append(evidence);
          }
        }
        for (const text of [`ก่อนแก้ · ${suggestion.expected}`, `ข้อเสนอ · ${suggestion.text}`, `เหตุผลหลังเทียบอังกฤษ · ${suggestion.reason}`]) {
          const p = document.createElement("p"); p.textContent = text; card.append(p);
        }
        const accept = document.createElement("button"); accept.type = "button"; accept.textContent = "รับข้อเสนอในช่องแก้ไข";
        const dismiss = document.createElement("button"); dismiss.type = "button"; dismiss.textContent = "ปฏิเสธข้อเสนอ";
        const note = document.createElement("p"); note.className = "note";
        staleNotes.push([suggestion.id, note, accept]);
        accept.addEventListener("click", () => {
          if (saving || isChecking() || acceptedIds.has(suggestion.id) || stale()) { refresh(); return; }
          const field = fieldFor(suggestion.id);
          if (!field) return;
          acceptedIds.add(suggestion.id);
          expectedValues.set(suggestion.id, suggestion.text);
          field.value = suggestion.text; field.dispatchEvent(new Event("input", { bubbles: true }));
          const target = el(`paragraph-${suggestion.id}`);
          target?.scrollIntoView({ behavior: "smooth", block: "start" }); field.focus({ preventScroll: true });
          refresh();
        });
        dismiss.addEventListener("click", () => card.remove());
        const actions = document.createElement("div"); actions.className = "actions";
        actions.append(accept, dismiss); card.append(actions, note); el("sceneFindings").append(card);
      }
      for (const dismissed of data.dismissed) {
        const p = document.createElement("p"); p.textContent = `ไม่เสนอแก้หลังเทียบอังกฤษ · ${dismissed.reason}`; el("sceneFindings").append(p);
      }
      for (const item of snapshots) {
        const field = fieldFor(item.id);
        field?.addEventListener("input", refresh);
        if (field) listeners.push([field, refresh]);
      }
      refresh();
      el("sceneStatus").textContent = `ตรวจ ${data.checked} ย่อหน้า · ${data.suggestions.length} ข้อเสนอ · ${data.model} · โทเคนเข้า ${data.input_tokens} / ออก ${data.output_tokens}`;
    } catch (error) { el("sceneStatus").textContent = `ตรวจฉากไม่สำเร็จ · ${error.message}`; }
    finally { addChecking(-1); el("sceneRun").disabled = false; el("sceneSelect").disabled = false; }
  });
})();
