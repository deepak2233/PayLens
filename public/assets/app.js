const byId = (id) => document.getElementById(id);
const escapeHtml = (value) => String(value ?? "—").replace(/[&<>"']/g, (char) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]
));
const number = new Intl.NumberFormat(undefined);
const integer = (value) => value == null ? "—" : number.format(value);
const percent = (value, digits = 2) => value == null ? "—" : value.toFixed(digits) + "%";
const pp = (value) => value == null ? "—" : (value > 0 ? "+" : "") + value.toFixed(2) + " pp";
const color = (value) => value < 0 ? "loss" : value > 0 ? "gain" : "";
const dateText = (value) => value ? new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
}).format(new Date(value)) + " UTC" : "—";
const verdicts = { review_candidate: "Human review candidate", inconclusive: "Inconclusive", hold: "Hold", invalid: "Invalid readout" };
const sources = new Map();
const requests = new Map();
let lastReport = null;
let active = "investigate";
let chartObserver;

async function request(path, options = {}) {
  const response = await fetch(path, { ...options, signal: options.signal ?? AbortSignal.timeout(25000) });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === "string" ? body.detail : "Request failed (" + response.status + ")");
  }
  return response.json();
}

function setStatus(view, message, error = false) {
  const status = byId(view + "-status");
  status.textContent = message;
  status.classList.toggle("error", error);
}

function stat(title, value, detail, tone = "") {
  return `<div class="stat"><span>${escapeHtml(title)}</span><strong class="${tone}">${escapeHtml(value)}</strong>
    <small>${escapeHtml(detail)}</small></div>`;
}

function table(headers, rows, numeric = [], label = "") {
  return `<div class="table-wrap"><table aria-label="${escapeHtml(label)}"><thead><tr>${headers.map((text, i) =>
    `<th scope="col" class="${numeric.includes(i) ? "num" : ""}">${escapeHtml(text)}</th>`).join("")}
    </tr></thead><tbody>${rows.map((row) => `<tr>${row.map((text, i) =>
    `<td class="${numeric.includes(i) ? "num" : ""}">${escapeHtml(text)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

function sourceStatus(data) {
  if (data.source.type === "ontology") return `${data.source.title} · ${Math.round(data.duration_ms)} ms`;
  const observed = data.report?.windows?.observed_through ?? data.report?.observed_through ?? data.source.observed_through
    ?? data.result?.readout?.observed_through;
  const coverage = { fixture: "Fixture coverage", attested: "Source coverage attested",
    latest_event_only: "Latest event only · source coverage unverified" }[data.source.coverage] ?? "Registered readout";
  return `Data through ${dateText(observed)} · ${coverage} · ${Math.round(data.duration_ms)} ms`;
}

function renderIncident(data, target) {
  const r = data.report;
  const a = r.attribution;
  const top = r.incident.largest_loss;
  const name = top ? `${top.method.toUpperCase()} · ${top.gateway}` : "No negative route contribution";
  const changes = r.incident.nearby_changes.map((change) => `${change.change_id} · ${dateText(change.deployed_at)}`);
  const stages = [["Started", "started"], ["Method selected within SLA", "selected"], ["Initiated within SLA", "initiated"],
    ["Success within SLA", "success_sla"], ["Failure within SLA", "fail_sla"], ["No terminal within SLA", "no_terminal_within_sla"]];
  target.innerHTML = `
    <section class="panel summary"><div class="summary-head"><div><span class="eyebrow">What happened</span>
      <h2>${escapeHtml(incidentHeadline(r))}</h2></div></div><p class="narrative">${escapeHtml(incidentSummary(r))}</p>
      <p class="panel-description"><a href="#investigate">Run the investigator</a> for a full diagnosis with issuer-bank drill-down and change linking.</p></section>
    <div class="stats">
      ${stat("Success within SLA", percent(r.current.success_within_sla_pct), "Baseline " + percent(r.baseline.success_within_sla_pct))}
      ${stat("Change vs baseline", pp(r.delta_pp), "Mature cohorts of equal duration", color(r.delta_pp))}
      ${stat("Mature starts", integer(r.current.started), "Baseline " + integer(r.baseline.started))}
      ${stat("Still maturing", integer(r.recent_attempts), "Starts after the mature cutoff")}
    </div>
    <div class="grid">
      <section class="panel">
        <h2>Hourly success within SLA</h2>
        <p class="panel-description">${r.outcome_minutes}-minute outcome window · aligned by hours from each cohort start</p>
        <div class="chart-wrap"><canvas role="img" aria-label="Current and baseline hourly success rates. Exact points are in the hourly data table."></canvas></div>
        <div class="legend"><span><i></i>Current cohort</span><span><i></i>Baseline cohort</span><span><i></i>Current, settled-only</span><span><i></i>Onset and changes</span></div>
        <details><summary>Hourly data</summary>${table(["Cohort", "UTC hour", "Starts", "Success within SLA"],
          r.hourly.map((b) => [b.cohort, dateText(b.hour + ":00:00Z"), integer(b.started), percent(b.success_within_sla_pct)]),
          [2, 3], "Hourly cohort data")}</details>
      </section>
      <section class="panel">
        <h2>What contributed to the change</h2>
        <div class="signal">
          <strong>${escapeHtml(name)}</strong>
          <small>${top ? escapeHtml(`${percent(top.baseline.success_within_sla_pct)} → ${percent(top.current.success_within_sla_pct)} · ${integer(top.current.started)} mature starts`)
            : "Compare route rates and traffic shares below."}</small>
        </div>
        ${waterfall(r)}
        <dl class="breakdown">
          ${[["Within-route performance", a?.within_pp], ["Routing mix", a?.mix_pp], ["Routes appearing or disappearing", a?.unmatched_pp]]
          .map(([label, value]) => `<div><dt>${label}</dt><dd class="${color(value)}">${pp(value)}</dd></div>`).join("")}
          <div><dt>Late terminals already observed</dt><dd>${integer(r.current.later)}</dd></div>
          <div><dt>Still unresolved at cutoff</dt><dd>${integer(r.current.unresolved_at_cutoff)}</dd></div>
          <div><dt>Gateway timeouts within SLA</dt><dd>${integer(r.current.timeout_sla)} · ${integer(r.baseline.timeout_sla)} prior</dd></div>
          <div><dt>Success among observed terminals</dt><dd>${percent(r.current.settled_only_success_pct)}</dd></div>
        </dl>
        <p class="panel-description">${r.incident.onset_hour_utc ? "First sustained drop around " +
          escapeHtml(dateText(r.incident.onset_hour_utc + ":00:00Z")) + "." : "No sustained hourly drop met the screening thresholds."}
          ${changes.length ? " Nearby change " + escapeHtml(changes.join(", ")) + " provides timing evidence." : ""}</p>
      </section>
    </div>
    <div class="grid equal">
      <section class="panel">
        <h2>Payment funnel</h2>
        <p class="panel-description">${escapeHtml(dateText(r.windows.current_start))} to ${escapeHtml(dateText(r.windows.mature_end))}</p>
        ${table(["Stage", "Baseline", "Current"], stages.map(([label, key]) =>
          [label, integer(r.baseline[key]), integer(r.current[key])]), [1, 2], "Payment funnel stages")}
        ${r.excluded_without_start ? `<p class="panel-description">${integer(r.excluded_without_start)} projections lacked a matching start event.</p>` : ""}
      </section>
      <section class="panel">
        <h2>Route contributions</h2>
        <p class="panel-description">Sorted by impact on overall success</p>
        ${r.segments.length ? table(["Route", "Previous SLA", "Current SLA", "Current share", "Impact"],
          r.segments.map((s) => [s.method.toUpperCase() + " · " + s.gateway, percent(s.baseline.success_within_sla_pct),
            percent(s.current.success_within_sla_pct), percent(s.current_share_pct, 1), pp(s.impact_pp)]),
          [1, 2, 3, 4], "Route contributions") : '<p class="empty">Both cohorts need eligible starts.</p>'}
      </section>
    </div>`;
  const canvas = target.querySelector("canvas");
  chartObserver?.disconnect();
  chartObserver = new ResizeObserver(() => drawChart(canvas, r));
  chartObserver.observe(canvas);
  drawChart(canvas, r);
}

function drawChart(canvas, report) {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (width < 100 || height < 100) return;
  const ratio = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const points = report.hourly;
  const rates = points.map((v) => v.success_within_sla_pct).filter((v) => v != null);
  const min = Math.max(0, Math.min(80, Math.floor(Math.min(...rates, 100) / 10) * 10));
  const left = 39, top = 10, plotWidth = width - 52, plotHeight = height - 33;
  const { baseline_start: baseline, current_start: current, mature_end: matureEnd } = report.windows;
  const hours = (Date.parse(matureEnd) - Date.parse(current)) / 3600000;
  const x = (elapsed) => left + Math.max(0, elapsed) * plotWidth / hours;
  const y = (rate) => top + (100 - rate) * plotHeight / (100 - min);
  ctx.font = "10px ui-monospace, monospace";
  ctx.textBaseline = "middle";
  ctx.lineWidth = 1;
  for (let tick = 0; tick <= 4; tick++) {
    const rate = 100 - (100 - min) * tick / 4;
    const pos = y(rate);
    ctx.strokeStyle = "#30394e";
    ctx.beginPath(); ctx.moveTo(left, pos); ctx.lineTo(left + plotWidth, pos); ctx.stroke();
    ctx.fillStyle = "#9eaec9";
    ctx.fillText(Math.round(rate) + "%", 2, pos);
  }
  for (let tick = 0; tick <= 4; tick++) {
    const h = Math.round(hours * tick / 4);
    ctx.fillText("+" + h + "h", x(h) - (tick === 4 ? 21 : 0), height - 7);
  }
  let labelRow = 0;
  const marker = (stamp, text, stroke) => {
    const elapsed = (Date.parse(stamp) - Date.parse(current)) / 3600000;
    if (elapsed < 0 || elapsed > hours) return;
    ctx.save();
    ctx.strokeStyle = stroke; ctx.fillStyle = stroke; ctx.setLineDash([3, 3]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x(elapsed), top); ctx.lineTo(x(elapsed), top + plotHeight); ctx.stroke();
    ctx.fillText(text, Math.min(x(elapsed) + 4, left + plotWidth - 60), top + 8 + 12 * (labelRow++ % 3));
    ctx.restore();
  };
  if (report.incident.onset_hour_utc) marker(report.incident.onset_hour_utc + ":00:00Z", "onset", "#f2a65a");
  (report.incident.changes_in_window ?? report.incident.nearby_changes).forEach((change, i) =>
    marker(change.deployed_at, change.change_id, i % 2 ? "#d9b26b" : "#e8c37a"));
  for (const [period, start, stroke, key] of [["baseline", baseline, "#8595b4", "success_within_sla_pct"],
    ["current", current, "#a1aaff", "success_within_sla_pct"], ["settled", current, "#64e0b2", "settled_only_success_pct"]]) {
    const cohort = period === "settled" ? "current" : period;
    const series = points.filter((point) => point.cohort === cohort && point[key] != null);
    let last = null;
    const markers = [];
    ctx.strokeStyle = stroke;
    ctx.lineWidth = period === "current" ? 2.3 : 1.45;
    ctx.lineJoin = "round";
    ctx.setLineDash(period === "baseline" ? [5, 4] : period === "settled" ? [2, 3] : []);
    ctx.beginPath();
    for (const bucket of series) {
      const elapsed = (Date.parse(bucket.hour + ":00:00Z") - Date.parse(start)) / 3600000;
      const px = x(elapsed), py = y(Math.max(min, bucket[key]));
      if (last === null || elapsed - last > 1.1) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
      last = elapsed;
      markers.push([px, py]);
    }
    ctx.stroke();
    if (series.length < 30 && period === "current") {
      ctx.fillStyle = stroke;
      for (const [px, py] of markers) {
        ctx.beginPath(); ctx.arc(px, py, 2.4, 0, Math.PI * 2); ctx.fill();
      }
    }
  }
}

function renderExperiment(data, target) {
  const r = data.report;
  const label = verdicts[r.verdict] ?? "Readout";
  const state = { review_candidate: "pass", invalid: "fail", hold: "fail", inconclusive: "pending" }[r.verdict];
  const e = r.effect;
  const armRows = Object.entries(r.arms).map(([arm, counts]) => [arm, integer(counts.assigned), integer(counts.mature),
    integer(counts.attempted), integer(counts.mature - counts.attempted), integer(counts.converted)]);
  const gates = r.gates.map(({ name, state }) =>
    `<div><dt>${escapeHtml(name)}</dt><dd><span class="pill ${state}">${state}</span></dd></div>`).join("");
  target.innerHTML = `
    <div class="stats">
      ${stat("Decision", label, "Rollout requires human approval", state === "fail" ? "loss" : "")}
      ${stat("Assigned users", integer(Object.values(r.arms).reduce((sum, arm) => sum + arm.assigned, 0)), "Randomized user denominator")}
      ${stat("Treatment effect", pp(e?.delta_pp), e ? "95% CI " + e.ci95_pp.map(pp).join(" to ") : "Available at the fixed horizon", color(e?.delta_pp))}
      ${stat("Control → treatment", e ? percent(e.control_pct, 1) + " → " + percent(e.treatment_pct, 1) : "—", "Success per eligible assigned user")}
    </div>
    <div class="grid equal">
      <section class="panel">
        <h2>Assignment and outcome counts</h2>
        <p class="panel-description">Conversion counts a successful payment within ${r.protocol.outcome_hours} hours of assignment.</p>
        ${table(["Arm", "Assigned", "Mature", "Started", "No start", "Converted"], armRows, [1, 2, 3, 4, 5], "Assigned experiment users")}
        <p class="panel-description">Fixed readout available from ${escapeHtml(dateText(r.final_after))}. SRM p-value ${r.srm.p_value == null ? "—" : r.srm.p_value.toPrecision(3)}.</p>
      </section>
      <section class="panel">
        <h2>Decision gates <span class="pill ${state}">${escapeHtml(label)}</span></h2>
        <dl class="breakdown">${gates}</dl>
      </section>
    </div>
    <section class="panel">
      <h2>Guardrail margins</h2>
      <p class="panel-description">An upper confidence bound above the allowed increase keeps a guardrail from passing.</p>
      ${r.guardrails.length ? table(["Guardrail", "Control users", "Treatment users", "Risk difference interval", "Max increase", "Status"],
        r.guardrails.map((g) => [g.name.replaceAll("_", " "), integer(g.control_events), integer(g.treatment_events),
          g.ci_pp.map(pp).join(" to "), pp(g.margin_pp), g.state]), [1, 2, 3, 4], "Guardrail margins") : '<p class="empty">Guardrail readout is pending the experiment gates.</p>'}
    </section>`;
}

function renderEvidence() {
  const target = byId("evidence-content");
  if (!lastReport) {
    target.innerHTML = '<p class="empty">Run an investigation, incident or experiment to see its query evidence.</p>';
    return;
  }
  const info = lastReport;
  target.innerHTML = `<div class="stack">
    <section class="panel">
      <h2>${escapeHtml(info.source.title)}</h2>
      <p class="panel-description">${escapeHtml(sourceStatus(info))}</p>
      <p class="meta">Run ID ${escapeHtml(info.run_id)}</p>
      <p class="meta">${info.report?.metric ? `Metric ${escapeHtml(info.report.metric.id)} · version ${info.report.metric.version}`
        : `Investigator verdict ${escapeHtml(info.result.verdict_label)} · ontology v${escapeHtml(info.ontology_version)}`}</p>
      ${info.question ? `<p class="meta">Question: ${escapeHtml(info.question)}</p>` : ""}
    </section>
    ${info.evidence.length ? "" : '<p class="empty">This answer used the ontology only, so no payment queries ran.</p>'}
    ${info.evidence.map((q) => `<section class="panel">
      <div class="measure"><h2>${escapeHtml(q.template)}</h2><span class="pill">${integer(q.rows)} rows · ${integer(q.duration_ms)} ms</span></div>
      <p class="meta">SQL SHA-256 ${escapeHtml(q.sha256)}</p>
      <details><summary>Bound parameters and SQL</summary><pre>${escapeHtml(JSON.stringify(q.params, null, 2))}</pre>
      <pre>${escapeHtml(q.sql)}</pre></details>
      </section>`).join("")}</div>`;
}

function sourceLink(label, url) {
  const link = new URL(url);
  if (link.protocol !== "https:") return "";
  return `<a class="source-link" href="${escapeHtml(link.href)}" target="_blank" rel="noopener">${escapeHtml(label)} ↗</a>`;
}

function renderBenchmarks(data, target) {
  const s = data.shoppers, u = data.upworthy, b = data.pix;
  target.innerHTML = `<div class="benchmark-grid">
    <section class="panel"><span class="source-badge public">Observed shopping sessions</span>
      <h2>UCI online shoppers</h2><p class="panel-description">Purchase conversion by visitor group.</p>
      <div class="measure"><strong>${percent(s.conversion_pct)}</strong><span class="meta">${integer(s.sessions)} sessions</span></div>
      ${table(["Visitor group", "Sessions", "Purchase"], s.groups.map((g) =>
      [g.group.replaceAll("_", " "), integer(g.sessions), percent(g.conversion_pct)]), [1, 2], "UCI shopper sessions")}
      ${sourceLink("UCI source · CC BY 4.0", s.url)}
    </section>
    <section class="panel"><span class="source-badge public">Randomized headline tests</span>
      <h2>Upworthy archive</h2>
      <p class="panel-description">${integer(u.evaluated_tests)} eligible tests · ${integer(u.excluded_risk)} excluded for documented randomization risk.</p>
      <label class="field" for="archive-test">Published test sample</label>
      <select id="archive-test">${u.samples.map((sample, i) => `<option value="${i}">Test ${escapeHtml(sample.id.slice(0, 10))}</option>`).join("")}</select>
      <div id="archive-readout"></div>
      ${sourceLink("Archive source · CC BY 4.0", u.url)}
    </section>
    ${b ? `<section class="panel"><span class="source-badge public">Published payment infrastructure</span>
      <h2>Banco Central do Brasil · Pix</h2><p class="panel-description">SPI availability index and the regulator’s monthly minimum.</p>
      ${table(["Month", "Availability", "Minimum"], b.months.slice(0, 6).map((m) => [m.month, percent(m.index_pct, 4), percent(m.floor_pct)]), [1, 2], "SPI availability")}
      <p class="panel-description">Network availability measures service uptime. It cannot measure individual checkout or authorization success.</p>
      ${sourceLink("BCB source · ODbL", b.url)}</section>` : ""}
  </div><p class="panel-description">Published datasets measure different outcomes. The replay scenarios use synthetic gateway events.</p>`;
  function selectArchive() {
    const selected = u.samples[Number(byId("archive-test").value)];
    byId("archive-readout").innerHTML = selected ?
      table(["Arm", "Impressions", "Clicks"], selected.arms.map((arm, i) => ["Arm " + (i + 1), integer(arm[0]), integer(arm[1])]),
        [1, 2], "Upworthy aggregate counts") +
      `<p class="panel-description">Screening estimate ${pp(selected.delta_pp)} · adjusted ${escapeHtml(pValue(selected.adjusted_p))}
      · SRM ${selected.srm_ok ? "pass" : "flagged"}. Aggregate headline results are exploratory.</p>` :
      "<p>No benchmark tests passed input validation.</p>";
  }
  byId("archive-test").addEventListener("change", selectArchive);
  selectArchive();
}


function incidentHeadline(r) {
  if (r.delta_pp == null) return "Both cohorts need eligible starts";
  if (Math.abs(r.delta_pp) < 2) return "No material change";
  const hidden = (r.current.settled_only_success_pct - r.baseline.settled_only_success_pct) - r.delta_pp;
  if (hidden >= 3) return "Payments are confirming late";
  return Math.abs(r.attribution.mix_pp) > Math.abs(r.attribution.within_pp) ? "Traffic moved to a weaker route" :
    (r.incident.largest_loss ? r.incident.largest_loss.gateway + " got worse" : "Route performance fell");
}

function incidentSummary(r) {
  if (r.delta_pp == null) return "Choose a scope where both cohorts have mature starts.";
  const a = r.attribution, top = r.incident.largest_loss;
  const parts = [`Success within ${r.outcome_minutes} minutes moved ${pp(r.delta_pp)} (${percent(r.baseline.success_within_sla_pct)} → ${percent(r.current.success_within_sla_pct)}).`];
  if (Math.abs(r.delta_pp) < 2) return parts.concat("That is within normal variation.").join(" ");
  const settled = r.current.settled_only_success_pct - r.baseline.settled_only_success_pct;
  if (settled - r.delta_pp >= 3) parts.push(`Settled-only success moved just ${pp(settled)}, so most of the loss is confirmations arriving after the SLA, not failures.`);
  else if (Math.abs(a.mix_pp) > Math.abs(a.within_pp)) parts.push(`Routing mix explains ${pp(a.mix_pp)}: traffic moved toward ${top ? top.method.toUpperCase() + " · " + top.gateway : "a weaker route"} while route performance changed ${pp(a.within_pp)}.`);
  else parts.push(`Route performance explains ${pp(a.within_pp)}, led by ${top ? top.method.toUpperCase() + " · " + top.gateway : "no single route"}.`);
  if (r.incident.onset_hour_utc) {
    const ids = r.incident.nearby_changes.map((c) => c.change_id);
    parts.push(`It started around ${dateText(r.incident.onset_hour_utc + ":00:00Z")}${ids.length ? ", shortly after " + ids.join(", ") : ""}.`);
  }
  return parts.join(" ");
}

function waterfall(r) {
  if (!r.attribution) return "";
  const a = r.attribution, base = r.baseline.success_within_sla_pct, cur = r.current.success_within_sla_pct;
  const rows = [["Baseline", 0, base], ["Within route", base, base + a.within_pp],
    ["Routing mix", base + a.within_pp, base + a.within_pp + a.mix_pp],
    ["Appearing routes", base + a.within_pp + a.mix_pp, cur], ["Current", 0, cur]];
  const levels = rows.flatMap(([, s, e], i) => i === 0 || i === 4 ? [e] : [s, e]);
  const lo = Math.floor(Math.min(...levels) - 1), hi = Math.ceil(Math.max(...levels) + 0.5);
  const sx = (v) => 118 + (Math.max(lo, v) - lo) * 190 / (hi - lo);
  return `<svg class="waterfall" viewBox="0 0 320 ${rows.length * 22 + 6}" role="img"
    aria-label="Waterfall from baseline ${percent(base)} to current ${percent(cur)}: within ${pp(a.within_pp)}, mix ${pp(a.mix_pp)}, appearing routes ${pp(a.unmatched_pp)}">
    ${rows.map(([name, s, e], i) => {
      const total = i === 0 || i === 4;
      const x1 = total ? sx(lo) : sx(Math.min(s, e)), x2 = total ? sx(e) : sx(Math.max(s, e));
      const tone = total ? "total" : e < s - 1e-9 ? "neg" : e > s + 1e-9 ? "pos" : "flat";
      return `<text x="0" y="${i * 22 + 16}">${name}</text><rect class="${tone}" x="${x1}" y="${i * 22 + 5}" width="${Math.max(1.5, x2 - x1)}" height="14" rx="2"></rect>
        <text class="value" x="316" y="${i * 22 + 16}" text-anchor="end">${total ? percent(e, 1) : pp(e - s)}</text>`;
    }).join("")}</svg>`;
}

// ---------------------------------------------------------------- version 2
const SVG = "http://www.w3.org/2000/svg";
const pValue = (p) => p == null ? "—" : p < 0.001 ? "p < 0.001" : "p = " + Number(p).toPrecision(2);
const words = (value) => String(value ?? "").replaceAll("_", " ");
const money = (value) => value == null ? "—" : "₹" + number.format(Math.round(value));
const statusPill = { supported: "pass", explained: "pending", refuted: "muted", untestable: "pending",
  not_required: "muted", linked: "pass", rejected: "muted", pending: "pending" };
const statusText = { supported: "Supported", explained: "Explained by another cause", refuted: "Refuted",
  untestable: "Not testable", not_required: "Not required", linked: "Linked", rejected: "Rejected",
  pending: "Pending (budget)" };
const scopeChips = (s) => [`${s.window_hours} h cohort`, `${s.outcome_minutes} min SLA`,
  s.method ? `${s.method.toUpperCase()} only` : "All rails",
  s.baseline_lag_hours === s.window_hours ? "Previous window baseline" :
    s.baseline_lag_hours === 24 ? "Same hours yesterday" : `Baseline ${s.baseline_lag_hours} h earlier`];

function chips(items, empty = "None") {
  return items.length ? `<span class="chip-row">${items.map((item) => `<span class="chip">${escapeHtml(item)}</span>`).join("")}</span>`
    : `<span class="faint">${escapeHtml(empty)}</span>`;
}

function meter(score) {
  return `<svg class="meter" viewBox="0 0 100 6" role="img" aria-label="Score ${Math.round(score * 100)} of 100">
    <rect class="track" width="100" height="6" rx="3"></rect><rect class="fill" width="${Math.max(0, Math.min(100, score * 100))}" height="6" rx="3"></rect></svg>`;
}

function evidenceNames(data, ids) {
  const names = [...new Set(ids.map((i) => data.evidence[i]?.template).filter(Boolean))];
  return names.length ? names.join(", ") : "derived from earlier evidence";
}

function claimList(data, claims) {
  if (!claims.length) return '<p class="empty">This answer comes from the ontology, not from payment data.</p>';
  return `<ul class="claims">${claims.map((c) => `<li><span class="check ${c.verified ? "ok" : "bad"}" aria-label="${c.verified ? "Verified" : "Unverified"}">${c.verified ? "✓" : "!"}</span>
    <div>${escapeHtml(c.text)}<small class="meta">Step ${c.step + 1} · ${escapeHtml(c.tool)} · ${escapeHtml(evidenceNames(data, c.evidence))}</small></div></li>`).join("")}</ul>`;
}

function stepList(data, steps) {
  return `<ol class="timeline">${steps.map((s) => `<li><span class="step-n">${s.index + 1}</span><div>
    <strong>${escapeHtml(s.label)}</strong><small>${escapeHtml(s.purpose)}</small>
    <small class="meta">${s.evidence.length ? integer(s.evidence.length) + " governed " + (s.evidence.length === 1 ? "query" : "queries") + " · " : ""}${escapeHtml(evidenceNames(data, s.evidence))}</small></div></li>`).join("")}</ol>`;
}

function summaryPanel(data) {
  const r = data.result, truth = data.truth;
  const kind = { incident: "Incident diagnosis", experiment: "Experiment readout", describe: "Ontology answer" }[r.kind];
  const match = truth ? (truth.cause ?? "no_material_degradation") === r.verdict : null;
  const confidence = r.confidence && r.confidence !== "n/a" ?
    `<span class="pill ${r.confidence === "high" ? "pass" : "pending"}">${escapeHtml(r.confidence)} confidence</span>` : "";
  return `<section class="panel summary ${r.kind}">
    <div class="summary-head"><div><span class="eyebrow">${escapeHtml(kind)}</span><h2>${escapeHtml(r.summary.headline)}</h2></div>${confidence}</div>
    <p class="narrative">${escapeHtml(r.summary.narrative)}</p>
    ${truth ? `<details class="answer-key"><summary>Answer key <span class="pill ${match ? "pass" : "fail"}">${match ? "matches" : "differs"}</span></summary>
      <p><strong>Injected:</strong> ${escapeHtml(truth.cause_label)}. ${escapeHtml(truth.story)}</p></details>` : ""}
  </section>`;
}

function understandingPanel(data) {
  const u = data.understanding;
  return `<div class="understanding">
    <div><span>Intent</span><strong>${escapeHtml(u.intent_label)}</strong></div>
    <div><span>Entities resolved by the ontology</span>${chips(u.entities.map((e) => `${e.label} · ${words(e.type)}`), "None named")}</div>
    <div><span>Governed scope</span>${chips(data.result.kind === "incident" ? scopeChips(u.scope) : ["Not needed"])}</div>
  </div>${u.scope_notes.length && data.result.kind === "incident" ? `<p class="panel-description notes">${escapeHtml(u.scope_notes.join(" · "))}</p>` : ""}`;
}

function renderIncidentDiagnosis(data) {
  const r = data.result, c = r.incident_report, imp = r.impact;
  const hyps = r.hypotheses.map((h) => `<li class="hyp ${h.status}">
      <div class="hyp-head"><strong>${escapeHtml(h.label)}</strong><span class="pill ${statusPill[h.status]}">${statusText[h.status]}</span></div>
      ${h.status === "not_required" ? "" : meter(h.score)}
      <p class="sig">${escapeHtml(h.signature)}</p>
      <ul class="reasons">${h.reasons.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>
    </li>`).join("");
  const changes = r.changes.length ? r.changes.map((ch) => `<div class="change ${ch.status}">
      <div class="measure"><strong>${escapeHtml(ch.change_id)} · ${escapeHtml(ch.service)}</strong><span class="pill ${statusPill[ch.status]}">${statusText[ch.status]}</span></div>
      <small class="meta">${escapeHtml(dateText(ch.deployed_at))}${ch.gateway ? " · " + escapeHtml(ch.gateway) : ""}</small>
      ${ch.path.length ? `<div class="path">${ch.path.map((p) => `<span>${escapeHtml(p.source)}</span><i>${escapeHtml(p.predicate)}</i><span>${escapeHtml(p.target)}</span>`).join("")}</div>` : ""}
      <ul class="reasons">${ch.reasons.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>`).join("")
    : '<p class="empty">No changes were recorded around this cohort.</p>';
  const runbooks = r.runbooks.map((rb) => `<div class="runbook"><div class="measure"><strong>${escapeHtml(rb.label)}</strong>
      ${rb.requires_approval ? '<span class="pill pending">Needs human approval</span>' : '<span class="pill muted">Informational</span>'}</div>
      <p>${escapeHtml(rb.steps)}</p></div>`).join("") || '<p class="empty">No action is recommended.</p>';
  return `<div class="stats">
      ${stat("Success within SLA", percent(c.current.success_within_sla_pct), "Baseline " + percent(c.baseline.success_within_sla_pct))}
      ${stat("Change vs baseline", pp(c.delta_pp), c.overall_z == null ? "—" : "z = " + c.overall_z.toFixed(2), color(c.delta_pp))}
      ${stat("Fewer successes / hour", imp.lost_successes_per_hour.toFixed(1), integer(Math.round(imp.lost_successes)) + " over the cohort", imp.lost_successes > 0 ? "loss" : "")}
      ${stat("Value at risk / hour", money(imp.value_at_risk_per_hour), "Average ticket " + money(imp.avg_ticket))}
    </div>
    <div class="grid">
      <section class="panel"><h2>Hypotheses from the ontology</h2>
        <p class="panel-description">${escapeHtml(r.materiality)}</p><ul class="hyps">${hyps}</ul></section>
      <div class="stack">
        ${r.localisation.label ? `<section class="panel"><h2>Where</h2><div class="signal"><strong>${escapeHtml(r.localisation.label)}</strong>
          <small>${escapeHtml(words(r.localisation.kind))} · reaches ${escapeHtml(r.localisation.routes.length)} route(s) in the ontology</small></div></section>` : ""}
        <section class="panel"><h2>Changes checked through the graph</h2>${changes}</section>
        <section class="panel"><h2>Recommended runbook</h2>${runbooks}</section>
      </div>
    </div>
    <div class="grid equal">
      <section class="panel"><h2>Investigation steps</h2><p class="panel-description">Tools come from each hypothesis's <code>testedBy</code> relation.</p>${stepList(data, r.steps)}</section>
      <section class="panel"><h2>Verified claims</h2><p class="panel-description">Every number is checked against the output of the step it cites.</p>${claimList(data, r.claims)}</section>
    </div>`;
}

function renderExperimentAnswer(data) {
  const r = data.result, rep = r.readout, e = rep.effect;
  const gates = [...rep.gates, ...rep.guardrails.map((g) => ({ ...g, name: (r.experiment.guardrail_labels[g.name] ?? words(g.name)) + " guardrail" }))];
  return `<div class="stats">
      ${stat("Decision", r.verdict_label, "Rollout always needs human approval", r.verdict === "hold" || r.verdict === "invalid" ? "loss" : "")}
      ${stat("Treatment effect", pp(e?.delta_pp), e ? "95% CI " + e.ci95_pp.map(pp).join(" to ") : "Withheld until gates pass", color(e?.delta_pp))}
      ${stat("Primary metric", r.experiment.primary_metric ?? "—", "From the ontology", "text")}
      ${stat("Significance", pValue(e?.p_value), r.experiment.label)}
    </div>
    <div class="grid equal">
      <section class="panel"><h2>Gates and guardrails</h2><dl class="breakdown">${gates.map((g) =>
        `<div><dt>${escapeHtml(g.name)}</dt><dd><span class="pill ${g.state}">${escapeHtml(g.state)}</span></dd></div>`).join("")}</dl></section>
      <section class="panel"><h2>Verified claims</h2>${claimList(data, r.claims)}${stepList(data, r.steps)}</section>
    </div>`;
}

function renderDescribe(data) {
  return `<div class="cards">${data.result.cards.map((card) => `<section class="panel">
      <span class="source-badge">${escapeHtml(card.classes.join(" ⊂ "))}</span><h2>${escapeHtml(card.label)}</h2>
      ${card.comment ? `<p class="panel-description">${escapeHtml(card.comment)}</p>` : ""}
      ${Object.keys(card.props).length ? table(["Property", "Value"], Object.entries(card.props).map(([k, v]) => [words(k), String(v)]), [], "Properties") : ""}
      ${table(["Relation", "Entity"], [...card.outgoing.map((r) => [r.label, r.target_label]), ...card.incoming.map((r) => [r.source_label + " → " + r.label, "this"])], [], "Relations")}
      </section>`).join("")}</div>`;
}

// ------------------------------------------------------------ agentic layer
const traceKind = { observe: "Observe", act: "Act", reflect: "Reflect", explore: "Explore", stop: "Stop" };

function changeLine(ch) {
  return `<div class="change ${ch.status}"><div class="measure"><strong>${escapeHtml(ch.change_id)} · ${escapeHtml(ch.service)}</strong>
    <span class="pill ${statusPill[ch.status] ?? "muted"}">${escapeHtml(statusText[ch.status] ?? ch.status)}</span></div>
    <ul class="reasons">${(ch.reasons ?? []).map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>`;
}

function proposalCard(p) {
  const v = p.validation ?? {};
  const badge = !p.ops?.length ? '<span class="pill pending">Needs an engineer</span>' :
    v.valid ? `<span class="pill pass">Valid · ${v.competency_passed}/${v.competency_total} CQs</span>` : '<span class="pill fail">Fails validation</span>';
  const ops = (p.ops ?? []).map((o) => o.op === "add_individual" ? `+ ${o.individual.type} ${o.individual.id}` :
    o.op === "add_link" ? `+ ${o.subject} ${o.predicate} ${o.object}` : `+ alias “${o.alias}” → ${o.subject}`);
  const problems = [...(v.violations ?? []).map((x) => x.message), ...(v.competency_failed ?? []).map((x) => "Fails " + x)];
  return `<li class="proposal"><div class="hyp-head"><strong>${escapeHtml(p.title)}</strong>${badge}</div>
    <p class="sig">${escapeHtml(p.rationale)}</p>
    <small class="meta">${escapeHtml(p.id)} · source ${escapeHtml(p.source)} · ${escapeHtml(p.confidence)} confidence${p.requires?.length ? " · after " + escapeHtml(p.requires.join(", ")) : ""}</small>
    ${ops.length ? `<pre class="ops">${escapeHtml(ops.join("\n"))}</pre>` : ""}
    ${problems.length ? `<ul class="reasons">${problems.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>` : ""}</li>`;
}

function renderAgentPanels(data) {
  const r = data.result, a = r.agent;
  if (!a) return "";
  const trace = a.trace.map((t) => `<li class="trace ${t.kind}"><span class="pill ${t.kind === "act" ? "" : t.kind === "reflect" ? "pass" : "muted"}">${escapeHtml(traceKind[t.kind] ?? t.kind)}</span>
      <div><strong>${escapeHtml(t.label ?? t.action)}</strong>
      ${t.thought ? `<small>${escapeHtml(t.thought)}</small>` : ""}
      ${t.observation ? `<small class="obs">→ ${escapeHtml(t.observation)}</small>` : ""}
      <small class="meta">decided by ${escapeHtml(t.decided_by ?? "rule")}${t.queries ? " · " + integer(t.queries) + " queries" : ""}</small></div></li>`).join("");
  const secondary = (r.secondary_causes ?? []).map((s) => `<div class="signal"><strong>${escapeHtml(s.label)} · ${escapeHtml(s.localisation?.label)}</strong>
      <small>${escapeHtml(s.narrative)}</small></div>${(s.changes ?? []).filter((c) => c.status === "linked").map(changeLine).join("")}`).join("");
  const findings = (r.findings ?? []).map((f) => `<li>${escapeHtml(f.candidate_hypothesis ?? `${f.value} carries ${fraction(f.share_of_loss)} of the loss`)}</li>`).join("");
  const gaps = r.ontology_gaps ?? {};
  const gapItems = [...(gaps.gateways ?? []).map((g) => `Gateway “${g.gateway}” carries ${percent(g.current_share_pct, 1)} of starts`),
    ...(gaps.banks ?? []).map((b) => `Issuer bank “${b.bank ?? b.value}” is not in the ontology`),
    ...(gaps.decline_codes ?? []).map((c) => `Decline code ${c.code} has no class`),
    ...(gaps.services ?? []).map((s) => `Service “${s.service}” (${s.change_id}) is not in the ontology`),
    ...(gaps.app_versions ?? []).map((v) => `App version ${v.version ?? v.value ?? ""} has no release record`)];
  const proposals = data.proposals ?? [];
  return `<div class="grid equal">
      <section class="panel"><h2>Agent trace</h2>
        <p class="panel-description">${escapeHtml(a.policy)} policy · ${escapeHtml(a.reasoner)} reasoner · ${integer(a.actions_taken)} of ${integer(a.budget)} actions · ${integer(a.queries)} governed queries${a.stopped ? " · stopped: " + escapeHtml(a.stopped) : ""}</p>
        <ol class="agent-trace">${trace}</ol></section>
      <div class="stack">
        <section class="panel"><h2>Other causes found</h2>${secondary || '<p class="empty">After removing the primary cause, nothing else is left unexplained.</p>'}</section>
        ${findings ? `<section class="panel"><h2>Exploration findings</h2><ul class="reasons">${findings}</ul></section>` : ""}
        <section class="panel"><h2>What the ontology does not know</h2>${gapItems.length ? `<ul class="reasons">${gapItems.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>` : '<p class="empty">Every gateway, bank, decline code and changed service in the data is in the ontology.</p>'}</section>
      </div>
    </div>
    ${proposals.length ? `<section class="panel"><h2>Curator proposals</h2>
      <p class="panel-description">Nothing changes until a reviewer approves. On the live feed each approval writes a new ontology version; try the what-if re-run in the Agent lab.</p>
      <ul class="hyps">${proposals.map(proposalCard).join("")}</ul></section>` : ""}`;
}

function renderInvestigation(data, target) {
  const body = { incident: renderIncidentDiagnosis, experiment: renderExperimentAnswer, describe: renderDescribe }[data.result.kind](data);
  target.innerHTML = summaryPanel(data) + understandingPanel(data) + body + renderAgentPanels(data);
}

function investigate() {
  const form = byId("ask");
  const choice = form.elements.scenario.value;
  if (choice.startsWith("case:")) form.elements.engine.value = "agent";
  const agent = form.elements.engine.value === "agent";
  const params = new URLSearchParams({ question: form.elements.question.value.trim() || "Why did payment success drop?" });
  if (choice.startsWith("case:")) params.set("case", choice.slice(5));
  else params.set("scenario", choice);
  return load("investigate", (agent ? "/api/v2/agent/investigate?" : "/api/v2/investigate?") + params.toString(), {}, renderInvestigation);
}

const fraction = (v) => v == null ? "—" : (v * 100).toFixed(1) + "%";
const MODE_LABELS = { fixed: "Fixed pipeline (v2)", agentic: "Agent", curated: "Agent + approved proposals" };
const READINESS = [
  ["done", "Governed SQL only: every query is an approved template with bound parameters and recorded evidence"],
  ["done", "Bounded agent loop with a step budget, early stop and a full decision trace"],
  ["done", "Model use is optional, constrained to ontology ids by JSON schema and falls back to the heuristic policy"],
  ["done", "Thresholds live in the ontology's calibration block and are swept by the backtest"],
  ["done", "Ontology changes are proposals: validated by shapes and competency questions, approved by a reviewer, versioned"],
  ["done", "Shadow mode: reviewers label live runs; the agent becomes assistive only after 50 labels at 90% agreement"],
  ["done", "Prometheus metrics for runs, actions, queries, fallbacks and latency"],
  ["todo", "Backtest on your own labelled incidents, not only simulated ones"],
  ["todo", "Connect the real change feed and service catalogue (CMDB) instead of the bundled sample"],
  ["todo", "Replace the shared bearer token with SSO and per-role access for reviewers"],
  ["todo", "Alert on the metrics and load-test the governed queries on your PostgreSQL store"],
];

function renderAgentLab(status, report) {
  const s = report.summary, modes = report.modes;
  const metricRows = [["Right cause", "cause_accuracy"], ["Right place", "localisation_accuracy"], ["Right change linked", "change_recall"],
    ["Linked changes that are right", "change_precision"], ["False alarms on the control", "false_alarm_rate"]];
  const kinds = Object.keys(s[modes[0]].by_kind);
  const best = s.curated ?? s.agentic;
  return `<div class="stats">
      ${stat("Right cause (agent)", fraction(s.agentic?.cause_accuracy), "Fixed pipeline " + fraction(s.fixed?.cause_accuracy), "gain")}
      ${stat("Right change linked", fraction(best.change_recall), "After approved proposals · fixed " + fraction(s.fixed?.change_recall), "gain")}
      ${stat("False alarms", fraction(s.agentic?.false_alarm_rate), "On no-incident controls")}
      ${stat("Engine", status.policy + " policy", (status.llm_enabled ? "Model " + status.model : "No model configured") + " · ontology " + status.ontology_version, "text")}
    </div>
    <div class="grid equal">
      <section class="panel"><h2>Backtest scorecard</h2>
        <p class="panel-description">${integer(s[modes[0]].cases)} simulated cases (${integer(report.seeds)} seeds × ${integer(report.kinds.length)} kinds) with known causes, places and changes · ontology ${escapeHtml(report.ontology_version)}</p>
        ${table(["Metric", ...modes.map((m) => MODE_LABELS[m] ?? m)], [...metricRows.map(([label, key]) => [label, ...modes.map((m) => fraction(s[m][key]))]),
          ["Governed queries per case", ...modes.map((m) => s[m].mean_queries?.toFixed(1) ?? "—")]], modes.map((_, i) => i + 1), "Backtest scorecard")}</section>
      <section class="panel"><h2>Right cause by incident kind</h2>
        ${table(["Kind", ...modes.map((m) => MODE_LABELS[m] ?? m)], kinds.map((k) => [words(k), ...modes.map((m) => fraction(s[m].by_kind[k]))]), modes.map((_, i) => i + 1), "Accuracy by kind")}</section>
    </div>
    <section class="panel"><h2>Production readiness</h2><ul class="checklist">${READINESS.map(([state, text]) =>
      `<li class="${state}"><span class="pill ${state === "done" ? "pass" : "pending"}">${state === "done" ? "In place" : "Your deployment"}</span>${escapeHtml(text)}</li>`).join("")}</ul></section>`;
}

function curateBrief(title, b) {
  if (!b) return `<section class="panel"><h2>${escapeHtml(title)}</h2><p class="empty">No valid proposal to apply.</p></section>`;
  return `<section class="panel"><span class="source-badge">Ontology ${escapeHtml(b.ontology_version)}</span><h2>${escapeHtml(title)}</h2>
    <div class="signal"><strong>${escapeHtml(b.verdict_label)} · ${escapeHtml(b.localisation?.label ?? "—")}</strong><small>${escapeHtml(b.headline)}</small></div>
    ${b.changes.length ? b.changes.map(changeLine).join("") : '<p class="empty">No changes around this cohort.</p>'}</section>`;
}

function renderCurate(data, target) {
  target.innerHTML = `${data.truth ? `<p class="panel-description notes"><strong>Answer key:</strong> ${escapeHtml(data.truth.cause_label)}${data.truth.change_id ? " · caused by " + escapeHtml(data.truth.change_id) : ""}</p>` : ""}
    <div class="grid equal">${curateBrief("Before: current ontology", data.before)}${curateBrief("After: proposals approved", data.after)}</div>
    <section class="panel"><h2>Curator proposals</h2><p class="panel-description">${escapeHtml(data.note)}</p>
      ${data.proposals.length ? `<ul class="hyps">${data.proposals.map(proposalCard).join("")}</ul>` : '<p class="empty">The ontology already covers this case.</p>'}</section>`;
}

async function agentLab() {
  setStatus("agent", "Loading backtest…");
  try {
    const [status, report] = await Promise.all([request("/api/v2/agent/status"), request("/api/v2/agent/backtest")]);
    byId("agent-content").innerHTML = renderAgentLab(status, report);
    sources.set("agent", { status, report });
    setStatus("agent", `Backtest of ${report.summary[report.modes[0]].cases} cases · ontology ${report.ontology_version}`);
  } catch (error) {
    setStatus("agent", error.message || "Could not load the agent lab", true);
  }
  curate();
}

async function curate() {
  const kase = byId("curate-form").elements.case.value;
  setStatus("curate", "Running the agent, the curator and the what-if re-run…");
  byId("curate-content").replaceChildren();
  try {
    const data = await request("/api/v2/agent/curate?case=" + encodeURIComponent(kase));
    if (byId("curate-form").elements.case.value !== kase) return;
    renderCurate(data, byId("curate-content"));
    setStatus("curate", `${data.source.title} · ${data.proposals.length} proposal(s), ${data.applied.length} applied in memory`);
  } catch (error) {
    setStatus("curate", error.message || "Could not run the curator", true);
  }
}

// ------------------------------------------------------------ knowledge graph
const LAYERS = {
  topology: { label: "Payment topology", columns: [["PaymentRail"], ["Route"], ["Gateway"], ["Service", "RoutingService"], ["IssuerBank"]] },
  reasoning: { label: "Reasoning", columns: [["DeclineClass"], ["Hypothesis"], ["Tool"], ["Runbook", "Dimension"]] },
  taxonomy: { label: "Decline taxonomy", columns: [["DeclineCode"], ["DeclineClass"], ["Hypothesis"]] },
  changes: { label: "Change sources", columns: [["Hypothesis"], ["Service", "RoutingService"], ["Gateway", "IssuerBank", "PaymentRail"]] },
  analytics: { label: "Metrics & experiments", columns: [["Experiment"], ["Metric", "Guardrail"], ["Dimension"]] },
};
let graphData = null;
let layer = "topology";
let selected = null;

function drawGraph() {
  const target = byId("graph");
  if (!target || !graphData) return;
  const spec = LAYERS[layer];
  const columns = spec.columns.map((types) => graphData.nodes.filter((n) => types.includes(n.type)));
  const width = 1000, nodeW = 168, nodeH = 30, gap = 12;
  const height = Math.max(...columns.map((c) => c.length)) * (nodeH + gap) + 50;
  const position = new Map();
  columns.forEach((nodes, ci) => {
    const x = 16 + ci * ((width - nodeW - 32) / Math.max(1, columns.length - 1));
    const offset = (height - 34 - nodes.length * (nodeH + gap)) / 2 + 30;
    nodes.forEach((n, i) => position.set(n.id, { x, y: offset + i * (nodeH + gap), col: ci, node: n }));
  });
  const edges = graphData.edges.filter((e) => position.has(e.source) && position.has(e.target) &&
    position.get(e.source).col !== position.get(e.target).col);
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.setAttribute("role", "group");
  svg.setAttribute("aria-label", spec.label + " graph. Select a node to see its relations.");
  spec.columns.forEach((types, ci) => {
    const t = document.createElementNS(SVG, "text");
    t.setAttribute("x", 16 + ci * ((width - nodeW - 32) / Math.max(1, columns.length - 1)));
    t.setAttribute("y", 16);
    t.setAttribute("class", "col-title");
    t.textContent = types.map(words).join(" / ");
    svg.append(t);
  });
  const related = new Set();
  if (selected) edges.forEach((e) => { if (e.source === selected || e.target === selected) { related.add(e.source); related.add(e.target); } });
  for (const e of edges) {
    let a = position.get(e.source), b = position.get(e.target);
    if (a.col > b.col) [a, b] = [b, a];
    const x1 = a.x + nodeW, y1 = a.y + nodeH / 2, x2 = b.x, y2 = b.y + nodeH / 2, mid = (x1 + x2) / 2;
    const path = document.createElementNS(SVG, "path");
    path.setAttribute("d", `M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2},${y2}`);
    const on = selected && (e.source === selected || e.target === selected);
    path.setAttribute("class", "edge" + (on ? " on" : selected ? " dim" : ""));
    const title = document.createElementNS(SVG, "title");
    title.textContent = `${position.get(e.source).node.label} ${e.predicate} ${position.get(e.target).node.label}`;
    path.append(title);
    svg.append(path);
  }
  for (const { x, y, node } of position.values()) {
    const g = document.createElementNS(SVG, "g");
    g.setAttribute("class", `node t-${node.classes.at(-2) ?? node.type}` + (node.id === selected ? " selected" : selected && !related.has(node.id) ? " dim" : ""));
    g.setAttribute("tabindex", "0");
    g.setAttribute("role", "button");
    g.setAttribute("aria-label", `${node.label}, ${words(node.type)}`);
    g.dataset.id = node.id;
    const rect = document.createElementNS(SVG, "rect");
    Object.entries({ x, y, width: nodeW, height: nodeH, rx: 7 }).forEach(([k, v]) => rect.setAttribute(k, v));
    const text = document.createElementNS(SVG, "text");
    text.setAttribute("x", x + 10);
    text.setAttribute("y", y + nodeH / 2 + 4);
    text.textContent = node.label.length > 24 ? node.label.slice(0, 23) + "…" : node.label;
    g.append(rect, text);
    svg.append(g);
  }
  svg.addEventListener("click", (event) => {
    const g = event.target.closest("g.node");
    if (g) select(g.dataset.id);
  });
  svg.addEventListener("keydown", (event) => {
    const g = event.target.closest("g.node");
    if (g && (event.key === "Enter" || event.key === " ")) { event.preventDefault(); select(g.dataset.id); }
  });
  target.replaceChildren(svg);
}

function select(id) {
  selected = selected === id ? null : id;
  drawGraph();
  const detail = byId("node-detail");
  if (!selected) { detail.innerHTML = '<p class="empty">Select a node to see its properties and relations.</p>'; return; }
  const node = graphData.nodes.find((n) => n.id === selected);
  const name = (id) => graphData.nodes.find((n) => n.id === id)?.label ?? id;
  const rows = [...graphData.edges.filter((e) => e.source === selected).map((e) => [e.predicate, name(e.target)]),
    ...graphData.edges.filter((e) => e.target === selected).map((e) => [name(e.source) + " → " + e.predicate, "this"])];
  detail.innerHTML = `<span class="source-badge">${escapeHtml(node.classes.join(" ⊂ "))}</span><h2>${escapeHtml(node.label)}</h2>
    <p class="meta">${escapeHtml(node.id)}${node.aliases.length ? " · aliases: " + escapeHtml(node.aliases.join(", ")) : ""}</p>
    ${Object.keys(node.props).length ? table(["Property", "Value"], Object.entries(node.props).map(([k, v]) => [words(k), String(v)]), [], "Properties") : ""}
    ${rows.length ? table(["Relation", "Entity"], rows, [], "Relations") : ""}`;
  const g = byId("graph").querySelector(`g[data-id="${CSS.escape(selected)}"]`);
  g?.focus();
}

async function loadOntology() {
  setStatus("ontology", "Loading ontology…");
  try {
    const [graph, checks] = await Promise.all([request("/api/v2/ontology"), request("/api/v2/ontology/validate")]);
    graphData = graph;
    byId("layers").innerHTML = Object.entries(LAYERS).map(([key, value]) =>
      `<button type="button" data-layer="${key}" aria-pressed="${key === layer}">${escapeHtml(value.label)}</button>`).join("");
    byId("ontology-content").innerHTML = `
      <div class="stats">
        ${stat("Classes", integer(graph.classes.length), "RDFS subclass hierarchy")}
        ${stat("Entities", integer(graph.nodes.length), "Reference individuals")}
        ${stat("Relations", integer(graph.edges.length), integer(graph.properties.length) + " typed properties")}
        ${stat("Competency questions", `${checks.passed}/${checks.total}`, checks.valid ? "Shape constraints hold" : integer(checks.violations.length) + " shape violations", checks.valid && checks.passed === checks.total ? "gain" : "loss")}
      </div>
      <div class="grid"><section class="panel graph-panel"><div id="graph" class="graph"></div></section>
        <section class="panel" id="node-detail"><p class="empty">Select a node to see its properties and relations.</p></section></div>
      <section class="panel"><h2>Competency questions</h2><p class="panel-description">Each question runs in CI with an expected answer, so a modelling change cannot silently break the investigator.</p>
        ${table(["ID", "Question", "Answer", "Result"], checks.competency_questions.map((q) =>
          [q.id, q.question, Array.isArray(q.answer) ? q.answer.join(", ") : String(q.answer), q.passed ? "pass" : "fail"]), [], "Competency questions")}
      </section>`;
    setStatus("ontology", `Ontology v${graph.version} · ${checks.valid ? "all shape constraints hold" : "shape violations present"}`);
    drawGraph();
  } catch (error) {
    setStatus("ontology", error.message || "Could not load the ontology", true);
  }
}

async function load(view, path, options, render) {
  requests.get(view)?.abort();
  const controller = new AbortController();
  requests.set(view, controller);
  setStatus(view, "Calculating…");
  sources.delete(view);
  byId(view + "-content").replaceChildren();
  updateExport();
  let timer = setTimeout(() => controller.abort("timeout"), 25000);
  try {
    const data = await request(path, { ...options, signal: controller.signal });
    if (requests.get(view) !== controller) return;
    render(data, byId(view + "-content"));
    sources.set(view, data);
    if (data.run_id) {
      lastReport = data;
      setStatus(view, sourceStatus(data));
      renderEvidence();
    } else {
      setStatus(view, "Source counts and licensing verified at snapshot build");
    }
    updateExport();
  } catch (error) {
    if (requests.get(view) !== controller) return;
    setStatus(view, controller.signal.reason === "timeout" ? "Request timed out. Try again." :
      error.message || "Could not load this view", true);
  } finally {
    clearTimeout(timer);
  }
}

function incident() {
  const scope = new URLSearchParams(new FormData(byId("scope")));
  if (!scope.get("method")) scope.delete("method");
  return load("incident", "/api/v2/replay?" + scope.toString(), {}, renderIncident);
}

function experiment() {
  return load("experiment", "/api/v2/experiments/checkout?stage=" + byId("trial-stage").value, {}, renderExperiment);
}

function updateExport() {
  const data = active === "evidence" ? lastReport : sources.get(active);
  document.querySelectorAll("[data-export]").forEach((button) => { button.disabled = !data?.run_id; });
}

function showView() {
  const selected = location.hash.slice(1);
  active = ["investigate", "incident", "experiment", "agent", "ontology", "benchmarks", "evidence", "live"].includes(selected) ? selected : "investigate";
  document.querySelectorAll(".view").forEach((view) => { view.hidden = view.id !== active; });
  document.querySelectorAll("[data-view]").forEach((link) => {
    if (link.dataset.view === active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  if (sources.has(active)) {
    const viewData = sources.get(active);
    const canvas = byId(active).querySelector("canvas");
    if (canvas && viewData.report) drawChart(canvas, viewData.report);
  } else {
    if (active === "investigate") investigate();
    if (active === "agent") agentLab();
    if (active === "ontology" && !graphData) loadOntology();
    if (active === "incident") incident();
    if (active === "experiment") experiment();
    if (active === "benchmarks") load("benchmarks", "/api/v2/benchmarks", {}, renderBenchmarks);
  }
  if (active === "evidence") renderEvidence();
  updateExport();
}

byId("scope").addEventListener("change", incident);
byId("ask").addEventListener("submit", (event) => { event.preventDefault(); investigate(); });
byId("ask").elements.scenario.addEventListener("change", investigate);
byId("ask").elements.engine.addEventListener("change", investigate);
byId("curate-form").addEventListener("change", curate);
byId("suggestions").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-question]");
  if (!button) return;
  const form = byId("ask");
  form.elements.question.value = button.dataset.question;
  if (button.dataset.scenario) form.elements.scenario.value = button.dataset.scenario;
  investigate();
});
byId("layers").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-layer]");
  if (!button) return;
  layer = button.dataset.layer;
  selected = null;
  byId("layers").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === button)));
  drawGraph();
  byId("node-detail").innerHTML = '<p class="empty">Select a node to see its properties and relations.</p>';
});
byId("jsonld").addEventListener("click", async () => {
  try {
    const doc = await request("/api/v2/ontology/jsonld");
    const url = URL.createObjectURL(new Blob([JSON.stringify(doc, null, 2)], { type: "application/ld+json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "paylens-ontology.jsonld";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    setStatus("ontology", error.message || "Could not export the ontology", true);
  }
});
byId("trial-stage").addEventListener("change", experiment);
byId("live-scope").elements.report.addEventListener("change", (event) => {
  byId("live-id").hidden = event.target.value !== "experiment";
  byId("live-question").hidden = event.target.value !== "investigate";
});
byId("live-scope").addEventListener("submit", (event) => {
  event.preventDefault();
  const fields = new FormData(event.currentTarget);
  const token = fields.get("token");
  const kind = fields.get("report");
  const experimentId = fields.get("experiment_id").trim();
  if (kind === "experiment" && !experimentId) {
    setStatus("live", "Enter the registered experiment ID.", true);
    return;
  }
  const question = (fields.get("question") ?? "").trim();
  if (kind === "investigate" && question.length < 5) {
    setStatus("live", "Enter a question of at least five characters.", true);
    return;
  }
  const path = { experiment: "/api/v2/live/experiments/" + encodeURIComponent(experimentId),
    investigate: "/api/v2/live/investigate", incident: "/api/v2/live/replay" }[kind];
  const body = kind === "incident" ? "{}" : kind === "investigate" ? JSON.stringify({ question }) : undefined;
  load("live", path, { method: "POST", headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" }, body },
    { experiment: renderExperiment, investigate: renderInvestigation, incident: renderIncident }[kind]);
});
document.querySelectorAll("[data-export]").forEach((button) => button.addEventListener("click", () => {
  const data = active === "evidence" ? lastReport : sources.get(active);
  if (!data?.run_id) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "paylens-" + data.run_id + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}));
request("/api/v2/health").then(() => {
  const status = byId("connection");
  status.classList.add("online");
  status.lastChild.textContent = "API connected";
}).catch(() => {
  const status = byId("connection");
  status.classList.add("offline");
  status.lastChild.textContent = "API unavailable";
});
window.addEventListener("hashchange", showView);
showView();
