# PayLens: end-to-end review, high-level design, and roadmap

Reviewed at commit `4022e3c` (main). All 69 tests pass and `ruff` is clean. Every finding marked **[verified]** was reproduced by running the code; the scripts are in the appendix.

---

## 1. TL;DR

- **The use case is real.** It covers the first 30 minutes of a payments incident ("UPI success dropped from 92% to 80%. Is it us, the gateway, the bank, a routing change, or late confirmations?") and the rollout decision for a checkout experiment. Payment service providers, banks and large merchants all face both problems.
- **The repo contains two analysis engines, and the agent sits on the weaker one.**
  - The **V2 replay engine** (`paylens/replay/`) is deterministic and statistically sound: SLA-matured cohorts, decomposition into within-route, mix and unmatched effects, and a preregistered intention-to-treat experiment readout. It powers the website.
  - The **LangGraph agent** (`paylens/agents/`) still uses the older settled-only metric and the attempt-level experiment readout. It **misses the delayed-confirmation incident** (it reports +0.56 pp, "no material change", while the SLA metric shows −13 pp). It **cannot localise the traffic-mix incident**. It **returns "no change" for a 6 h or 48 h window**, even though the incident is ongoing. **[verified]**
- **The main improvement is to re-platform the agent:** make it a hypothesis-driven investigator that calls the V2 calculations as governed tools. Today it is a fixed DAG of SQL functions with an LLM that only picks a window and rewords the output.
- **V2 has three statistical issues worth fixing.**
  - The per-route mix attribution names the wrong route in the mix scenario.
  - The onset detector fires 2 h early on noise.
  - The experiment guardrails "pass" with zero telemetry. **[verified]**
- **Open data:** none of the three public datasets is payment-attempt data, and none of them feeds the analysis. Section 7 lists better-suited sources.
- **Website:** it looks polished, but it doesn't tell a first-time visitor what happened or why it matters. Add a plain-language summary, an answer key for the synthetic scenarios, chart annotations, a waterfall chart, and an "Ask PayLens" agent panel. Also remove the 3–5 s cold start.

---

## 2. The use case in plain words

### Who uses it

| Persona | Moment | Question they need answered within minutes |
|---|---|---|
| Payments on-call / SRE | Success-rate alert fires at 10:40 | Is the drop real or just late data? Which route? When did it start? Did a deploy cause it? |
| Payment-routing team | During the incident | Should we move UPI traffic from Gateway B to Gateway A? Or did the mix already shift, so the gateway isn't broken? |
| Product / growth analyst | End of a checkout experiment | Does the new checkout raise conversion per **user**, without increasing timeouts, duplicate charges or refunds? |
| Risk / compliance | After the fact | Show exactly which data, metric version and SQL produced this decision. |

### Why a normal dashboard gets this wrong

The three replay scenarios are each a trap that a naive "success rate by hour" chart falls into:

| Scenario | What really happened | What a naive dashboard shows | What PayLens V2 shows |
|---|---|---|---|
| Gateway regression | Gateway B times out after deploy CHG-8841 | Overall drop, unclear cause | Drop is almost entirely **within-route** on UPI · Gateway B, with the deploy nearby |
| Traffic-mix shift | Routing sent more traffic to the weaker Gateway B; no gateway got worse | "Gateway B is broken, roll back!" | Drop is almost entirely **mix** (−7.25 pp mix, +0.38 pp within) |
| Delayed confirmations | Confirmations arrive after 2 h instead of 30 s | Settled-only rate looks **healthy** (93.6% vs 93.2%) | **−13 pp** success within the 30-minute SLA, with 189 late outcomes |

Each misdiagnosis leads to a costly wrong action: an unnecessary rollback, a reroute away from a healthy gateway, or ignoring customers whose payments look stuck. **That is the value proposition.** PayLens prevents the wrong action, and it shows its evidence.

### What would make it real-world

| Gap | Why it matters in production |
|---|---|
| Retries and orders | Customers retry. Success per attempt and success per order or user differ a lot, so the schema needs `order_id` or `parent_attempt_id`. |
| Decline taxonomy | Business declines (insufficient funds, wrong PIN) aren't incidents. Technical declines (timeouts, issuer down) are. UPI has standard response codes, and card networks have their own. |
| Issuer / remitter bank and PSP app | Many real UPI incidents are **issuer-bank** outages, not gateway outages. The V2 decomposition only splits by method × gateway. |
| Routing decisions as events | You can't separate a mix shift from a regression without knowing **why** traffic moved (rule change or failover). |
| Arrival timestamps | "What did we know at 10:40?" needs `ingested_at`. `docs/REVIEW.md` already lists this as a known boundary. |
| Reconciliation-driven checkpoints | `attest` is a manual CLI. In production the checkpoint should come from settlement-file match rates. |
| Money impact | Ops leaders think in "failed payments per hour" and "GMV at risk", not percentage points. |
| Identity, tenancy, alerting | One shared bearer token, no RBAC or row-level security, and no alert → investigation trigger. |

---

## 3. What is actually in the repository

```
paylens/
  events/      Pydantic event contract, in-memory and Kafka bus, synthetic generator (legacy dataset)
  storage/     ORM models, idempotent ingest (event ledger + attempt projection), legacy SQL templates
  streaming/   Kafka consumer: quarantine, then DB commit, then offset commit
  tools/       GovernedSqlTool: template name + validated params only; audit and SHA-256 evidence
  replay/      ★ V2: SLA cohorts, attribution, ITT experiment, demo fixtures, /api/v2 routes, ops CLI
  agents/      Legacy LangGraph supervisor + funnel/segment/anomaly/experiment "agents" + LLM client
  reporting/   Legacy report builder (narration + number guard)
  realdata/    Olist / Upworthy adapters, contracts, CSV upload → legacy agents
  stats/       z-test, Wilson, Newcombe, SRM (chi-square), MDE
  api/main.py  FastAPI app: public V2 + token-protected legacy routes
public/        ★ Current web console (vanilla JS, canvas chart, CSP-strict)
web/, api/dashboard.html   Archived UIs (≈1,300 lines of dead weight)
```

**Important point:** the website only calls `/api/v2/*`, which runs the deterministic V2 engine. The agent is reachable only through the token-protected legacy `POST /api/investigations`, the CSV upload and the CLI. The project's headline feature ("agents") and its best analytics (V2) are not connected.

---

## 4. End-to-end high-level design (current)

### 4.1 Component view

```mermaid
flowchart LR
  subgraph Producers
    APP[Checkout app<br/>payment lifecycle events]
    EXP[Experiment service<br/>assignments]
    DEP[Deploy / change log]
  end
  subgraph Transport
    K1[(Kafka<br/>payment-events)]
    K2[(Kafka<br/>experiment-exposures)]
  end
  subgraph Ingest["Ingest worker (streaming/consumer.py)"]
    V[Validate contract] --> Q[Quarantine bad msgs<br/>rejected_messages]
    V --> D[Dedup by event_id]
    D --> P[Project attempt state<br/>monotone stage rank]
    P --> L[Global advisory lock<br/>single writer]
  end
  subgraph Store["PostgreSQL"]
    EV[(payment_events<br/>ledger)]
    AT[(payment_attempts<br/>projection)]
    AS[(experiment_assignments<br/>+ conflicts)]
    PR[(experiment_protocols)]
    WM[(data_watermarks)]
    AU[(query_audit_log<br/>investigations)]
  end
  subgraph Analysis
    G[GovernedSqlTool<br/>approved templates only]
    V2I[V2 incident replay]
    V2E[V2 ITT experiment]
    AG[Legacy LangGraph agents]
  end
  subgraph Serve
    API[FastAPI /api/v2 + legacy]
    UI[Web console public/]
  end
  APP --> K1 --> V
  EXP --> K2 --> V
  DEP -. ops CLI .-> Store
  L --> EV & AT & AS
  OPS[ops CLI: migrate / register / attest] --> PR & WM
  Store -->|read-only, REPEATABLE READ| G
  G --> V2I & V2E & AG
  V2I & V2E --> API
  AG -. token only .-> API
  API --> UI
  API --> AU
```

### 4.2 Request flow for an incident replay

```mermaid
sequenceDiagram
  participant U as Browser
  participant A as FastAPI /api/v2/replay
  participant S as analytics_scope (read-only snapshot)
  participant G as GovernedSqlTool
  participant I as build_incident()
  U->>A: GET scenario, rail, window, SLA, clock
  A->>S: open REPEATABLE READ READ ONLY txn
  A->>I: observed_through, window_hours, outcome_minutes
  I->>G: cohort_sla_v1 (baseline | current | recent × hour × route)
  G-->>I: rows + SHA-256 + params (evidence)
  I->>I: rates, midpoint decomposition, onset screen
  I->>G: deployments_in_window, cohort_start_quality_v1
  I-->>A: report
  A-->>U: report + evidence[] + source coverage
```

### 4.3 The core metric

**Success within SLA** = (attempts whose *first* terminal event is a success within *N* minutes of start) ÷ (all explicitly started attempts whose *N*-minute window has fully elapsed).

Two cohorts of equal duration are compared at the same maturity. This is the right choice, because it is immune to "young window" bias and to slow providers. The settled-only rate is still shown alongside, so the user can see the gap between the two.

### 4.4 What is well done (keep it)

- Governed SQL: no free-form SQL, identifier allow-list, bound parameters, row caps, statement timeout, and audit with a SQL hash.
- Idempotent at-least-once ingest. The DB commit happens before the Kafka offset commit, so redelivery is safe through the `event_id` uniqueness check.
- Out-of-order-safe projection, and a monotone stage rank that never regresses a terminal outcome.
- Experiment rigor: preregistration gate, ITT denominator (including users who never started a payment), SRM against the planned split, conflict tracking, Newcombe intervals, Bonferroni-adjusted guardrail margins, and "human review candidate" as the best possible verdict (never "ship").
- Honest provenance: metric versioning, source coverage ("attested" vs "latest event only"), and open-data checksums and licences.

---

## 5. Verified findings

| # | Severity | Area | Finding | Evidence |
|---|---|---|---|---|
| F1 | **High** | Agent | The legacy agent uses the settled-only metric and **misses the delayed-confirmation incident**. | Agent on the `delay` fixture: 93.12% → 93.68% (+0.56 pp), "No material change". V2 on the same data: −13.06 pp. |
| F2 | **High** | Agent | The agent **can't localise a mix shift**. It only flags slices whose *rate* dropped, so it says "platform-wide pending verification". | Agent on the `mix` fixture: −6.87 pp, no affected segment. |
| F3 | **High** | Agent | The baseline is always the *immediately preceding equal window*. "Last 6 hours" compares degraded with degraded, and "last 48 hours" puts the experiment day in the baseline. Both return "No material change" during an active incident. | Probe Q2 and Q3 (appendix). |
| F4 | **High** | Agent | `_hour_series` hard-codes `range(24)`, so the anomaly analysis only works for 24 h windows. | `paylens/agents/anomaly.py`, `_hour_series` |
| F5 | **Medium** | Agent | Intent is ignored. "Is the checkout experiment ready?" returns the incident narrative. The experiment step only runs after funnel → segment, and the legacy experiment agent can never return better than "exploratory". | Probe Q4 |
| F6 | **Medium** | V2 stats | The per-route mix term is `(r_a + r_b)/2 × Δw`, which is uncentred. Totals reconcile, but per-route figures are ±30 pp, and the headline names **healthy Gateway A** as the "largest loss" in the mix scenario. | Gateway A impact −37.29 pp, Gateway B +28.54 pp, total −6.88 pp. Centred with `Δw × (r̄_seg − R̄)`: A −2.28, **B −5.26**, C +0.67, sum −6.88. |
| F7 | **Medium** | V2 stats | The onset screen has no significance test (60 starts/hour, 5 pp threshold), so it fires on noise at **08:00**, though the injected change is at 10:00. The nearby-change rule (±2 h) then links a deploy that came **after** the reported onset. | Hourly rates: 08:00 91.7 vs 98.3, 09:00 90.0 vs 95.0, 10:00 80.0 vs 93.3. |
| F8 | **Medium** | V2 / data | All three experiment guardrails show 0 events in both arms and still read "pass". The fixture never emits timeouts, duplicates or refunds, so the "human review candidate" verdict rests on absent telemetry. | `{'timeout': (0,0,'pass'), 'duplicate_charge': (0,0,'pass'), 'refund': (0,0,'pass')}` |
| F9 | Medium | Perf | Cold start is 3–5 s per scenario, because each fixture is built by ingesting about 29k events into a temp SQLite file per process. Warm calls take about 0.3 s. On Vercel, every cold Lambda pays this cost. | `curl` timings: 5.36 s cold, 0.29 s warm |
| F10 | Medium | Scale | One global `pg_advisory_xact_lock` serialises all ingest, so Kafka partitions give no parallelism. `experiment_itt_v1` runs a correlated subquery per event. `_backfill_variants` runs one UPDATE per customer. | `storage/ingest.py`, `replay/templates.py` |
| F11 | Low | Generator | `_inject_realism` shifts the event **timestamp** for 1% of events. Out-of-order *arrival* should change delivery order, not event time. | `events/generator.py` |
| F12 | Low | LLM guard | `_strip_unsupported_numbers` rejects any token not found in the facts, so dates, hours ("10:15") and counts in a sentence push most real LLM narrations back to the template. | `agents/llm.py` |
| F13 | Low | Ops | A single malformed Kafka message invalidates **all** watermarks for all streams. This is safe, but noisy. | `streaming/consumer.py` |
| F14 | Low | UI | The raw float p-value is printed ("adjusted p 0.0008211214024562707"). There is no onset or deploy marker on the chart. | Open-data page |
| F15 | Low | Hygiene | There are three UIs (`public/`, `web/index.html`, `api/dashboard.html`), two experiment engines, two incident engines, and a committed `paylens_demo_report.json`. | Repository tree |

---

## 6. The agent-based pipeline: assessment and target design

### 6.1 What it is today

```mermaid
flowchart LR
  START --> plan
  plan -->|run_funnel| funnel
  funnel -->|material drop ≥ 2pp| segment
  funnel -->|else| report
  segment -->|affected slice| anomaly
  segment -->|else| experiment
  anomaly --> experiment
  experiment --> report --> END
```

- The "agents" are deterministic Python functions. The LLM (optional, OpenAI-compatible only) chooses `window_hours` and `focus_method`, then rewords a template paragraph.
- The routing is fixed. `run_segment` and `run_anomaly` in the plan are never read, and `wants_experiment_explicit` is computed but unused.
- `MemorySaver` keeps state in memory only. Runs can't be resumed after a restart, and nothing exposes resumption.

**Verdict:** this is a well-governed **scripted analysis**, not an agent. That isn't bad in itself: deterministic numbers are a feature. But the "agent" adds no reasoning the V2 engine lacks, and it is less correct than V2 (F1–F5).

### 6.2 Target: a hypothesis-driven investigator over governed tools

Keep the rule that the LLM never produces a number. Change what the LLM decides: it should choose **which hypothesis to test next**, not just a window.

```mermaid
flowchart TB
  TRIG[Trigger: alert, question,<br/>or experiment end date] --> INTENT{Intent router}
  INTENT -->|incident| HYP[Hypothesis generator]
  INTENT -->|experiment| EXPT[experiment_readout tool]
  INTENT -->|metric question| EXPL[metric registry lookup]
  HYP --> LOOP
  subgraph LOOP[Bounded investigation loop, max N tool calls]
    PICK[Pick next hypothesis<br/>by prior × cost] --> TOOL[Call governed tool]
    TOOL --> EVAL[Score evidence<br/>accept / reject / need more]
    EVAL --> PICK
  end
  LOOP --> DDX[Differential diagnosis<br/>ranked causes + confidence]
  EXPT --> DDX
  DDX --> CLAIMS[Structured claims<br/>each cites evidence_id]
  CLAIMS --> VERIFY[Claim verifier<br/>numbers must equal tool output]
  VERIFY --> OUT[Report + impact + next actions]
  OUT --> HITL{Human approval<br/>for any action}
  HITL --> ACT[Ticket, Slack, runbook,<br/>proposed reroute]
```

**Tool catalogue.** Each tool wraps existing V2 code and returns evidence IDs.

| Tool | Wraps | Purpose |
|---|---|---|
| `cohort_compare(scope, baseline_kind)` | `build_incident` | `baseline_kind` ∈ {previous_window, same_hour_yesterday, same_weekday_last_week, rolling_7d}. This fixes F3. |
| `decompose(scope, dimension)` | centred midpoint decomposition | within / mix / unmatched by method × gateway, **issuer bank**, app version, or error code |
| `drill_down(route, dimension)` | new template | Recursive localisation (Adtributor / HotSpot-style search for the minimal explaining slice) |
| `timing_profile(scope, sla_list)` | `cohort_sla_v1` at several SLAs | Separates "delayed" from "failed": the gap between 5 min, 30 min and 3 h curves |
| `onset(scope)` | CUSUM or Bayesian online change-point detection with a volume gate | Fixes F7 and returns a confidence interval on onset time |
| `changes_near(onset, scope)` | `deployments_in_window` | Only changes **before** the onset, ranked by scope match |
| `experiment_readout(id)` | `build_experiment` | Replaces the legacy experiment agent (F5) |
| `similar_incidents(signature)` | new store | Retrieve past incidents with the same route, error code and onset shape |

**Hypothesis library.** Each hypothesis has a discriminating test.

| Hypothesis | Discriminating evidence |
|---|---|
| Gateway / acquirer regression | within-route Δ < 0 on one gateway; timeout or technical-decline codes up; prior deploy on that gateway |
| Routing-mix shift | mix term dominates; route rates flat; routing-rule change event |
| Delayed confirmations | settled-only rate flat while SLA rate drops; late-terminal count up; confirmation-worker deploy |
| Issuer / remitter bank outage | within-route Δ concentrated in one bank across *all* gateways |
| App or client release | Δ concentrated in one `app_version`; release in change log |
| Business-decline surge (not an incident) | business decline codes up, technical codes flat |
| Data / instrumentation issue | `excluded_without_start` up, quarantine rate up, coverage not attested |

The three V2 scenarios map one-to-one onto the first three hypotheses. That gives you a ready-made ground-truth evaluation set.

### 6.3 Evaluation harness (the most important missing piece)

An agent that isn't measured will regress quietly. Add `tests/eval/` with a scenario generator that labels the **ground truth**: cause, route, onset minute, and magnitude. Run it in CI:

| Metric | Target |
|---|---|
| Root-cause accuracy (top-1 hypothesis) | ≥ 95% on the scenario library |
| Localisation accuracy (correct route / bank) | ≥ 95% |
| Onset error | ≤ 1 bucket; never before the true change |
| False alarm rate on no-incident days | ≤ 2% |
| Narrative faithfulness (all numbers trace to evidence) | 100% (hard gate) |
| Cost / latency per investigation | Track the trend; fail on a regression above 30% |

Generate scenarios combinatorially: cause × volume × noise × concurrent incidents (for example, a mix shift plus a bank outage). The concurrent case is where real incidents are hard.

### 6.4 Other agent upgrades

1. **Structured output with citations** instead of the regex number guard (F12). The LLM returns `{claim, evidence_id, field}` tuples. A verifier checks each number against the tool output, and the UI renders the prose from verified claims.
2. **Persistence and human in the loop.** Use a Postgres-backed checkpointer and `interrupt` before any action. Expose `GET /api/v2/investigations/{id}/steps` so the UI can stream progress.
3. **Proactive mode.** A streaming detector (section 8) raises an alert, the agent runs automatically, and a summary posts to Slack or the incident tool within about 2 minutes.
4. **Business impact.** Every diagnosis states failed payments per hour, GMV at risk, and affected users, computed by a governed template.
5. **Provider abstraction.** Use native tool calling with any capable model, prompt caching for the static system prompt and tool catalogue, and a deterministic fallback (which the project already has).
6. **Incident memory.** Store each closed investigation (signature, confirmed cause, fix) and retrieve similar ones as priors for the hypothesis ranker.

---

## 7. Open data review

| Dataset | What it really measures | Fit for PayLens | Comment |
|---|---|---|---|
| UCI Online Shoppers | E-commerce **session** purchase intent | Weak | Not payment attempts and has no time series. It is displayed only; nothing depends on it. |
| Upworthy Research Archive | Randomised **headline** click tests | Moderate, for the experiment method only | Good for exercising SRM and multiple-arm logic on real randomised data. Not payments. |
| BCB Pix SPI availability | Monthly **network uptime** | Weak to moderate | Real payments infrastructure, but monthly grain at about 99.99%. It can't drive an incident replay. |
| Olist (legacy adapter) | Order delivery and cancellation | Weak | Maps fulfilment to payment outcomes. The project's own review already flags this. |

**Gap:** the open data sits beside the analysis rather than inside it. No public dataset exercises the incident engine.

**Better candidates.** Verify licence and terms before use.

- **NPCI UPI ecosystem statistics.** Monthly per-bank **technical decline** and business decline percentages for remitter and beneficiary banks, plus volumes. These are real payment success-rate figures by issuer bank. Use them to calibrate the generator's bank-level decline rates and to benchmark "issuer bank outage" scenarios.
- **RBI payment system indicators** (monthly volumes and values by rail): realistic rail mix for the generator.
- **BCB Pix transaction statistics** (not only availability): daily volumes for seasonality.
- **PaySim** (synthetic mobile-money transactions derived from real logs; on Kaggle) and **IEEE-CIS** (card transactions with device and issuer attributes): realistic categorical cardinalities and amount distributions at transaction grain.
- **Your own anonymised gateway exports.** This is the only route to genuine attempt-level validation. The CSV upload path already exists for it.

**Recommendation:** reframe the open-data page as **"Calibration and method validation"**. Show which generator parameters come from which public source (for example, "bank technical-decline priors: NPCI, month X"), and run the SRM and decomposition code on real randomised and real payment aggregates.

---

## 8. Pipeline enhancements (data and platform)

| Area | Change | Why |
|---|---|---|
| Event contract | Add `order_id`/`parent_attempt_id`, `issuer_bank`, `psp_app`, `decline_class` (technical/business), a routing-decision event, and `ingested_at` | Retries, issuer outages, mix causality, as-of replay |
| Schema governance | Schema registry (Avro or Protobuf) with compatibility checks, plus a DLQ **topic** holding the encrypted raw payload | Reprocess quarantined messages instead of only hashing them |
| Projection | Store `first_terminal_at` and `first_terminal_type` on `payment_attempts` at ingest | Removes the window function and correlated subqueries in `cohort_sla_v1` and `experiment_itt_v1` |
| Write path | Replace the global lock with per-attempt idempotent upserts and partition-scoped ordering, or move the projection to Kafka Streams or Flink | Real horizontal scaling (F10) |
| OLAP | Continuous hourly rollups per route × bank × SLA bucket (Postgres materialised views at first, then ClickHouse or Pinot at scale) | Incident queries become millisecond scans over aggregates |
| Detection | Streaming detector (CUSUM per route against a same-hour baseline) that emits alerts → agent trigger | Moves from reactive question-answering to proactive detection |
| Checkpoints | Derive `attest` from reconciliation (settlement match ≥ threshold); scope invalidation to the affected stream and partition | Removes the manual step (F13) |
| Observability | Consumer lag, DLQ rate, freshness SLO, per-template latency, OpenTelemetry traces | Operational trust |
| Security | OIDC SSO, RBAC, Postgres row-level security per merchant or tenant, secret rotation, salted pseudonymisation | Bank-grade deployment |
| Demo performance | Pre-build fixture `.db` files (or precomputed JSON for every UI combination, about 450) at build time | Removes the 3–5 s cold start (F9) |
| Clean-up | Delete `web/`, `api/dashboard.html`, the legacy agents once re-platformed, and the root `paylens_demo_report.json` | One engine, one UI |

### Target HLD

```mermaid
flowchart LR
  subgraph Sources
    CO[Checkout / app] --> T1
    GW[Gateway callbacks] --> T1
    RT[Routing engine decisions] --> T1
    EX[Experiment service] --> T2
    CH[CI/CD + change mgmt] --> T3
    ST[Settlement files] --> REC
  end
  T1[(payments topic)] & T2[(assignments topic)] & T3[(changes topic)] --> SR[Schema registry + DLQ]
  SR --> SP[Stream processor<br/>dedup, projection, first_terminal]
  SP --> LED[(Postgres ledger + attempts)]
  SP --> OL[(OLAP rollups<br/>route × bank × SLA × hour)]
  SP --> DET[Streaming detector<br/>CUSUM / BOCPD]
  REC[Reconciliation job] --> WM[(Checkpoints)]
  DET -->|alert| AGT
  subgraph Brain
    AGT[Investigator agent<br/>hypotheses + bounded tool loop]
    TOOLS[Governed tools<br/>V2 cohort, decompose, drill-down, onset, experiment]
    EVAL[Eval harness in CI<br/>labelled scenarios]
    MEM[(Incident memory)]
    AGT <--> TOOLS
    AGT <--> MEM
  end
  LED & OL & WM --> TOOLS
  AGT --> API[FastAPI + streaming steps]
  API --> UI[Console]
  API --> SL[Slack / PagerDuty / Jira]
  UI --> HITL[Human approval]
```

---

## 9. Website enhancements

The current console is clean, accessible (a data table backs the chart), CSP-strict, and makes no CDN calls. These additions would make it explain itself:

1. **"What happened" summary card** above the stats. Generate it deterministically from the report, for example: *"Payments within 30 min fell 8.2 pp (93.2% → 85.0%). Nearly all of it (−8.1 pp) is UPI · Gateway B getting worse, not a routing change. It started about 10:00 UTC, shortly after CHG-8841. Impact: ≈ 5 failed payments/hour in this fixture. Next step: check Gateway B timeout logs; consider rerouting."*
2. **Answer key for synthetic scenarios.** A toggle shows what was injected: route, onset and cause. Visitors then see the tool recover the truth, which is the fastest way to understand the use case.
3. **Chart annotations.** Add vertical markers for detected onset and deploys, shading for the "still maturing" region, and a toggle to overlay the **settled-only** line. In the delay scenario that overlay makes the core insight visible at a glance.
4. **Waterfall chart:** baseline 93.2% → within −8.1 → mix −0.1 → unmatched 0 → current 85.0%. It is easier to read than the definition list.
5. **Drill-down.** Clicking a route opens bank, error-code and app-version breakdowns inside that route.
6. **"Ask PayLens" panel.** A natural-language question streams the agent's plan, each tool call (linked to the Evidence log) and the cited answer. This puts the agent on the public site, where today it is token-only.
7. **Money view:** failed payments, GMV at risk and affected users next to the percentage points.
8. **Guardrail honesty.** Show "No telemetry" (amber) instead of "pass" when both arms have zero events and the source isn't attested (F8).
9. **Formatting:** show p-values as "p < 0.001", and add a glossary popover for *SLA*, *mature cohort*, *mix effect*, *ITT* and *SRM*.
10. **Performance:** add skeleton loaders and pre-built fixtures, so the first load is under 500 ms.
11. **Guided tour** across the three scenarios, so a visitor understands the product in about 90 seconds.

---

## 10. Prioritised roadmap

| Phase | Scope | Outcome |
|---|---|---|
| **P0 (1–2 days)** | Centred mix attribution (F6); onset with a z-test or CUSUM, prior-only deploys (F7); "no telemetry" guardrail state (F8); pre-built fixtures (F9); p-value formatting | V2 numbers and headlines are correct; fast demo |
| **P1 (1 week)** | Labelled scenario library + eval harness in CI; wrap V2 as governed tools; intent router; baseline-kind parameter | The agent becomes measurable and runs on the correct engine |
| **P2 (2 weeks)** | Hypothesis-driven loop, drill-down by bank and app version, structured cited claims, Postgres checkpointer, streamed steps; UI summary card, answer key, annotations, waterfall, Ask panel | A real investigator agent, visible on the site |
| **P3 (3–4 weeks)** | Contract v2 (retries, issuer, decline class, `ingested_at`, routing events); `first_terminal` projection; rollups; streaming detector → proactive agent; NPCI calibration | Production-shaped pipeline |
| **P4** | OIDC/RBAC/row-level security, multi-tenant, load test, Slack/PagerDuty integration, incident memory | Pilot with a real payments team |

---

## Appendix: how the findings were reproduced

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q          # 69 passed
ruff check paylens tests scripts cli.py
```

- **Legacy agent questions (F3, F5).** Run `seed_database(attempts_per_day=8000, experiment_users_per_arm=3000)`, then `run_investigation(q)` for four questions: the 24 h UPI question gives a correct finding; "last 48 hours" and "last 6 hours" give "No material change"; and "Is the checkout experiment ready?" returns the incident narrative.
- **Legacy agent on V2 fixtures (F1, F2).** `PayLensSupervisor(sessions=<session factory bound to demo_engine("delay"|"mix")>)` with `config={"window_hours": 24, "window_end": ANCHOR}`.
- **V2 probes (F6–F8).** `TestClient(app).get("/api/v2/replay?scenario=mix|incident")` and `/api/v2/experiments/checkout`. Inspect `segments`, `hourly` and `guardrails`.
- **Cold start (F9).** `curl -w "%{time_total}"` against a fresh `uvicorn paylens.api.main:app`.
