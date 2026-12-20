"use strict";
// Налаштування → Оновлення: перевірка версії на GitHub і встановлення через помічник molfar-update.
// Під час встановлення сервіс перезапускається: запити тимчасово падають, це нормально — опитуємо далі.
(function () {
  const STEPS = ["queued", "downloading", "installing", "checking", "done"];
  let info = null;
  let pollTimer = null;
  let startedFrom = null;     // {version, sha} на момент натискання «Оновити»
  let lostSince = null;       // коли сервіс перестав відповідати (перезапуск)

  const shortSha = (s) => (s ? s.slice(0, 7) : "");
  const ago = (ts) => (ts ? fmtAgo(Math.max(0, Math.floor(Date.now() / 1000 - ts))) : "");
  const isoTs = (iso) => (iso ? Math.floor(Date.parse(iso) / 1000) : null);

  function setBadge(cls, key) {
    const b = $("#upd-badge");
    b.className = "badge" + (cls ? " " + cls : "");
    b.textContent = t(key);
  }
  function note(text, bad = false) {
    const el = $("#upd-note");
    el.classList.toggle("hidden", !text);
    el.classList.toggle("bad", bad);
    el.textContent = text || "";
  }

  function render() {
    if (!info) return;
    const { installed: inst, latest: lat, job } = info;
    const repoUrl = `https://github.com/${info.repo}/tree/${lat ? lat.ref : "HEAD"}/${info.subdir}`;
    const repo = $("#upd-repo");
    repo.textContent = `${info.repo} · ${info.subdir}`;
    repo.href = repoUrl;
    $("#upd-channel").value = info.channel;
    $("#upd-auto").checked = !!info.auto_check;
    $("#upd-notify").checked = !!info.notify;

    $("#upd-inst-ver").textContent = "v" + inst.version;
    $("#upd-inst-sub").textContent = inst.sha
      ? `${inst.ref || "?"}@${shortSha(inst.sha)}${inst.ts ? " · " + fmtTime(inst.ts) : ""}`
      : t("upd_manual");

    if (lat) {
      $("#upd-lat-ver").textContent = "v" + lat.version;
      $("#upd-lat-sub").textContent = `${lat.tag || lat.ref}@${shortSha(lat.sha)}${lat.date ? " · " + ago(isoTs(lat.date)) : ""}`;
      $("#upd-checked").textContent = t("upd_checked", { ago: ago(lat.checked_at) });
    } else {
      $("#upd-lat-ver").textContent = "—";
      $("#upd-lat-sub").textContent = t("upd_not_checked");
      $("#upd-checked").textContent = "";
    }

    // примітки до релізу або список комітів
    const notes = $("#upd-notes");
    let title = "", body = "";
    if (lat && lat.available && lat.notes) {
      title = t("upd_release_notes", { v: lat.title || lat.tag || lat.version });
      body = esc(lat.notes);
    } else if (lat && lat.available && lat.commits && lat.commits.length) {
      title = t("upd_commits", { n: lat.commits.length });
      body = `<ul class="upd-commits">${lat.commits.map((c) =>
        `<li><span class="mono">${esc(shortSha(c.sha))}</span><span>${esc(c.msg)}</span></li>`).join("")}</ul>`;
    }
    notes.classList.toggle("hidden", !title);
    $("#upd-notes-title").textContent = title;
    $("#upd-notes-body").innerHTML = body;

    // режим і попередження
    const running = job && job.running;
    if (info.mode === "docker") note(t("upd_docker"));
    else if (info.mode === "nohelper") note(t("upd_nohelper"), true);
    else if (info.error) note(t("upd_check_error", { err: info.error }), true);
    else if (lat && lat.fallback === "no_releases" && info.channel === "stable") note(t("upd_no_releases", { ref: lat.ref }));
    else if (lat && lat.code_changed === false && !lat.same) note(t("upd_docs_only"));
    else note("");

    // кнопки й значок
    const canApply = info.mode === "native" && !running;
    const apply = $("#btn-upd-apply");
    apply.classList.toggle("hidden", !(lat && lat.available && info.mode === "native"));
    apply.disabled = !canApply;
    apply.textContent = lat ? t("upd_apply", { v: "v" + lat.version }) : "";
    $("#btn-upd-reinstall").classList.toggle("hidden", !(lat && !lat.available && info.mode === "native"));
    $("#btn-upd-reinstall").disabled = !canApply;
    $("#btn-upd-check").disabled = running;
    if (running) setBadge("warn", "upd_badge_running");
    else if (lat && lat.available) setBadge("warn", "upd_badge_available");
    else if (lat) setBadge("ok", "upd_badge_ok");
    else setBadge("", "upd_badge_unknown");
    const tab = document.querySelector('#tabs button[data-tab="settings"]');
    if (tab) tab.classList.toggle("has-update", !!(lat && lat.available));

    renderJob(job);
  }

  function renderJob(job) {
    const box = $("#upd-job");
    const show = job && job.state && (job.running || (job.finished_ts && Date.now() / 1000 - job.finished_ts < 3600));
    box.classList.toggle("hidden", !show);
    if (!show) return;
    const failed = job.state === "failed";
    const cur = failed ? STEPS.indexOf(job.failed_step || "installing") : STEPS.indexOf(job.state);
    $("#upd-steps").innerHTML = STEPS.map((s, i) => {
      let cls = i < cur ? "done" : i === cur ? (failed ? "fail" : s === "done" ? "done" : "now") : "";
      return `<li class="${cls}">${esc(t("upd_step_" + s))}</li>`;
    }).join("") + (lostSince ? `<li class="now">${esc(t("upd_step_restart"))}</li>` : "");
    const log = $("#upd-log");
    const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
    log.textContent = job.log || "";
    if (atBottom) log.scrollTop = log.scrollHeight;
    if (failed) {
      $("#upd-log-wrap").open = true;
      note(t(job.rolled_back ? "upd_failed_rolled" : "upd_failed", { err: job.error || "?" }), true);
    }
  }

  async function load() {
    try {
      info = await api("/api/update");
      lostSince = null;
    } catch (_) {
      if (startedFrom) { lostSince = lostSince || Date.now(); renderJob(info && info.job); }
      return;
    }
    render();
    const job = info.job || {};
    if (startedFrom && !job.running) {
      const changed = info.installed.version !== startedFrom.version || info.installed.sha !== startedFrom.sha;
      if (job.state === "done" && changed) {
        toast(t("upd_done_toast", { v: "v" + info.installed.version }));
        startedFrom = null;
        setTimeout(() => location.reload(), 2500);   // нові JS/CSS
      } else if (job.state === "failed") {
        toast(t("upd_failed_toast"), true);
        startedFrom = null;
      }
    }
    schedule();
  }

  function schedule() {
    clearTimeout(pollTimer);
    const active = (info && info.job && info.job.running) || startedFrom;
    if (active) pollTimer = setTimeout(load, 2000);
  }

  async function act(btn, fn) {
    btn.disabled = true;
    try { await fn(); } catch (e) { toast(e.message, true); } finally { btn.disabled = false; render(); }
  }

  $("#btn-upd-check").onclick = (e) => act(e.currentTarget, async () => {
    info = await post("/api/update/check", {});
    render();
    const lat = info.latest;
    toast(lat && lat.available ? t("upd_found", { v: "v" + lat.version }) : t("upd_up_to_date"));
  });

  async function runUpdate(btn, reinstall) {
    const lat = info && info.latest;
    if (!lat) return;
    const msg = t(reinstall ? "upd_confirm_reinstall" : "upd_confirm", { v: "v" + lat.version, ref: lat.ref });
    if (!window.confirm(msg)) return;
    await act(btn, async () => {
      startedFrom = { version: info.installed.version, sha: info.installed.sha };
      try {
        info = await post("/api/update/apply", { sha: lat.sha, reinstall });
      } catch (e) {
        startedFrom = null;
        throw e;
      }
      $("#upd-log-wrap").open = false;
      toast(t("upd_started_toast"));
      schedule();
    });
  }
  $("#btn-upd-apply").onclick = (e) => runUpdate(e.currentTarget, false);
  $("#btn-upd-reinstall").onclick = (e) => runUpdate(e.currentTarget, true);

  $("#upd-channel").onchange = (e) => act(e.currentTarget, async () => {
    info = await post("/api/update/check", { channel: e.currentTarget.value });
  });
  const saveFlag = (key) => async (e) => {
    try { await post("/api/settings", { [key]: e.currentTarget.checked }); }
    catch (err) { toast(err.message, true); e.currentTarget.checked = !e.currentTarget.checked; }
  };
  $("#upd-auto").onchange = saveFlag("update_auto_check");
  $("#upd-notify").onchange = saveFlag("update_notify");

  window.Updates = { load, rerender: render };
  load();   // значок на вкладці «Налаштування», якщо є нова версія
})();
