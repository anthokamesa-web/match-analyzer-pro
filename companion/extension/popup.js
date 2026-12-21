// Popup UI — tiny controller, no business logic.
async function refresh() {
  const res = await chrome.runtime.sendMessage({ type: "popup.status" });
  document.getElementById("host-state").textContent =
    res?.ok ? "connected" : "not reachable";
  document.getElementById("host-state").className = res?.ok ? "ok" : "bad";
  document.getElementById("tab-state").textContent =
    res?.attached_tab_id ? `tab #${res.attached_tab_id}` : "none";
  document.getElementById("tab-state").className =
    res?.attached_tab_id ? "ok" : "mute";
  if (res?.paused) {
    document.getElementById("run-state").textContent = `paused: ${res.paused_reason || "verification"}`;
    document.getElementById("run-state").className = "warn";
  } else {
    document.getElementById("run-state").textContent = res?.attached_tab_id ? "ready" : "idle";
    document.getElementById("run-state").className = res?.attached_tab_id ? "ok" : "mute";
  }
  const rt = ROUND_TRIP_LABELS[res?.round_trip] || ["—", "mute"];
  document.getElementById("rt-state").textContent = rt[0];
  document.getElementById("rt-state").className = rt[1];
}

const ROUND_TRIP_LABELS = {
  pending: ["waiting for reply…", "mute"],
  ok:      ["Round trip OK", "ok"],
  failed:  ["no reply — check companion", "bad"],
};

document.getElementById("attach-btn").addEventListener("click", async () => {
  const r = await chrome.runtime.sendMessage({ type: "popup.attach" });
  if (!r?.ok) {
    document.getElementById("tab-state").textContent =
      r?.error === "not_betway" ? "open a Betway tab first" : "failed";
    document.getElementById("tab-state").className = "bad";
    return;
  }
  refresh();
});
document.getElementById("detach-btn").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "popup.detach" });
  refresh();
});
refresh();
setInterval(refresh, 1500);
