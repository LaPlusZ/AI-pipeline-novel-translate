window.revisionTools = ({ number, item, field, busy }) => {
  const panel = document.createElement("details");
  panel.className = "revision-tools";
  const summary = document.createElement("summary");
  summary.textContent = "เกลาสำนวน / แปลใหม่เฉพาะย่อหน้า";
  const mode = document.createElement("select");
  for (const [value, title] of [["polish", "เกลาสำนวนให้อ่านลื่น"], ["dialogue", "ปรับบทสนทนา"], ["retranslate", "แปลใหม่จากต้นฉบับ"]]) {
    const option = document.createElement("option");
    option.value = value; option.textContent = title; mode.append(option);
  }
  const modeLabel = document.createElement("label");
  modeLabel.textContent = "รูปแบบ "; modeLabel.append(mode);
  const instruction = document.createElement("input");
  instruction.maxLength = 2000;
  instruction.placeholder = "เช่น ลดคำซ้ำ รักษาน้ำเสียงประชด";
  const instructionLabel = document.createElement("label");
  instructionLabel.textContent = "คำแนะนำเพิ่มเติม "; instructionLabel.append(instruction);
  const run = document.createElement("button");
  run.type = "button"; run.textContent = "ขอคำแนะนำจากโมเดล";
  const hint = document.createElement("p");
  hint.textContent = "ใช้โมเดลที่ตั้งค่าไว้และมีค่าใช้จ่ายตาม provider ส่งต้นฉบับ คำแปลในช่องแก้ไข และสำนวนที่บันทึกแล้วไปด้วย";
  const message = document.createElement("p");
  message.setAttribute("role", "status");
  const preview = document.createElement("div");
  run.addEventListener("click", async () => {
    if (field.disabled) return;
    const draft = field.value, expected = item.translation;
    run.disabled = true; mode.disabled = true; instruction.disabled = true;
    busy(true); preview.replaceChildren(); message.textContent = "กำลังขอคำแนะนำ…";
    try {
      const response = await fetch(`api/review/${number}/${item.id}/suggest`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: mode.value, draft, expected, instruction: instruction.value })
      });
      const data = await jsonResponse(response);
      for (const [title, text] of [["ก่อนปรับ", draft], ["คำแนะนำใหม่", data.text]]) {
        const heading = document.createElement("strong"); heading.textContent = title;
        const prose = document.createElement("p"); prose.textContent = text; prose.className = "suggestion-text";
        preview.append(heading, prose);
      }
      const accept = document.createElement("button");
      accept.type = "button"; accept.textContent = "ใช้คำแนะนำในช่องแก้ไข";
      accept.addEventListener("click", () => {
        if (field.value !== draft || item.translation !== expected || field.disabled) {
          message.textContent = "ข้อความเปลี่ยนแล้ว ขอคำแนะนำใหม่ก่อนใช้งาน"; return;
        }
        field.value = data.text;
        field.dispatchEvent(new Event("input"));
        preview.replaceChildren(); message.textContent = "นำคำแนะนำมาใส่แล้ว ตรวจและกดบันทึกเพื่อเก็บประวัติ";
      });
      const discard = document.createElement("button");
      discard.type = "button"; discard.textContent = "ทิ้งคำแนะนำ";
      discard.addEventListener("click", () => { preview.replaceChildren(); message.textContent = "ทิ้งคำแนะนำแล้ว"; });
      const actions = document.createElement("div"); actions.className = "actions"; actions.append(accept, discard);
      preview.append(actions);
      message.textContent = `${data.model} · โทเคนเข้า ${data.input_tokens} / ออก ${data.output_tokens} · ตรวจเทียบต้นฉบับก่อนรับ`;
    } catch (error) { message.textContent = error.message; }
    finally { busy(false); run.disabled = false; mode.disabled = false; instruction.disabled = false; }
  });
  panel.append(summary, hint, modeLabel, instructionLabel, run, message, preview);
  return panel;
};
