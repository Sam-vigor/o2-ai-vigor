/* O2 AI Commodity Auditor Web Workbench — 100% offline vanilla JS */
(() => {
  const state = {
    bootstrap: null,
    pendingInfer: null,
    selectedJobId: null,
    selectedRunId: null,
    selectedUnitId: null,
    currentEvidenceDetail: null,
    currentEvIdx: 0,
    lastCompareResult: null,
    lastImportErrors: [],
  };

  function $(id) {
    return document.getElementById(id);
  }

  function showToast(msg, duration = 3200) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.add("hidden"), duration);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, options);
    const contentType = resp.headers.get("content-type") || "";
    let data = null;
    if (contentType.includes("application/json")) {
      data = await resp.json();
    } else {
      data = await resp.text();
    }
    if (!resp.ok) {
      const detail = (data && data.detail) || (typeof data === "string" ? data : `HTTP ${resp.status}`);
      throw new Error(detail);
    }
    return data;
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function switchView(viewName) {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    document.querySelectorAll(".view-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `view-${viewName}`);
    });
  }

  function renderActionErrorCard(containerEl, card) {
    if (!card) {
      containerEl.innerHTML = "";
      return;
    }
    const btnsHtml = (card.next_actions || [])
      .map(
        (act, idx) =>
          `<button class="btn small primary err-act-btn" data-idx="${idx}">${escapeHtml(act.label)}</button>`
      )
      .join("");
    containerEl.innerHTML = `
      <div class="action-error-card" data-scene="${escapeHtml(card.scene)}">
        <div class="err-header">
          <div class="err-target">失败对象：${escapeHtml(card.failed_target)}</div>
          <span class="badge danger">${escapeHtml(card.error_code)}</span>
        </div>
        <div class="err-reason">失败原因：${escapeHtml(card.reason)}</div>
        <div class="err-actions">${btnsHtml}</div>
      </div>
    `;
    containerEl.querySelectorAll(".err-act-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.idx);
        const act = card.next_actions[idx];
        if (act) handleErrorCardAction(act);
      });
    });
  }

  async function handleErrorCardAction(act) {
    const p = act.payload || {};
    if (act.action_type === "view_valid_rules") {
      await loadRules();
      showToast("已展示当前合法入库规则");
    } else if (act.action_type === "download_import_errors") {
      const data = await apiFetch(`/api/rules/import_errors?batch_id=${encodeURIComponent(p.batch_id || "")}`);
      const blob = new Blob([JSON.stringify(data.errors, null, 2)], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `import_errors_${p.batch_id || "all"}.json`;
      a.click();
    } else if (act.action_type === "retry_failed_job") {
      await retryJob(p.job_id);
    } else if (act.action_type === "filter_failed_items") {
      $("job-item-status-filter").value = "failed";
      await loadJobItems(p.job_id);
    } else if (act.action_type === "view_healthy_plugin_reports") {
      $("eval-result-box").classList.remove("hidden");
      showToast("已高亮健康插件完整评测报告");
    } else if (act.action_type === "disable_plugin_and_rerun") {
      await apiFetch(`/api/plugins/${encodeURIComponent(p.plugin_id)}/toggle`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: false }),
      });
      await loadPlugins();
      await runEvaluationFromForm();
      showToast(`已禁用故障插件 ${p.plugin_id} 并完成重跑`);
    }
  }

  function renderTopBar(boot) {
    const av = boot.active_version;
    if (av) {
      const shortSha = (av.artifact_sha256 || "").slice(0, 12);
      $("active-ver-text").textContent = `${av.version_id} (${shortSha})`;
      $("active-version-badge").title = `dir=${av.artifact_dir}\nsha256=${av.artifact_sha256}`;
    } else {
      $("active-ver-text").textContent = "未激活";
    }

    const rec = boot.recoverable_jobs || [];
    const banner = $("recovery-banner");
    if (rec.length > 0) {
      banner.classList.remove("hidden");
      $("recovery-summary-text").textContent = rec
        .map((j) => `${j.job_id} (${j.completed_count}/${j.total_count} 已完成)`)
        .join("；");
      $("recovery-actions").innerHTML = rec
        .map(
          (j) =>
            `<button class="btn small warn resume-banner-btn" data-job="${escapeHtml(j.job_id)}">续跑 ${escapeHtml(j.job_id)}</button>`
        )
        .join("");
      $("recovery-actions")
        .querySelectorAll(".resume-banner-btn")
        .forEach((btn) => btn.addEventListener("click", () => resumeJob(btn.dataset.job)));
    } else {
      banner.classList.add("hidden");
    }
  }

  // ==================== View 1: Rules ====================
  async function loadRules() {
    const group = $("rule-group-filter").value;
    const search = $("rule-search-input").value.trim();
    const qs = new URLSearchParams();
    if (group) qs.set("group", group);
    if (search) qs.set("search", search);
    const data = await apiFetch(`/api/rules?${qs.toString()}`);
    $("kpi-adv-rules").textContent = data.advanced_distinct_ids ?? data.advanced_unique_count ?? 0;
    $("kpi-base-rules").textContent = data.base_unique_count ?? 0;
    $("kpi-total-rules").textContent = data.unique_active_count ?? 0;

    const tbody = $("rules-tbody");
    tbody.innerHTML = (data.rules || [])
      .map(
        (r) => `
      <tr>
        <td class="mono-small">${escapeHtml(r.rule_uid)}</td>
        <td><strong>${escapeHtml(r.rule_id)}</strong></td>
        <td>${escapeHtml(r.rule_version)}</td>
        <td><span class="badge ${r.rule_group === "base" ? "info" : ""}">${escapeHtml(r.rule_group)}</span></td>
        <td>${escapeHtml(r.title)}</td>
        <td class="mono-small">${escapeHtml((r.source_sha256 || "").slice(0, 12))}</td>
        <td>
          <button class="btn small view-rule-txt-btn" data-id="${escapeHtml(r.rule_id)}" data-ver="${escapeHtml(r.rule_version)}">查看原文</button>
          <button class="btn small primary single-build-row-btn" data-id="${escapeHtml(r.rule_id)}" data-ver="${escapeHtml(r.rule_version)}">单条构建</button>
        </td>
      </tr>
    `
      )
      .join("");

    tbody.querySelectorAll(".view-rule-txt-btn").forEach((b) =>
      b.addEventListener("click", () => showRuleText(b.dataset.id, b.dataset.ver))
    );
    tbody.querySelectorAll(".single-build-row-btn").forEach((b) =>
      b.addEventListener("click", () => triggerSingleBuild(b.dataset.id, b.dataset.ver))
    );
  }

  async function showRuleText(ruleId, ruleVer) {
    const res = await apiFetch(`/api/rules/${encodeURIComponent(ruleId)}/${encodeURIComponent(ruleVer)}/text`);
    $("rule-text-card").classList.remove("hidden");
    $("rule-text-title").textContent = `${res.rule_uid} — ${res.title}`;
    $("rule-text-meta").textContent = `source_sha256: ${res.source_sha256} | source_path: ${res.source_path}`;
    $("rule-text-body").textContent = res.raw_text;
  }

  async function importRulesByPath(pathStr) {
    if (!pathStr) {
      showToast("请先输入规则文件或目录路径");
      return;
    }
    try {
      const res = await apiFetch("/api/rules/import_path", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: pathStr }),
      });
      afterImportResponse(res);
    } catch (err) {
      showToast(`导入失败: ${err.message}`);
    }
  }

  async function importRulesByFile(file) {
    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await apiFetch("/api/rules/import", { method: "POST", body: fd });
      afterImportResponse(res);
    } catch (err) {
      showToast(`上传导入失败: ${err.message}`);
    }
  }

  async function afterImportResponse(res) {
    $("rules-batch-info").textContent =
      `批次 ${res.batch_id}: 成功 ${res.valid_count} 条，异常 ${res.error_count} 条，当前唯一规则 ${res.unique_active_count} 条`;
    renderActionErrorCard($("rules-error-slot"), res.error_card);
    await refreshBootstrap();
    await loadRules();
    showToast(`导入完成：有效 ${res.valid_count} 条，错误 ${res.error_count} 条`);
  }

  // ==================== View 2: Builds ====================
  async function loadBuilds() {
    const data = await apiFetch("/api/builds");
    const tbody = $("jobs-tbody");
    const jobs = data.jobs || [];
    if (!state.pendingInfer) {
      const pending = jobs.find(j => j.job_type === "infer_run" && ["running", "queued"].includes(j.status));
      if (pending) state.pendingInfer = {jobId: pending.job_id, runId: JSON.parse(pending.config_json).run_id};
    }
    if (state.pendingInfer) {
      const current = jobs.find(j => j.job_id === state.pendingInfer.jobId);
      if (current && ["completed", "partial_failed"].includes(current.status)) {
        state.selectedRunId = state.pendingInfer.runId;
        state.pendingInfer = null;
        await loadInferRuns();
        showToast(`审核已完成并入库：${current.completed_count}/${current.total_count}，失败 ${current.failed_count}`);
      } else if (current && ["failed", "interrupted_recoverable"].includes(current.status)) {
        state.pendingInfer = null;
        showToast(`审核任务 ${current.status}，请查看任务详情或恢复`);
      }
    }
    tbody.innerHTML = jobs
      .map((j) => {
        const badgeCls =
          j.status === "completed"
            ? "ok"
            : j.status === "failed" || j.status === "partial_failed"
            ? "danger"
            : j.status === "interrupted_recoverable"
            ? "warn"
            : "info";
        const selectedCls = j.job_id === state.selectedJobId ? "selected-row" : "";
        return `
        <tr class="${selectedCls}" data-job="${escapeHtml(j.job_id)}">
          <td class="mono-small"><a href="javascript:void(0)" class="select-job-link" data-job="${escapeHtml(j.job_id)}">${escapeHtml(j.job_id)}</a></td>
          <td>${escapeHtml(j.job_type)}</td>
          <td><span class="badge ${badgeCls}">${escapeHtml(j.status)}</span></td>
          <td class="mono-small">${escapeHtml(j.pid ?? "-")}</td>
          <td>${j.completed_count}/${j.total_count} (失败 ${j.failed_count})</td>
          <td>
            ${j.failed_count > 0 && j.job_type !== "infer_run" ? `<button class="btn small retry-job-btn" data-job="${escapeHtml(j.job_id)}">幂等重试</button>` : ""}
            ${j.failed_count > 0 && j.job_type === "infer_run" ? `<button class="btn small goto-infer-btn" data-job="${escapeHtml(j.job_id)}">前往重新审核</button>` : ""}
            ${j.status === "interrupted_recoverable" ? `<button class="btn small warn resume-job-btn" data-job="${escapeHtml(j.job_id)}">续跑</button>` : ""}
          </td>
        </tr>
      `;
      })
      .join("");

    tbody.querySelectorAll(".select-job-link").forEach((el) =>
      el.addEventListener("click", () => loadJobItems(el.dataset.job))
    );
    tbody.querySelectorAll(".retry-job-btn").forEach((el) =>
      el.addEventListener("click", () => retryJob(el.dataset.job))
    );
    tbody.querySelectorAll(".goto-infer-btn").forEach((el) =>
      el.addEventListener("click", () => {
        switchView("evidence");
        showToast("审核任务失败请在「审核证据」视图中核对活动版本后重新发起审核");
      })
    );
    tbody.querySelectorAll(".resume-job-btn").forEach((el) =>
      el.addEventListener("click", () => resumeJob(el.dataset.job))
    );

    if (!state.selectedJobId && jobs.length > 0) {
      await loadJobItems(jobs[0].job_id);
    } else if (state.selectedJobId) {
      await loadJobItems(state.selectedJobId);
    }
  }

  async function loadJobItems(jobId) {
    state.selectedJobId = jobId;
    $("selected-job-label").textContent = `(${jobId})`;
    const stFilter = $("job-item-status-filter").value;
    const errFilter = $("job-item-errcode-filter").value.trim();
    const qs = new URLSearchParams();
    if (stFilter) qs.set("status", stFilter);
    if (errFilter) qs.set("error_code", errFilter);

    const data = await apiFetch(`/api/builds/${encodeURIComponent(jobId)}/items?${qs.toString()}`);
    renderActionErrorCard($("builds-error-slot"), data.error_card);

    const sc = data.status_counts || {};
    $("job-status-counts").innerHTML = `
      <div class="kpi-chip">总计: <strong>${data.total_count}</strong></div>
      <div class="kpi-chip ok">built: <strong>${sc.built || 0}</strong></div>
      <div class="kpi-chip ok">skipped_reused: <strong>${sc.skipped_reused || 0}</strong></div>
      <div class="kpi-chip danger">failed: <strong>${sc.failed || 0}</strong></div>
      <div class="kpi-chip">pending: <strong>${sc.pending || 0}</strong></div>
      <div class="kpi-chip">running: <strong>${sc.running || 0}</strong></div>
    `;
    const job = data.job;
    $("selected-job-meta").textContent =
      `PID=${job.pid ?? "-"} | 产物目录=${job.artifact_dir || "-"} | target_version=${job.target_version_id || "-"}`;

    $("job-items-tbody").innerHTML = (data.items || [])
      .map(
        (it) => `
      <tr>
        <td><strong>${escapeHtml(it.rule_id)}@${escapeHtml(it.rule_version)}</strong></td>
        <td><span class="badge ${it.status === "failed" ? "danger" : it.status === "built" || it.status === "skipped_reused" ? "ok" : ""}">${escapeHtml(it.status)}</span></td>
        <td class="mono-small">${escapeHtml(it.error_code || "-")}</td>
        <td class="mono-small">${escapeHtml(it.error_reason || it.artifact_path || "-")}</td>
      </tr>
    `
      )
      .join("");
  }

  async function triggerSingleBuild(ruleId, ruleVer) {
    try {
      const res = await apiFetch("/api/builds/single", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rule_id: ruleId, rule_version: ruleVer }),
      });
      state.selectedJobId = res.job.job_id;
      switchView("builds");
      await loadBuilds();
      showToast(`已启动单条真实构建: ${res.job.job_id} (PID ${res.job.pid})`);
    } catch (err) {
      showToast(`单条构建失败: ${err.message}`);
    }
  }

  async function triggerBatchBuild() {
    try {
      const res = await apiFetch("/api/builds/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      state.selectedJobId = res.job.job_id;
      switchView("builds");
      await loadBuilds();
      showToast(`已启动批量构建任务 ${res.job.job_id} (共 ${res.job.total_count} 条)`);
    } catch (err) {
      showToast(`批量构建失败: ${err.message}`);
    }
  }

  async function retryJob(jobId) {
    try {
      const res = await apiFetch(`/api/builds/${encodeURIComponent(jobId)}/retry`, { method: "POST" });
      state.selectedJobId = res.retry_job.job_id;
      await loadBuilds();
      showToast(
        res.created_new
          ? `已创建幂等重试任务 ${res.retry_job.job_id}（保留旧任务）`
          : `已复用进行中的重试任务 ${res.retry_job.job_id}`
      );
    } catch (err) {
      showToast(`重试失败: ${err.message}`);
    }
  }

  async function resumeJob(jobId) {
    try {
      const res = await apiFetch(`/api/builds/${encodeURIComponent(jobId)}/resume`, { method: "POST" });
      state.selectedJobId = res.job.job_id;
      switchView("builds");
      await refreshBootstrap();
      await loadBuilds();
      showToast(`已续跑任务 ${res.job.job_id}，跳过已完成项`);
    } catch (err) {
      showToast(`续跑失败: ${err.message}`);
    }
  }

  // ==================== View 3: Evidence ====================
  async function loadInferRuns() {
    const data = await apiFetch("/api/infer/runs");
    const runs = data.runs || [];
    const sel = $("infer-run-select");
    sel.innerHTML = runs
      .map(
        (r) =>
          `<option value="${escapeHtml(r.run_id)}">${escapeHtml(r.run_id)} (${r.completed_count}/${r.total_count} | ${escapeHtml((r.artifact_sha256 || "").slice(0, 8))})</option>`
      )
      .join("");
    if (runs.length > 0) {
      if (!state.selectedRunId || !runs.some((r) => r.run_id === state.selectedRunId)) {
        state.selectedRunId = runs[0].run_id;
      }
      sel.value = state.selectedRunId;
      await loadRunUnits(state.selectedRunId);
    }
  }

  async function loadRunUnits(runId) {
    state.selectedRunId = runId;
    const data = await apiFetch(`/api/infer/runs/${encodeURIComponent(runId)}/units`);
    const units = data.units || [];
    $("unit-count-label").textContent = String(data.total_count || units.length);
    const lc = data.label_counts || {};
    $("run-metrics-mini").textContent = `pass=${lc.pass || 0} reject=${lc.reject || 0} amb=${lc.ambiguous || 0}`;

    const listEl = $("unit-list");
    listEl.innerHTML = units
      .map(
        (u) => `
      <div class="unit-item ${u.audit_unit_id === state.selectedUnitId ? "active" : ""}" data-uid="${escapeHtml(u.audit_unit_id)}">
        <div><strong>${escapeHtml(u.rule_id)}@${escapeHtml(u.rule_version)}</strong> <span class="badge ${u.label === "pass" ? "ok" : u.label === "reject" ? "danger" : "warn"}">${escapeHtml(u.label || u.execution_status)}</span></div>
        <div class="mono-small muted">${escapeHtml(u.audit_unit_id)}</div>
        <div class="muted">${escapeHtml(u.reason_code || "")}</div>
      </div>
    `
      )
      .join("");

    listEl.querySelectorAll(".unit-item").forEach((el) =>
      el.addEventListener("click", () => selectAuditUnit(runId, el.dataset.uid))
    );

    if (units.length > 0) {
      const targetUid =
        state.selectedUnitId && units.some((u) => u.audit_unit_id === state.selectedUnitId)
          ? state.selectedUnitId
          : units[0].audit_unit_id;
      await selectAuditUnit(runId, targetUid);
    }
  }

  async function selectAuditUnit(runId, uid) {
    state.selectedUnitId = uid;
    document.querySelectorAll(".unit-item").forEach((el) => {
      el.classList.toggle("active", el.dataset.uid === uid);
    });
    const detail = await apiFetch(
      `/api/evidence/${encodeURIComponent(runId)}/${encodeURIComponent(uid)}`
    );
    state.currentEvidenceDetail = detail;
    state.currentEvIdx = 0;
    renderEvidenceExplain(detail);
    renderEvidenceCanvas();
  }

  function renderEvidenceExplain(d) {
    $("explain-empty").classList.add("hidden");
    $("explain-fields").classList.remove("hidden");

    $("exp-rule").textContent = `${d.rule_id}@${d.rule_version} (audit_unit_id=${d.audit_unit_id})`;
    $("exp-quote").textContent = d.rule_spec_excerpt;
    $("exp-full-text").textContent = d.rule_full_text;
    $("exp-verdict").innerHTML = `<span class="badge ${d.label === "pass" ? "ok" : d.label === "reject" ? "danger" : "warn"}">${escapeHtml(d.label || d.execution_status)}</span> 适用性: <strong>${escapeHtml(d.applicability)}</strong> | 理由码: <code>${escapeHtml(d.reason_code)}</code>`;
    $("exp-reason").textContent = d.reason_text;

    const evs = d.evidences || [];
    $("exp-locations").innerHTML = evs
      .map(
        (ev, idx) =>
          `<div>[${idx + 1}] 材料 <code>${escapeHtml(ev.material_id)}</code> 第 <strong>${ev.source_page}</strong> 页 | bbox_xyxy=${JSON.stringify(ev.bbox_xyxy)}<br/><span class="muted">${escapeHtml(ev.fact_text)}</span></div>`
      )
      .join("") || "无局部坐标框";

    $("exp-artifact").textContent = `artifact_version=${d.artifact_version}\nartifact_sha256=${d.artifact_sha256}\ntrace_id=${d.trace_id}`;

    // Render page / evidence switcher buttons
    const pager = $("evidence-pager");
    pager.innerHTML = evs
      .map(
        (ev, idx) =>
          `<button class="btn small ${idx === state.currentEvIdx ? "primary" : ""} ev-switch-btn" data-idx="${idx}">证据${idx + 1} (p${ev.source_page})</button>`
      )
      .join("");
    pager.querySelectorAll(".ev-switch-btn").forEach((btn) =>
      btn.addEventListener("click", () => {
        state.currentEvIdx = Number(btn.dataset.idx);
        renderEvidenceExplain(state.currentEvidenceDetail);
        renderEvidenceCanvas();
      })
    );
  }

  function renderEvidenceCanvas() {
    const d = state.currentEvidenceDetail;
    const canvas = $("evidence-canvas");
    const ctx = canvas.getContext("2d");
    const evs = (d && d.evidences) || [];
    if (evs.length === 0) {
      canvas.width = 640;
      canvas.height = 360;
      ctx.fillStyle = "#1e293b";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = "#cbd5e1";
      ctx.font = "15px sans-serif";
      ctx.fillText("当前审核单元无关联视觉材料", 24, 48);
      $("canvas-caption").textContent = "无视觉材料定位坐标";
      return;
    }

    const activeEv = evs[state.currentEvIdx] || evs[0];
    const img = new Image();
    img.onload = () => {
      canvas.width = img.naturalWidth || activeEv.image_width || 1440;
      canvas.height = img.naturalHeight || activeEv.image_height || 1080;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);

      // Draw all evidence bboxes matching current material + source_page
      evs.forEach((ev, idx) => {
        if (ev.material_id !== activeEv.material_id || ev.source_page !== activeEv.source_page) return;
        if (!ev.bbox_xyxy || ev.bbox_xyxy.length !== 4) return;
        const [x0, y0, x1, y1] = ev.bbox_xyxy;
        const isCurrent = idx === state.currentEvIdx;
        ctx.strokeStyle = isCurrent ? "#ef4444" : "#f59e0b";
        ctx.lineWidth = isCurrent ? 5 : 3;
        ctx.strokeRect(x0, y0, Math.max(4, x1 - x0), Math.max(4, y1 - y0));

        ctx.fillStyle = isCurrent ? "rgba(239, 68, 68, 0.88)" : "rgba(245, 158, 11, 0.85)";
        const label = `#${idx + 1} ${ev.fact_text.slice(0, 28)}`;
        ctx.font = "bold 18px sans-serif";
        const tw = ctx.measureText(label).width + 14;
        const ty = y0 > 30 ? y0 - 28 : y1 + 4;
        ctx.fillRect(x0, ty, tw, 26);
        ctx.fillStyle = "#ffffff";
        ctx.fillText(label, x0 + 6, ty + 19);
      });

      $("canvas-caption").textContent =
        `材料=${activeEv.material_id} | 页码=${activeEv.source_page} | 像素尺寸=${canvas.width}x${canvas.height} | bbox_xyxy=${JSON.stringify(activeEv.bbox_xyxy)}`;
    };
    img.src = activeEv.image_url;
  }

  // ==================== View 4: Versions ====================
  async function loadVersions() {
    const data = await apiFetch("/api/versions");
    const versions = data.versions || [];
    $("versions-tbody").innerHTML = versions
      .map(
        (v) => `
      <tr class="${v.is_active ? "selected-row" : ""}">
        <td class="mono-small"><strong>${escapeHtml(v.version_id)}</strong></td>
        <td>${escapeHtml(v.version_label)}</td>
        <td class="mono-small">${escapeHtml((v.artifact_sha256 || "").slice(0, 16))}...</td>
        <td>${v.is_active ? '<span class="badge ok">当前活动</span>' : '<span class="badge">历史版本</span>'}</td>
        <td>
          ${
            v.is_active
              ? '<span class="muted">已绑定</span>'
              : `<button class="btn small primary act-ver-btn" data-vid="${escapeHtml(v.version_id)}">激活</button>
                 <button class="btn small warn rb-ver-btn" data-vid="${escapeHtml(v.version_id)}" data-sha="${escapeHtml(v.artifact_sha256)}">回滚至此版本</button>`
          }
        </td>
      </tr>
    `
      )
      .join("");

    $("versions-tbody").querySelectorAll(".act-ver-btn").forEach((b) =>
      b.addEventListener("click", () => activateVersion(b.dataset.vid))
    );
    $("versions-tbody").querySelectorAll(".rb-ver-btn").forEach((b) =>
      b.addEventListener("click", () => rollbackVersion(b.dataset.vid, b.dataset.sha))
    );

    const opts = versions
      .map((v) => `<option value="${escapeHtml(v.version_id)}">${escapeHtml(v.version_id)} (${escapeHtml(v.source_type)})</option>`)
      .join("");
    $("cmp-base-ver").innerHTML = opts;
    $("cmp-cand-ver").innerHTML = opts;
  }

  async function activateVersion(versionId) {
    try {
      const res = await apiFetch("/api/versions/activate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ version_id: versionId }),
      });
      await refreshBootstrap();
      await loadVersions();
      showToast(`已激活版本 ${res.active_version.version_id}`);
    } catch (err) {
      showToast(`激活失败: ${err.message}`);
    }
  }

  async function rollbackVersion(versionId, sha256) {
    try {
      const res = await apiFetch("/api/versions/rollback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target_version_id: versionId, expected_sha256: sha256 || null }),
      });
      await refreshBootstrap();
      await loadVersions();
      showToast(`已回滚至基线版本 ${res.active_version.version_id} (${res.active_version.artifact_sha256.slice(0, 12)})`);
    } catch (err) {
      showToast(`回滚失败: ${err.message}`);
    }
  }

  async function runVersionCompare() {
    try {
      const res = await apiFetch("/api/versions/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          base_version_id: $("cmp-base-ver").value,
          candidate_version_id: $("cmp-cand-ver").value,
          eval_input: $("cmp-eval-input").value.trim(),
          base_outputs: $("cmp-base-out").value.trim(),
          candidate_outputs: $("cmp-cand-out").value.trim(),
          references_path: $("cmp-ref-path").value.trim(),
        }),
      });
      $("compare-kpi").classList.remove("hidden");
      $("cmp-fixed").textContent = res.fixed_count;
      $("cmp-regressed").textContent = res.new_error_count;
      $("cmp-unchanged").textContent = res.unchanged_count;

      $("compare-diff-tbody").innerHTML = (res.diff_items || [])
        .map(
          (d) => `
        <tr>
          <td><strong>${escapeHtml(d.rule_key || "")}</strong></td>
          <td>${d.fixed_count ?? 0}</td>
          <td>${d.regressed_count ?? 0}</td>
          <td>${d.unchanged_count ?? 0}</td>
          <td class="mono-small">${d.delta_quality == null ? "-" : Number(d.delta_quality).toFixed(4)}</td>
        </tr>
      `
        )
        .join("");
      showToast("版本对比完成");
    } catch (err) {
      showToast(`对比失败: ${err.message}`);
    }
  }

  // ==================== View 5: Plugins ====================
  async function loadPlugins() {
    const data = await apiFetch("/api/plugins");
    $("plugins-tbody").innerHTML = (data.plugins || [])
      .map(
        (p) => `
      <tr>
        <td><strong>${escapeHtml(p.plugin_id)}</strong><div class="muted">${escapeHtml(p.description)}</div></td>
        <td>${escapeHtml(p.version)}</td>
        <td>${p.timeout_sec}s</td>
        <td>${p.enabled ? '<span class="badge ok">已启用</span>' : '<span class="badge danger">已禁用 (0调用)</span>'}</td>
        <td>
          <button class="btn small toggle-plugin-btn" data-pid="${escapeHtml(p.plugin_id)}" data-next="${!p.enabled}">
            ${p.enabled ? "禁用插件" : "启用插件"}
          </button>
        </td>
      </tr>
    `
      )
      .join("");

    $("plugins-tbody").querySelectorAll(".toggle-plugin-btn").forEach((b) =>
      b.addEventListener("click", async () => {
        const nextEnabled = b.dataset.next === "true";
        await apiFetch(`/api/plugins/${encodeURIComponent(b.dataset.pid)}/toggle`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: nextEnabled }),
        });
        await loadPlugins();
        showToast(`插件 ${b.dataset.pid} 已${nextEnabled ? "启用" : "禁用"}`);
      })
    );
  }

  async function runEvaluationFromForm() {
    try {
      const res = await apiFetch("/api/evaluate/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          eval_input: $("eval-input-path").value.trim(),
          outputs_path: $("eval-output-path").value.trim(),
          references_path: $("eval-ref-path").value.trim(),
          baseline_outputs: $("eval-base-path").value.trim() || null,
          use_vlm: $("eval-use-vlm").checked,
        }),
      });
      const cards = res.error_cards || [];
      renderActionErrorCard($("plugins-error-slot"), cards[0] || null);
      $("eval-result-box").classList.remove("hidden");
      $("eval-report-id").textContent = res.report_id;
      $("eval-call-counts").innerHTML = Object.entries(res.call_counts || {})
        .map(([pid, cnt]) => `<div class="kpi-chip">${escapeHtml(pid)}: <strong>${cnt} 次调用</strong></div>`)
        .join("");
      $("eval-reports-pre").textContent = JSON.stringify(res.reports_by_plugin, null, 2);
      showToast(`隔离评测完成 (${res.report_id})`);
    } catch (err) {
      showToast(`评测运行失败: ${err.message}`);
    }
  }

  // ==================== Bootstrap & Wiring ====================
  async function refreshBootstrap() {
    const boot = await apiFetch("/api/bootstrap");
    state.bootstrap = boot;
    renderTopBar(boot);

    const dp = boot.default_paths || {};
    if (dp.rules_pack_dir && !$("rule-path-input").value) $("rule-path-input").value = dp.rules_pack_dir;
    if (dp.dev_inputs_path && !$("infer-input-path").value) $("infer-input-path").value = dp.dev_inputs_path;
    if (dp.dev_inputs_path && !$("cmp-eval-input").value) $("cmp-eval-input").value = dp.dev_inputs_path;
    if (dp.baseline_predictions_path && !$("cmp-base-out").value) $("cmp-base-out").value = dp.baseline_predictions_path;
    if (dp.dev_references_path && !$("cmp-ref-path").value) $("cmp-ref-path").value = dp.dev_references_path;
    if (dp.dev_inputs_path && !$("eval-input-path").value) $("eval-input-path").value = dp.dev_inputs_path;
    if (!$("eval-output-path").value) $("eval-output-path").value = dp.current_predictions_path || dp.baseline_predictions_path || "";
    if (dp.dev_references_path && !$("eval-ref-path").value) $("eval-ref-path").value = dp.dev_references_path;
  }

  function wireEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) =>
      btn.addEventListener("click", () => {
        switchView(btn.dataset.view);
        if (btn.dataset.view === "rules") loadRules();
        if (btn.dataset.view === "builds") loadBuilds();
        if (btn.dataset.view === "evidence") loadInferRuns();
        if (btn.dataset.view === "versions") loadVersions();
        if (btn.dataset.view === "plugins") loadPlugins();
      })
    );

    // P-UX-01 5 top quick-action entrypoints
    $("quick-import-rules").addEventListener("click", () => {
      switchView("rules");
      const val = $("rule-path-input").value.trim();
      if (val) importRulesByPath(val);
      else $("rule-path-input").focus();
    });
    $("quick-single-build").addEventListener("click", () => {
      switchView("builds");
      loadBuilds();
      $("single-build-rule-id").focus();
    });
    $("quick-evidence").addEventListener("click", () => {
      switchView("evidence");
      loadInferRuns();
    });
    $("quick-activate").addEventListener("click", () => {
      switchView("versions");
      loadVersions();
    });
    $("quick-rollback").addEventListener("click", () => {
      switchView("versions");
      loadVersions();
    });

    // Rules view
    $("btn-import-path").addEventListener("click", () => importRulesByPath($("rule-path-input").value.trim()));
    $("rule-file-input").addEventListener("change", (e) => {
      if (e.target.files && e.target.files[0]) importRulesByFile(e.target.files[0]);
    });
    $("btn-refresh-rules").addEventListener("click", loadRules);
    $("rule-group-filter").addEventListener("change", loadRules);
    $("btn-close-rule-text").addEventListener("click", () => $("rule-text-card").classList.add("hidden"));

    // Builds view
    $("btn-start-single-build").addEventListener("click", () =>
      triggerSingleBuild($("single-build-rule-id").value.trim(), $("single-build-rule-ver").value.trim())
    );
    $("btn-start-batch-build").addEventListener("click", triggerBatchBuild);
    $("btn-refresh-builds").addEventListener("click", loadBuilds);
    $("btn-filter-job-items").addEventListener("click", () => {
      if (state.selectedJobId) loadJobItems(state.selectedJobId);
    });
    $("job-item-status-filter").addEventListener("change", () => {
      if (state.selectedJobId) loadJobItems(state.selectedJobId);
    });

    // Evidence view
    $("infer-run-select").addEventListener("change", (e) => loadRunUnits(e.target.value));
    $("btn-run-infer-active").addEventListener("click", () => $("infer-launch-card").classList.toggle("hidden"));
    $("btn-cancel-run-infer").addEventListener("click", () => $("infer-launch-card").classList.add("hidden"));
    $("btn-confirm-run-infer").addEventListener("click", async () => {
      const submit = $("btn-confirm-run-infer");
      submit.disabled = true;
      try {
        const res = await apiFetch("/api/infer/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            input_path: $("infer-input-path").value.trim(),
            no_vlm: $("infer-no-vlm").checked,
          }),
        });
        $("infer-launch-card").classList.add("hidden");
        state.pendingInfer = {jobId: res.job_id, runId: res.run_id};
        state.selectedJobId = res.job_id;
        switchView("builds");
        await loadBuilds();
        showToast(`审核任务已提交，可离开页面：${res.job_id}`);
      } catch (err) {
        showToast(`推理提交失败: ${err.message}`);
      } finally {
        submit.disabled = false;
      }
    });
    $("btn-export-csv").addEventListener("click", () => {
      if (state.selectedRunId) window.location.href = `/api/results/${encodeURIComponent(state.selectedRunId)}/export?fmt=csv`;
    });
    $("btn-export-jsonl").addEventListener("click", () => {
      if (state.selectedRunId) window.location.href = `/api/results/${encodeURIComponent(state.selectedRunId)}/export?fmt=jsonl`;
    });

    // Versions view
    $("btn-run-compare").addEventListener("click", runVersionCompare);

    // Plugins view
    $("btn-run-eval").addEventListener("click", runEvaluationFromForm);
  }

  window.addEventListener("DOMContentLoaded", async () => {
    wireEvents();
    await refreshBootstrap();
    await Promise.all([loadRules(), loadBuilds(), loadInferRuns(), loadVersions(), loadPlugins()]);
    let refreshing = false;
    setInterval(async () => {
      if (refreshing) return;
      refreshing = true;
      try { await loadBuilds(); } catch (_) { /* Retry on the next tick after a server restart. */ }
      finally { refreshing = false; }
    }, 2000);
  });
})();
