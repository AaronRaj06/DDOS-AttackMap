# ML plan: flow-level DDoS detection on CIC-DDoS2019

Status: **approved 2026-11-28.** Decisions:
1. CIC flows become a third event source beside Radar: `EVENT_SOURCE=radar|cic|both`, default `radar`.
   The real Radar arcs stay the default view.
2. The existing IP classifier and its daily launchd job stay. In the docs they are the "IP classifier"
   and the "flow detector".
3. Inference runs on `onnxruntime-node`.
4. The attack-type model is included.
5. No separate `PROJECT_INFO.md`: a second overview would go stale the way the old one did. The
   accurate description goes into `PRODUCT.md` and `README.md`, and PRODUCT.md says the whole project
   was built by its author. (The brief asked for a rewrite of a file that no longer exists.)
6. A Python 3.12 venv, because some wheels lag on 3.14. The loader reads straight from the zips,
   because this machine has about 6 GB of free disk.

## 1. Where the brief and the code disagree (please decide these first)

The brief describes the repo as it was before commit `112a94b` ("Rebuild as a Radar and AbuseIPDB
threat map"). Here is what the code on `feat/live-threat-data` actually does:

| Brief says | Code actually has | Effect on the plan |
|---|---|---|
| `eventGenerator.js` invents pps, port, protocol and fingerprint | It replays **real Cloudflare Radar** country-to-country routes, weighted by share (`generateEvent`). Events have no pps, port or protocol. Demo mode uses built-in routes and is labelled as demo. | A default of `EVENT_SOURCE=replay` would **replace real Radar arcs** with lab flows on simulated locations. That goes against the README's "What is real" rule. See Q1. |
| `services/scorer.js` holds the rule formula | **Deleted** in `112a94b`. Still in git history (`git show 112a94b^:backend/services/scorer.js`). | The Python port of the rules works from that historical file. It doesn't exist in the live app, so live `rule_score` means bringing a slimmed-down version back. |
| AbuseIPDB enriches each event (24 h cache, 429 handling) | AbuseIPDB is used for the **blacklist** (dots, every 6 h) and for `/check` **labels** for the IP classifier. Nothing enriches events. | CIC flows use private lab IPs, so they can't be enriched anyway. The flow events carry no AbuseIPDB field, and the plan says so. |
| Auth | None. `/login`, `/signup` and `/dashboard` redirect to `/`. | Nothing to keep. |
| `Event` schema: 30-day TTL and compound indexes | Collection `replay_events`, a 3-day TTL on `ts`, a unique `id`, and `source` limited to `radar` or `demo`. | The new fields are optional, and a new `source: 'cic'` value is added. Existing indexes stay as they are. |
| `PROJECT_INFO.md` is stale | **Doesn't exist.** `PRODUCT.md` and `README.md` are the docs. | Create `PROJECT_INFO.md` if you still want it. See Q5. |
| Node 18+ | `engines: >=22.12`, local Node 26.13. | No change needed. |
| Phase 8 bugs | **Already fixed.** `globeScene.js` disposes geometry and material and removes arcs by index (`removeArc`). The broadcaster terminates sockets over `MAX_BUFFERED_BYTES`. `useWebSocket` uses exponential backoff with jitter. | Phase 8 is dropped. |
| No ML today | There is a **JS logistic-regression IP classifier** (`backend/ml/`). It predicts "will this blacklisted IP get a DDoS report", and a daily launchd job collects labels for it. The last run reached AP 0.387 against a 0.336 base rate (1.15×), so the guardrail refused to save it. | Two separate models with different questions. Naming needs care: "IP classifier" and "flow detector". See Q2. |

## 2. Proposed design

```
ml/data/raw/{01-12,03-11}/*.csv  (git-ignored)
  └─ ml/src/load.py     chunked read, strip column names, drop duplicate and leaky columns, inf→NaN, sample
  └─ ml/src/split.py    train day 01-12 → train / validation (time-ordered within each attack file); test day 03-11
  └─ ml/src/rules.py    port of historical scorer.js (no AbuseIPDB)
  └─ ml/src/train.py    LogReg + LightGBM; threshold chosen on validation
  └─ ml/src/evaluate.py metrics.json, confusion matrices, per-attack recall, feature importance
  └─ ml/src/export.py   model.onnx + preprocessing spec + 200-row parity fixture + replay file
backend/ml/flowModel.js     onnxruntime-node session, same preprocessing, returns model_score/label
backend/services/flowReplayer.js   streams held-out test flows at FLOW_RATE, keeps the label off-model
frontend: ModelVsRules panel + verdict fields in the existing event card
```

### Data (Phase 1)
- **Files to download.** From the CIC-DDoS2019 page, get `CSV-01-12.zip` (training day) and `CSV-03-11.zip`
  (testing day). Extract them to `ml/data/raw/01-12/` and `ml/data/raw/03-11/` without renaming anything.
  Phase 1 prints the files it finds and the labels in each before going further.
- **Expected labels (still to verify).** CIC documents 01-12 as DNS, LDAP, MSSQL, NetBIOS, NTP, SNMP,
  SSDP, UDP, SYN, TFTP, UDP-lag and WebDDoS, and 03-11 as PortMap, NetBIOS, LDAP, MSSQL, UDP, UDP-lag and
  SYN. If that holds, **PortMap appears only on the test day**, and its recall is reported as an
  "unseen attack" result.
- **A chronology warning.** I believe the CSV timestamps put 03-11 (3 Nov 2018) *before* 01-12
  (1 Dec 2018). If so, "train on day 1, test on day 2" isn't forward in time. It is still a different
  capture, which is what stops leakage. I'll check the `Timestamp` column and write the result down
  instead of assuming.
- **Sampling.** Benign rows are scarce (tens of thousands against tens of millions of attack rows). Keep
  **all** benign rows, and take up to a fixed number of attack rows **per attack file**, with a fixed seed
  and a chunked reservoir. Precision and PR-AUC depend on the sampled prevalence, so `metrics.json`
  records the test prevalence. Per-attack recall and benign false-positive rate don't depend on
  prevalence, so they are reported too.
- **Cleaning.** The steps the brief lists, plus dropping constant columns and deduplicating identical
  feature rows *within* a split. Each one is logged with counts in `DATA_NOTES.md`.

### Split (Phase 1–2)
- Test set: day 03-11 only.
- Validation set: the last 20% by `Timestamp` of each day-01-12 attack file, with benign rows split the
  same way. `Timestamp` is used for ordering, then dropped.
- Leakage checks to record: exact-duplicate feature rows across train and test, how many test rows
  match a train row, and a model trained only on `Destination Port` and `Protocol`, to show how much
  those two columns alone explain.

### Models (Phase 2–3)
- **Rules baseline:** pps comes from `Flow Packets/s`, the port from `Destination Port`, the protocol
  from `Protocol` (6 is TCP, 17 is UDP), and SYN flood is `SYN Flag Count > 0 and ACK Flag Count == 0`.
  The fingerprint-only reasons don't change the score, so they are dropped. With no AbuseIPDB, the
  score can reach at most 0.8. Its threshold is also chosen on validation.
- **Logistic regression:** `StandardScaler` plus `log1p` on heavy-tailed rates, with class weights.
- **Main model: LightGBM** (CPU, minutes to train). It exports to ONNX through `onnxmltools`. No MLP
  unless the boosted trees leave a clear gap.
- **Threshold:** maximise F1 on validation, then freeze it. (The IP classifier uses F0.5. A missed
  attack costs more here, so F1. I'll defend it either way.)
- **Optional attack-type model:** the classes shared by both days only, with the confusion matrix
  shown in full.

### Evaluation (Phase 3)
`ml/results/metrics.json` is the single source of truth. It holds, for each model on the test day:
precision, recall, F1, PR-AUC, ROC-AUC, the confusion matrix, per-attack-type recall, the threshold, the
test prevalence and row counts. It also holds the top features by LightGBM gain, each with a
one-line meaning. Node inference latency (p50/p99) is written to `ml/results/latency.json` by a Node
script. If test F1 comes out above 0.99, the leakage checks above get written into the report before
any number goes in the README.

### Export and parity (Phase 4)
- `model.onnx` plus `preprocess.json` (feature order, which columns get `log1p`, fill values).
  Preprocessing is a plain lookup, so it is easy to repeat exactly in JS.
- `ml/results/parity_sample.json` holds 200 test rows and the Python scores. A `node --test` case
  checks Node scores against them within 1e-5. CI then needs no Python, only the committed fixture
  and model.

### Backend (Phase 5)
- `flowReplayer.js` reads the preprocessed test file (gzipped CSV, so no Parquet dependency in Node)
  and emits events at `FLOW_RATE` (default 1.5/s, close to today's pace). Each event gets a simulated
  `src` and `dst` location and `geo_simulated: true`. The true label stays on the event for live
  counters and is never passed to the model.
- Each flow event carries `rule_score`, `model_score`, `model_label`, `reason[]` and optionally
  `model_attack_type`. `suspicious_score` equals `model_score`.
- The schema gets optional fields and `source` gains `'cic'`. The CSV export gets the new columns
  (blank for Radar events). Existing REST and WebSocket shapes stay the same, and existing tests must
  pass unchanged.
- Live counters (TP, FP and FN for each scorer) live in memory and appear in `/health`, plus a small
  `GET /flows/stats`.

### Frontend (Phase 6)
- Flow arcs are coloured by the model verdict. The event card shows the verdict and confidence, the
  rule score, a "rules disagree" marker and the attack type, and labels the locations as simulated.
- A new "Model vs Rules" panel inside the existing `Panels` system shows live counters and the
  offline test table (from `metrics.json`, served by the backend).

### Docs (Phase 7)
README sections, `docs/RESUME_BULLETS.md` and `docs/INTERVIEW_NOTES.md` as the brief describes. Every
number links to a file in `ml/results/`.

## 3. Risks
- **Python 3.14 is new.** LightGBM, onnxmltools and onnxruntime wheels may lag behind it. Fallback: a
  `uv` or `venv` with Python 3.12, pinned in `ml/requirements.txt`.
- **`onnxruntime-node` is a native dependency of about 50 MB.** It grows the Docker image and needs
  prebuilt binaries on Fly and Render. See Q3.
- **Disk and time.** The extracted CSVs are tens of GB. Reading in chunks with column selection keeps
  memory low, but a first pass over the data may take 10–30 minutes.
- **Results may be near-perfect even with a day split,** because reflection attacks are very easy to
  separate on port and protocol. The real story may be benign false positives and PortMap recall, not
  F1.

## 4. Open questions
1. **Event source.** (a) **Recommended:** add CIC flows as a third source next to Radar
   (`EVENT_SOURCE=radar|cic|both`, default `radar`). Real Radar arcs stay the default and the flow
   detector gets its own toggle and panel. (b) Do what the brief says: `replay` by default, so the globe
   mostly shows lab flows on made-up locations.
2. **The existing IP classifier and its daily launchd job.** Keep both as they are and name them
   distinctly (recommended), or retire them?
3. **Inference runtime.** `onnxruntime-node` as the brief asks (recommended, since parity with Python
   is guaranteed by the format), or evaluating the exported LightGBM trees as JSON in plain JS, with no
   new dependency, matching how the IP classifier runs?
4. **Attack-type model.** Include it in Phase 3, or skip it?
5. **`PROJECT_INFO.md`** doesn't exist. Create it, or fold its content into `PRODUCT.md`?
