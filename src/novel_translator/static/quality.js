(() => {
  const el = (id) => document.getElementById(id);
  let chapter = null, items = [], stopped = false, localChecking = 0;
  let listeners = [];
  const isChecking = () => (window.isChecking ? window.isChecking() : localChecking > 0);
  const addChecking = (delta) => {
    if (window.setChecking) window.setChecking(delta);
    else localChecking = Math.max(0, localChecking + delta);
  };
  const clearFindings = () => {
    listeners.forEach(([field, callback]) => field.removeEventListener("input", callback));
    listeners = [];
    el("qualityFindings").replaceChildren();
  };
  window.setQualityChapter = (number, paragraphs) => {
    chapter = number; items = paragraphs;
    clearFindings(); el("qualityStatus").textContent = "ยังไม่ได้ตรวจตอนนี้";
    el("qualityRun").disabled = !items.some((item) => item.translation !== null);
  };
  el("qualityStop").addEventListener("click", () => {
    stopped = true; el("qualityStop").disabled = true;
  });
  el("qualityRun").addEventListener("click", async () => {
    if (saving || isChecking() || hasUnsaved()) { el("qualityStatus").textContent = "บันทึกคำแปลที่แก้และรอคำขอปัจจุบันก่อนตรวจ"; return; }
    const snapshots = items.filter((item) => item.translation !== null).map((item) => ({ id: item.id, expected: item.translation }));
    el("qualityRun").disabled = true; el("qualityStop").disabled = false; stopped = false; addChecking(1);
    clearFindings();
    let checked = 0, count = 0, inputs = 0, outputs = 0;
    try {
      for (let offset = 0; offset < snapshots.length && !stopped; offset += 5) {
        el("qualityStatus").textContent = `กำลังตรวจ ${checked} / ${snapshots.length} ย่อหน้า…`;
        const batch = snapshots.slice(offset, offset + 5);
        const data = await jsonResponse(await fetch(`api/review/${chapter}/check`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ paragraphs: batch })
        }));
        checked += batch.length; inputs += data.input_tokens; outputs += data.output_tokens;
        for (const finding of data.findings) {
          count++;
          const card = document.createElement("section"); card.className = "quality-finding";
          const heading = document.createElement("strong");
          const categories = { omission: "อาจแปลตก", negation: "คำปฏิเสธ", number: "ตัวเลข", speaker: "ผู้พูด", pronoun: "สรรพนาม", meaning: "ความหมาย", fluency: "สำนวน" };
          heading.textContent = `${finding.kind === "style" ? "ข้อเสนอสำนวน" : "อาจแปลผิด"} · ${categories[finding.category]} · ${finding.confidence === "likely" ? "น่าสงสัยมาก" : "อาจมีปัญหา"}`;
          card.append(heading);
          for (const text of [`ต้นฉบับ: ${finding.source_quote}`, `คำแปล: ${finding.translation_quote || "ส่วนที่อาจตกหล่น"}`, `เหตุผล: ${finding.reason}`, `ข้อเสนอ: ${finding.suggestion}`]) {
            const p = document.createElement("p"); p.textContent = text; card.append(p);
          }
          const jump = document.createElement("button"); jump.type = "button"; jump.textContent = "ไปตรวจย่อหน้านี้";
          const stale = document.createElement("p"); stale.className = "note";
          const expected = batch.find((item) => item.id === finding.id).expected;
          const checkStale = () => {
            const field = document.querySelector(`textarea[data-paragraph-id="${finding.id}"]`);
            stale.textContent = field?.value !== expected ? "คำแปลเปลี่ยนแล้ว ผลนี้อาจไม่ตรงกับข้อความปัจจุบัน กรุณาตรวจใหม่" : "";
          };
          jump.addEventListener("click", () => {
            checkStale();
            const target = el(`paragraph-${finding.id}`);
            target.scrollIntoView({ behavior: "smooth", block: "start" });
            target.querySelector("textarea").focus({ preventScroll: true });
          });
          const field = document.querySelector(`textarea[data-paragraph-id="${finding.id}"]`);
          field?.addEventListener("input", checkStale);
          if (field) listeners.push([field, checkStale]);
          checkStale(); card.append(jump, stale); el("qualityFindings").append(card);
        }
      }
      el("qualityStatus").textContent = `${stopped ? "หยุดแล้ว" : "ตรวจเสร็จ"} ${checked} / ${snapshots.length} ย่อหน้า · ${count} จุดที่ควรตรวจ · โทเคนเข้า ${inputs} / ออก ${outputs} · ผลนี้ไม่ยืนยันความถูกต้องทั้งหมด`;
    } catch (error) {
      el("qualityStatus").textContent = `ตรวจได้ ${checked} / ${snapshots.length} ย่อหน้า · ยังตรวจไม่ครบ: ${error.message}`;
    } finally { addChecking(-1); el("qualityRun").disabled = false; el("qualityStop").disabled = true; }
  });
})();
