const $ = (id) => document.getElementById(id);
let refreshing = false;
async function request(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "คำสั่งไม่สำเร็จ");
  return data;
}
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const data = await request("api/dashboard");
    $("book").textContent = `${data.book} · ${data.chapters.length} ตอน`;
    if (data.chapters.length && !$("start").value) {
      $("start").value = data.chapters[0];
      $("end").value = data.chapters[data.chapters.length - 1];
    }
    const counts = data.last_job ? data.job_chunks : data.chunks;
    const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
    $("progress").max = Math.max(total, 1);
    $("progress").value = counts.completed || 0;
    $("counts").textContent = `เสร็จ ${counts.completed || 0} / ${total} ชิ้น · ล้มเหลว ${counts.failed || 0}`;
    $("state").textContent = data.running ? "กำลังแปล…" : "ว่าง";
    $("lastJob").textContent = data.last_job ? `งานล่าสุด: ตอน ${data.last_job.start}–${data.last_job.end} (${data.last_job.status})` : "ยังไม่มีงานแปล";
    $("usage").textContent = `ใช้โทเคนสะสม: input ${data.input_tokens.toLocaleString()} · output ${data.output_tokens.toLocaleString()}`;
    $("error").textContent = data.error;
    $("startButton").disabled = data.running;
    $("retryButton").disabled = data.running || !data.last_job || data.last_job.status !== "failed";
    const fragment = document.createDocumentFragment();
    for (const item of data.failed) {
      const line = document.createElement("div");
      line.className = "failure";
      line.textContent = `ตอน ${item.chapter} ชิ้น ${item.chunk}: ${item.error}`;
      fragment.append(line);
    }
    $("failed").replaceChildren(fragment);
    if (!data.failed.length) $("failed").textContent = "ไม่มี";
  } catch (error) { $("error").textContent = error.message; }
  finally { refreshing = false; }
}
async function launch(path, payload) {
  $("error").textContent = "";
  try {
    await request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    await refresh();
  } catch (error) { $("error").textContent = error.message; }
}
$("startForm").addEventListener("submit", (event) => {
  event.preventDefault();
  launch("api/dashboard/start", { start: Number($("start").value), end: Number($("end").value), cloud_only: $("cloudOnly").checked });
});
$("retryButton").addEventListener("click", () => launch("api/dashboard/retry", {}));
refresh();
setInterval(refresh, 2000);
