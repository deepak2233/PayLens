# PayLens

**Version 2.1 · Agentic, ontology-driven payment incident investigation and checkout experimentation**

PayLens helps payments teams explain why checkout success dropped and decide whether a checkout change is ready for rollout review. Ask a question in plain language. The investigator resolves it against a payments ontology, tests every known cause and links deployments to the incident only through the service graph. It can tell apart a gateway regression, a routing-mix shift, delayed confirmations, an issuer bank outage and a business-decline surge, and it says when nothing needs explaining. Every number cites the governed SQL template, parameters and metric version that produced it.

[Open the live demo](https://pay-lens-eight.vercel.app/) · [How the pipeline works](#how-the-pipeline-works) · [Data sources](#data-sources) · [Run locally](#run-locally)

![PayLens console showing the hourly payment success trend and route attribution](docs/images/paylens-console.jpg)

## Explore the demo

| View | What you can investigate |
| --- | --- |
| **Investigate** (default) | Ask "Why did payment success drop?", "UPI, last 6 hours" or "HDFC payments failing". See the verdict, every hypothesis with its status and reasons, where the loss sits, each change accepted or rejected through an ontology path, the business impact, a runbook that needs human approval, and claims verified against the step that produced them. |
| **Agent lab** | Backtest scorecard comparing the fixed v2 pipeline, the agent, and the agent after its own ontology proposals are approved, by metric and incident kind. Curator demo: proposals with validation badges and a before/after re-run. Production-readiness checklist. |
| **Knowledge graph** | Browse the payments ontology by layer: topology, reasoning, decline taxonomy, change sources, and metrics and experiments. Select a node to see its class chain and relations. Competency questions and shape checks run live. Download JSON-LD. |
| **Incident replay** | Change the scenario, payment rail, cutoff, or outcome SLA. Inspect the funnel and break down the overall change by route performance and traffic mix. |
| **Experiment readout** | See how checkout conversion changed among assigned users. Switch the observation cutoff to see which checks block an early decision. |
| **Open data** | Explore published shopping conversion, randomized headline tests, and Pix network availability at their original reporting levels. |
| **Evidence log** | Inspect the approved queries, their parameters, source coverage, and metric versions. Download the result and supporting evidence as JSON. |

## How the pipeline works

```mermaid
flowchart TD
    Payments["Payment attempts and outcomes"] --> PaymentTopic["Kafka payment topic"]
    Assignments["Experiment assignments"] --> ExperimentTopic["Kafka experiment topic"]
    PaymentTopic --> Ingest["Validate, deduplicate and quarantine"]
    ExperimentTopic --> Ingest
    Ingest --> Store["PostgreSQL event ledger and attempt projections"]
    Store --> SQL["Read-only SQL snapshot"]
    SQL --> Incident["Incident replay"]
    SQL --> Trial["Experiment readout"]
    Incident --> Console["FastAPI, dashboard and evidence"]
    Trial --> Console
```

1. **Collect events.** A customer opens checkout and selects UPI. The application emits a start, method selection, initiation, and a terminal success or failure, with a stable event ID and a shared attempt ID. The checkout experiment publishes its user assignments independently.
2. **Build one record per attempt.** The Kafka worker validates the events, skips redelivered event IDs, and quarantines malformed messages. It writes the event ledger and attempt state to PostgreSQL before committing Kafka offsets. Event timestamps let it handle confirmations that arrive out of order.
3. **Compare cohorts at the same age.** The incident endpoint queries two equal-duration groups of mature starts through an approved SQL template. A start is mature once its outcome SLA has elapsed. PayLens divides the first terminal successes within that SLA by all mature starts and separately shows late and unresolved outcomes.
4. **Explain the change.** The report separates changes within each payment route from changes in how much traffic the route received. It breaks out routes present in just one cohort and shows the funnel and hourly trend. Nearby deployment records are timing evidence.
5. **Evaluate the checkout change.** The experiment endpoint counts each eligible assigned user once, including users who never started a payment. The preregistered protocol defines the split, enrollment period, outcome window, and minimum meaningful lift. The final readout checks assignment balance, attested source coverage, the 95% confidence interval, and uncertainty bounds for timeouts, duplicate charges, and refunds. A candidate still requires human review.
6. **Return the evidence.** FastAPI serves the dashboard and JSON readouts. The authenticated live path persists the report and query audit in PostgreSQL.

> **Example from the synthetic replay.** In **Delayed confirmations**, the success rate among observed terminal outcomes is **93.64%**. The 30-minute success rate across mature starts is **80.14%**, and the replay records **189 late outcomes**. The outcome deadline exposes the customer experience the settled-only rate misses.

The **public Vercel app** runs the same incident and experiment calculations on deterministic payment fixtures in SQLite and serves the published benchmark aggregates. The **private live path** connects the API to PostgreSQL and receives events from a continuously running Kafka worker. The question-driven LangGraph workflow remains available through the protected legacy API. The V2 calculations need no model key.

## Version 2: the ontology-driven investigator

```mermaid
flowchart LR
    Q["Question"] --> U["Understand: intent, entities, scope<br/>(ontology aliases)"]
    U --> P["Plan: tools from each hypothesis's testedBy"]
    P --> T["Governed SQL tools<br/>cohort, decompose, timing, drill-down,<br/>decline mix, impact"]
    T --> H["Score hypotheses against their signatures"]
    H --> L["Localise and link changes<br/>through service → gateway/bank/route paths"]
    L --> A["Verdict, verified claims, runbook (human approval)"]
    O[("paylens.ontology.json<br/>TBox + ABox")] -.-> U & P & H & L
```

- **Ontology as the single source of truth.** [`paylens/ontology/data/paylens.ontology.json`](paylens/ontology/data/paylens.ontology.json) holds 22 classes with an RDFS-style subclass hierarchy, 17 typed properties with domain, range and cardinality, and 64 individuals: rails, gateways, routes, issuer banks, services, decline codes and classes, dimensions, metrics, the checkout experiment and guardrails, hypotheses, tools, runbooks and intents. Payment facts stay in governed SQL; the ontology holds reference knowledge only.
- **Validated in CI.** [SHACL-style shapes](paylens/ontology/shapes.py) reject unknown classes, dangling edges, domain, range and cardinality violations, and ambiguous aliases. [14 competency questions](paylens/ontology/competency.py) run as tests. One of them checks that every ontology dimension is approved by the governed SQL tool.
- **Causal linking by path, not by time alone.** A deployment is linked only when the ontology connects its service to the scope of the leading cause and its timing fits the onset. In the issuer-outage scenario, a Gateway A TLS rotation lands minutes before the drop and is rejected, because a gateway change cannot cause an issuer outage.
- **Statistically gated.** A material drop needs at least −2 pp at z ≤ −1.96. The onset needs a significant, sustained two-proportion test. The within/mix attribution is centred, so the terms add up to the total change.
- **Evaluated against an answer key.** Five synthetic scenarios (gateway regression, routing-mix shift, delayed confirmations, issuer outage, steady control) carry injected truth. [The evaluation harness](tests/test_investigator.py) checks the verdict, localisation, onset, the exact linked change, decoy rejection and claim verification for every scenario.
- **No model key needed.** Reasoning is deterministic. If an LLM is configured, it only narrates the verified result.

## Version 2.1: the agentic layer

Version 2 ran a fixed tool sequence, picked one cause and used hand-tuned thresholds in code. Version 2.1 wraps the same ontology and governed tools in a bounded agent ([`paylens/agentic`](paylens/agentic)):

```mermaid
flowchart LR
    Q["Question"] --> U["Understand<br/>aliases → fuzzy match → optional model,<br/>constrained to ontology ids"]
    U --> O["Observe: cohort compare<br/>(stop early if not material)"]
    O --> D{"Decide next action<br/>value of information = priors ÷ cost<br/>(or a model choosing from that list)"}
    D --> A["Act: one governed SQL tool"]
    A --> S["Re-score hypotheses<br/>(supported / pending / refuted …)"]
    S -->|pending and budget left| D
    S --> R["Reflect: remove the explained gateway or bank,<br/>re-test the rest → second cause or joint cause"]
    R --> X["Explore: drill unexplained loss"]
    X --> G["Ontology gaps → curator proposals<br/>(validated by shapes + competency questions)"]
    G --> H["Human review → new ontology version"]
```

| v2 limitation | What 2.1 does |
| --- | --- |
| Fixed tool order | The agent picks the next tool from what pending hypotheses still need, within a step budget (default 10), and records a decision trace. |
| One cause only | Residual reflection removes the explained gateway or bank and re-tests what is left, so a gateway regression and an issuer outage at the same time are both reported, each with its own linked change. |
| Thresholds in code | A `calibration` block in the ontology holds every threshold; the backtest can sweep overrides before you change it. Small route-level incidents are caught by route-level materiality, and onset uses a per-segment change point. |
| Hand-maintained ontology | The curator turns unknown gateways, banks, decline codes and services into proposals (sources: service catalogue, data, rule or model, each with a confidence). Every proposal is checked against the shapes and competency questions. Approval on the live path writes a versioned `OntologyRevision`. |
| Alias-only parsing | Fuzzy entity resolution ("hdcf" → HDFC); with a model configured, entity extraction is limited to ontology ids by JSON schema. |
| App release untestable | A `ClientApp` service and a release rule compare each app version with the all-version baseline. |
| No measurement | A simulator generates 9 incident kinds with known answers; [`scripts/backtest.py`](scripts/backtest.py) scores each mode. |

**Backtest** (27 simulated cases, 3 seeds × 9 kinds, ontology 2.1.0):

| Metric | Fixed v2 | Agent | Agent + approved proposals |
| --- | --- | --- | --- |
| Right cause | 81.5% | 92.6% | 92.6% |
| Right place | 83.3% | 95.8% | 95.8% |
| Right change linked | 78.9% | 84.2% | 94.7% |
| Linked changes that are right | 100% | 100% | 100% |
| False alarms on the control | 0% | 0% | 0% |

The two remaining misses are honest: one business-decline surge falls below the materiality threshold (−1.94 pp), and one drift case has concurrent noise on another route. These are simulated incidents. Before relying on the numbers, rerun the backtest on your own labelled incidents.

**Optional model.** The agent is deterministic by default. Set `PAYLENS_AGENT_LLM=anthropic` (and `pip install .[agent-llm]`) to let Claude choose among the agent's allowed actions, extract entities and classify unknown decline codes. Every model reply is constrained by a JSON schema to ontology ids, refusals and invalid replies fall back to the heuristic policy, and a model choice can change which query runs next but never how a hypothesis is scored. `PAYLENS_AGENT_MODEL` (default `claude-opus-5-5`) and `PAYLENS_AGENT_EFFORT` (default `low`) tune it; requests enable server-side model fallbacks.

**Path to production.** On the live path the agent runs in shadow mode: reviewers label runs through `POST /api/v2/live/reports/{run_id}/feedback`, and `GET /api/v2/live/agent/shadow` reports agreement. Promote it to assistive use only after at least 50 labels at 90% agreement. Still needed for a real deployment: your own labelled incidents, the real change feed and service catalogue in place of the bundled sample, SSO with per-role reviewer access, and alerting on `GET /api/v2/agent/metrics`.

## Data sources

The public datasets cover observed conversion, controlled experiments, and network uptime. Payment gateway incidents and checkout treatment effects in the replay use synthetic events so the underlying change is known.

| Published dataset | What PayLens uses | Scope |
| --- | --- | --- |
| **UCI Online Shoppers Purchasing Intention** | **12,330 sessions**, including **1,908 purchases**. The app shows purchase conversion by visitor group. | Observed shopping outcomes. [UCI dataset and CC BY 4.0 terms](https://archive.ics.uci.edu/dataset/468/online+shoppers+purchasing+intention+dataset) |
| **Upworthy Research Archive** | **4,873** headline experiments in the exploratory archive. The pipeline excludes **1,050** in the documented randomization-risk period and screens the remaining **3,823**. The app shows a deterministic sample of **12**. | Randomized headline impressions and clicks. [Archive and CC BY 4.0 terms](https://upworthy.natematias.com/about-the-archive.html) · [Author correction](https://doi.org/10.1038/s41597-024-03600-w) |
| **Banco Central do Brasil SPI** | Monthly Pix settlement-network availability and published interruption records. The app shows availability alongside its regulatory minimum. | Payment infrastructure uptime. [BCB dataset](https://dadosabertos.bcb.gov.br/dataset/estatisticas-do-spi-sistema-de-pagamentos-instantaneos) · [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) |
| **Olist Brazilian E-commerce** | An optional legacy adapter maps order delivery and cancellation for fulfillment analysis. | Order fulfillment. [Olist source and CC BY-NC-SA 4.0 terms](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) |

The [benchmark snapshot](paylens/replay/data/benchmarks.json) records source URLs, checksums, and licenses. The [snapshot builder](scripts/build_benchmarks.py) regenerates the public aggregates. The [engineering review](docs/REVIEW.md) explains the research choices and the differences from the original implementation.

## Run locally

### Public replay

Use Python 3.12.

```bash
python -m pip install -r requirements.txt
python cli.py api
```

Open [localhost:8000](http://127.0.0.1:8000). FastAPI serves both the console and query API. Vercel uses the FastAPI entry point defined in `pyproject.toml`.

### Kafka and PostgreSQL

Docker Compose starts a local Kafka broker, PostgreSQL, the consumer, and the API on localhost.

```bash
cp .env.example .env
docker compose up --build -d
docker compose --profile seed run --rm producer
```

Open [Connect live feed](http://127.0.0.1:8000/#live) and enter the `PAYLENS_API_TOKEN` from your local `.env`. Live reports persist in PostgreSQL. Without an attested payment checkpoint, the API uses the latest observed event as the analysis horizon.

For an existing PostgreSQL volume, create the reader login before starting the app. Run migrations with the owner account and use separate credentials for ingestion, API audit writes, and read-only analytics. The [role setup](sql/init.sql) grants access to the V2 analysis tables through a no-login role. Use `sslmode=verify-full` for external PostgreSQL connections and a TLS listener for Kafka.

```bash
python -m paylens.replay.ops migrate
python -m paylens.replay.ops register experiment-protocol.json
python -m paylens.replay.ops attest payments 2026-10-01T01:00:00Z
```

Register the [experiment protocol](paylens/replay/experiment.py) before enrollment. Advance the `payments`, `assignments`, and `guardrails` checkpoints after reconciling the corresponding upstream partitions and late events. A new event older than a checkpoint invalidates that checkpoint. The worker serializes projection writes with a transaction lock. Benchmark that path against the intended traffic volume.

### API entry points

| Endpoint | Access |
| --- | --- |
| `GET /api/v2/investigate?question=…&scenario=incident\|mix\|delay\|bank\|steady` | Public investigator on synthetic scenarios |
| `GET /api/v2/scenarios` | Public scenarios and their answer keys |
| `GET /api/v2/ontology`, `/ontology/validate`, `/ontology/jsonld`, `/ontology/entities/{id}`, `/ontology/resolve?text=…` | Public ontology graph, checks, JSON-LD export, entity lookup and question resolution |
| `GET /api/v2/replay`, `GET /api/v2/experiments/checkout`, `GET /api/v2/benchmarks` | Public replay and benchmarks |
| `GET /api/v2/agent/investigate?question=…&scenario=…\|case=compound-1` | Public agentic investigator; `case` picks a simulated incident (`/api/v2/agent/cases`) |
| `GET /api/v2/agent/curate?case=drift-0`, `/agent/backtest`, `/agent/status`, `/agent/metrics` | Public curator what-if, backtest report, engine status, Prometheus metrics |
| `POST /api/v2/live/agent/investigate` | Bearer token, PostgreSQL; runs the agent on the live ontology version and stores curator proposals for review |
| `GET /api/v2/live/ontology/proposals`, `POST /api/v2/live/ontology/proposals/{id}/decision`, `GET /api/v2/live/ontology/revisions` | Bearer token; review proposals, approve (writes a new ontology version) or reject |
| `POST /api/v2/live/reports/{run_id}/feedback`, `GET /api/v2/live/agent/shadow` | Bearer token; shadow-mode labels and agreement |
| `POST /api/v2/live/investigate` | Bearer token, PostgreSQL; investigates the live store and persists the result |
| `POST /api/v2/live/replay`, `POST /api/v2/live/experiments/{id}` | Bearer token, PostgreSQL, and read-only analytics connection |
| `GET /api/v2/live/reports/{run_id}` | Bearer token and persisted report |

The authenticated legacy CSV endpoint and CLI use isolated temporary stores. The API caps CSV files at 8 MiB. CSV stage summaries support exploratory analysis. Precise outcome timing and experiment coverage require event-level data.

## Verification

The release passes **114 Python tests**, including the ontology checks, the investigator answer-key harness and the agentic layer (agent loop, curator, review workflow, backtest), and desktop and mobile browser checks. A Kafka-to-PostgreSQL integration run verified **488 distinct events** and **200 assignments**, including duplicate delivery, malformed-message quarantine, and authenticated incident and experiment readouts. [Release CI](https://github.com/deepak2233/PayLens/actions/runs/45873663465)

```bash
python -m pip install -r requirements-dev.txt
ruff check paylens tests scripts cli.py
python -m pytest -ra
node --check public/assets/app.js
```

Use [the streaming smoke test](scripts/smoke_stream.py) against disposable Kafka and PostgreSQL services configured with `.env.example`. A bank rollout requires the bank’s event contracts, reconciliation, identity and tenant controls, production monitoring, and load testing. [Service boundaries](SERVICES.md)
