# Global DoS Attack Map: the complete guide

This guide explains how the project works and why it was built this way, then gives an interview
question bank with answers. Every claim in it is backed by the code. Where a number appears, its
source is named. A question that has no measured answer says so.

- [1. The project in one minute](#1-the-project-in-one-minute)
- [2. What problem it solves and what makes it different](#2-what-problem-it-solves-and-what-makes-it-different)
- [3. Architecture](#3-architecture)
- [4. Deep dives](#4-deep-dives)
- [5. Numbers you may quote, and numbers you may not](#5-numbers-you-may-quote-and-numbers-you-may-not)
- [6. Interview question bank](#6-interview-question-bank)

---

## 1. The project in one minute

**30-second version.** A real-time 3D globe of denial-of-service activity, built from real data. It
pulls attack trends from Cloudflare Radar every 15 minutes and replays them as arcs over a WebSocket.
It plots IPs reported to AbuseIPDB at their approximate location, detects traffic spikes with a
robust statistical test, and sends alerts. A small classifier ranks which reported networks are
likely DoS sources. Most "live attack maps" animate made-up attacks. This one only draws what its
sources support, and labels everything that is simulated.

**2-minute version.** Add the stack: Node.js with Express 5 and `ws`, optional MongoDB, and React 19
with Vite and Three.js, shipped as one Docker image with CI. Add the hard parts:
- staying inside free API quotas across restarts
- never joining two datasets that have no common key
- a spike detector that doesn't false-alarm on bursty traffic
- privacy masking that can't be reversed by probing
- a classifier with guardrails that refuse to ship a useless model
- accessibility and performance on a wall display that runs for days.

Finish with what is in progress: a flow-level ML detector on the CIC-DDoS2019 dataset, evaluated
against the old rule-based scorer on a held-out capture day.

## 2. What problem it solves and what makes it different

- **Audience:** people reviewing the project, who need to understand and trust it in a minute or
  two, and operators who keep it on a second screen or wall display to notice spikes
  (`PRODUCT.md`).
- **The problem with typical attack maps:** they draw random arcs between random countries. They look
  impressive and mean nothing.
- **This project's rule:** it shows only what the data supports, and says what each thing means.
  - Radar's layer 3 data has no target country, so no target is invented. Layer 3 targets are a
    separate list.
  - Layer 3 origins are the Cloudflare data-centre country that received the traffic, because source
    IPs in network-layer attacks can be spoofed.
  - Radar publishes no IPs and AbuseIPDB publishes no victims, so the two are drawn as separate layers
    and never joined into fake attacker-to-victim pairs.
  - Demo mode (no API keys) is always labelled as demo.

## 3. Architecture

```
Cloudflare Radar ──15 min──┐
AbuseIPDB blacklist ─6 h───┤
DB-IP Lite (offline) ──────┼─> Intelligence (state + health) ──> snapshot/state ──┐
IP classifier (model.json) ┘            │                                        │
                                        └─> routes ─> EventGenerator ─> event ───┼─> WebSocket ─> React + Three.js
                                                         │                       │
                                                         ├─> EventStore (1,000) ─┴─> REST + CSV
                                                         └─> MongoDB (optional, 3-day TTL)
```

- **One process, one image.** Express serves the API, the WebSocket and the built frontend.
- **Intelligence** (`backend/services/intelligence.js`) is the single owner of upstream state. It
  holds the Radar parts, the series, the detected spikes, the threats and the health of each source.
  Everything else reads from it.
- **Push, not poll, for the browser.** A client gets a snapshot on connect, then deltas: `event` for
  each replayed arc and `state` when a source refreshes.
- **Persistence is optional.** Without MongoDB the app works fully, and restarts lose only the
  in-memory buffer and series history.

## 4. Deep dives

### 4.1 Cloudflare Radar ingest
- Ten endpoints per refresh: layer 3 and layer 7 top attack pairs, the layer 3 vector summary,
  layer 3 and layer 7 timeseries (2 days in 15-minute buckets), top targets for each layer, layer 3
  duration and bitrate distributions, and week-over-week vectors (`7d` against `7dcontrol`).
- Layer 7 queries filter `mitigationProduct=DDOS`. Without it, layer 7 also counts WAF and
  bot-management blocks, which aren't DDoS.
- The requests run under `Promise.allSettled`, so each part fails on its own, and the source state is
  `ok`, `partial`, `stale` or `error`.
- Parsers validate the shape and drop rows that don't fit (unknown country, a non-finite or
  non-positive share). They throw a clear error on an unexpected envelope.
- `fetchJson` uses a 20 s timeout and `redirect: 'error'`. Its error messages never include URLs,
  headers or bodies, because they reach clients through `/health`. A 400, 401 or 403 adds the hint
  "check the API key". Cloudflare returns 400, not 401, for a malformed token.
- The token needs only `Account > Radar > Read`. The README says never to use a Global API Key:
  least privilege.

### 4.2 AbuseIPDB and the quota problem
- The free tier allows 5 blacklist calls a day and 1,000 `/check` calls a day.
- The blacklist refreshes every 6 hours, which is 4 calls a day. The next allowed time is written to
  `backend/.cache/blacklist.json` **before** the request goes out, so a crash mid-request or a
  restart loop can't use up the quota. The file is written to `*.tmp` and then renamed, so it can't be
  left half-written.
- Retry policy: a network error (no HTTP status, so no quota spent) retries in 15 minutes. A 401 or
  403 (the key was rejected, so no quota spent) retries in 1 minute. Anything else waits at least
  6 hours, or `Retry-After` if that is longer.
- `/check` is used only by `npm run ml:collect`, to label training data, at up to 950 a run. That
  leaves headroom under the 1,000 limit.

### 4.3 Privacy and masking
- Full IPs never leave the server. Public points are `/24` (IPv4) or `/48` (IPv6) networks with a
  2-decimal lat/lon.
- `/lookup` reports only whether the **network** is listed (`networkListed`), never whether the exact
  IP is. An exact answer would let anyone rebuild the blacklist by probing addresses one at a time. A
  test checks that a listed IP and its unlisted neighbour get identical answers.
- Private, loopback, link-local, documentation, CGNAT, multicast and other reserved ranges are refused
  (`services/ip.js`, using Node's `BlockList`). IPv4-mapped IPv6 addresses are checked against the
  IPv4 ranges.
- The lookup is offline (DB-IP Lite on disk), so a visitor's query is never forwarded to a third party.
- At most 1,000 points are published, and at most half of them are flagged unless there is nothing
  else to show. That keeps the map from becoming a "hit list".

### 4.4 Spike detection (`services/spikes.js`)
- **Score:** a robust z-score, `(x − median) / max(1.4826·MAD, 0.05)`, on the **log** of the value,
  against the previous 24 hours.
  - **Why robust:** the median and MAD aren't dragged up by the spike itself the way a mean and
    standard deviation are. 1.4826 makes MAD match the standard deviation for normal data.
  - **Why log:** traffic noise is multiplicative, so raw values are right-skewed. In simulation, a
    plain z-score false-alarmed on 3% to 21% of days (code comment). On a log scale, a floor of 0.05
    means "about a 5% change" whatever the unit, and it stops a flat baseline (MAD = 0) from turning
    every wobble into an infinite z.
- **Hysteresis:** a spike starts after 2 points in a row at z ≥ 3.5, or 1 point at z ≥ 6. It ends
  when z drops below 2. This stops a noisy plateau from flickering into many spikes.
- **Clean baseline:** points inside a spike stay out of later baselines, and while a spike runs, it is
  compared against the baseline frozen at its start.
- **Gaps:** a gap longer than 3 normal intervals ends a running spike and is never filled in.
- **Status:** `unavailable` with fewer than 24 baseline points, `spike` while one is open,
  `elevated` while the latest z is ≥ 2, `normal` otherwise. The worst layer wins.
- **Known limit** (written in the code as a `shortcut:`): a permanent level shift stays a "spike"
  until the 3-day retention drops its old baseline.
- **Evaluation:** `npm run spikes:simulate`, 300 simulated series per row (table in the README).
  There were no false alarms on any noise type. Under skewed noise, detection of moderate surges is
  weak. The thresholds are starting values, not tuned on labelled real attacks.

### 4.5 Alerts (`services/alerts.js`)
- One Slack-compatible `{"text": ...}` post when a spike **starts**. It goes out after the dashboard
  broadcast, so a slow webhook never delays the UI.
- Dedupe per spike, plus a 30-minute cooldown. A spike held back by the cooldown is announced later if
  it is still running. One that ended during the cooldown never is.
- Dedupe and cooldown state is stored in `backend/.cache/alerts.json`, so a crash loop can't send the
  same alert repeatedly.
- Safety:
  - The URL comes only from the environment, must be `https` with no credentials, and literal
    private or loopback hosts are refused at startup.
  - Redirects aren't followed, requests time out after 5 s, and a failure is retried once.
  - Logs never print the URL.
- Known limit: a hostname that *resolves* to a private address isn't caught (written as a
  `shortcut:`). It's acceptable because only the operator sets the URL.

### 4.6 The IP classifier (`backend/ml/`)
- **Question:** will this blacklisted IP get an AbuseIPDB "DDoS Attack" report (category 4)?
- **Why a model:** a label costs one `/check` call (1,000 a day), while the blacklist has up to
  10,000 IPs. The model scores all of them from free metadata.
- **Features** (`features.js`):
  - IPv6 or not
  - a hosting or cloud keyword in the AS name, or an access-ISP keyword
  - `log1p` of the hours since the last report
  - missing ASN
  - one-hot country (the 30 most common with at least 5 rows)
  - one-hot ASN (the 50 most common with at least 5 rows)

  Report categories are the label, so they are never features: that would be leakage.
- **Model:** logistic regression written in plain JS. Features are standardized, the classes are
  weighted, it runs 400 epochs of full-batch gradient descent with learning rate 0.1 and L2 0.01.
  It needs no dependencies and is fully explainable.
- **Split:** 70/15/15, decided by a SHA-256 hash of the `/24` or `/48`. A whole network lands in one
  split, so neighbouring IPs, which behave alike, can't leak between train and test. The hash also
  makes the split deterministic.
- **Threshold:** chosen on validation by F0.5, which values precision twice as much as recall,
  because a wrong "DoS source" flag is the costlier mistake. The test set is only reported.
- **Metric:** average precision, with tied scores grouped so that input order can't inflate it.
  It's compared against the positive rate, which is what random ranking would score.
- **Guardrails:**
  - Training needs at least 500 rows, and at least 30/10/10 of each class in train/validation/test.
  - A model is saved only if its AP is at least 1.2× the positive rate.
  - A loaded model is checked for shape, and the state becomes `stale` after 30 days.
  - It needs the ASN database. Without it the model is switched off, because it learned from ASN
    features.
- **Explanations:** for a linear model, `weight × standardized value` is each feature's exact
  contribution to the logit. `/threats/{network}` returns the top 3 contributions plus the sum of
  the rest, and a test checks that `sigmoid(bias + parts)` equals the score.
- **Current result:** the last run (2026-11-27, about 950 labels) reached AP 0.387 against a 0.336
  base rate, which is 1.15×. It was **refused**. A daily launchd job keeps collecting labels.

### 4.7 Replay and storage
- `generateEvent` first picks a layer uniformly, then a route weighted by share **within** that layer,
  because shares are percentages within a layer. Mixing both layers into one pool would be wrong.
- It runs every 700 to 1,200 ms with random spacing, so the motion doesn't look mechanical.
- `EventStore` is a 1,000-event buffer. On restart, the newest events come back from MongoDB with
  duplicates removed by id.
- The MongoDB collection `replay_events` has a 3-day TTL. At about 90,000 events a day, that fits a
  free Atlas cluster. Writes don't block the replay, and a failing database is logged once rather
  than on every write.
- Series points are upserted on `(layer, t)` and kept for 7 days, so the spike baseline is there
  immediately after a restart.

### 4.8 WebSocket server
- The Origin check rejects other sites unless they are listed in `ALLOWED_ORIGINS`. A cross-site
  WebSocket isn't covered by CORS, so this check is the only protection (CSWSH).
- Limits: 500 clients in total, 20 per IP, client messages capped at 1 KB.
- A 30 s ping/pong heartbeat terminates dead connections.
- Backpressure: a socket with more than 1 MB of unsent data is terminated rather than allowed to
  grow the server's memory.
- With `TRUST_PROXY`, the client IP is read from `X-Forwarded-For`, from the right, past the number
  of trusted hops. Reading the leftmost value would let a client spoof its IP.

### 4.9 HTTP API hardening
- Helmet security headers and a CSP, with no wildcard CORS.
- Rate limits:
  - 120 requests a minute for data endpoints
  - 30 a minute for `/lookup`, the only call that takes an address from the caller
  - 60 a minute for `/metrics`
- `limit` is validated as an integer from 1 to 1000. Networks are accepted only in the canonical form
  `networkOf()` prints.
- Errors return generic messages, and stack traces are logged only on the server.
- `/metrics` exists only when `METRICS_TOKEN` is set (at least 16 characters). It uses bearer auth,
  compared in constant time.

### 4.10 Frontend
- React 19 and Vite. State comes from one reducer over WebSocket messages (`utils/feed.js`). The
  visible event list is capped at 50, with a separate `received` counter.
- The Three.js globe (`utils/globeScene.js`):
  - Arcs are great-circle tubes, with a thicker invisible tube so a thin arc is easy to click.
  - An opaque core hides the far side, both for the eye and for picking.
  - Dots for reported IPs and rings for flagged ones, so the difference never relies on colour.
  - A density glow when zoomed out.
  - Removed objects have their geometry and material freed, which prevents a GPU memory leak.
  - Keyboard controls work the same as the mouse.
- Without WebGL, a flat map is shown instead.
- Accessibility:
  - Severity is shown as an icon and a word as well as a colour.
  - 44 px targets, WCAG AA contrast and colour-blind-safe tokens, enforced by token tests.
  - A skip link, an accessible combobox, and focus that returns after closing a card.
  - Reduced motion follows the system setting.
  - Every element on the map can also be reached from a list.
  - An axe-core audit runs in e2e.
- Kiosk mode, filters stored in local storage and overridable by URL parameters, and a phone layout
  with a menu and bottom sheet.
- `/tour` is a scroll-driven 3D explainer. Each scene says whether its data is `live` or
  `illustrative`, and a 2D fallback serves reduced motion and devices without WebGL.

### 4.11 Testing and delivery
- The backend has 124 `node:test` tests (as of 2026-11-28), with upstream APIs mocked using their
  published response shapes. They cover parsers, spikes, alerts, the classifier, the routes and the
  WebSocket limits.
- The frontend has unit tests (utilities, tokens, tour content checked against the server's
  formatters) plus Playwright e2e tests in a real browser against the backend in demo mode:
  - the globe isn't blank
  - filters, the keyboard, a 320 px viewport, kiosk mode and the fallbacks work
  - every tour scene loads
  - the axe audit passes
- CI (GitHub Actions) runs backend tests on Node 22 and 24, then frontend lint, tests and build, then
  e2e, with `npm audit` at high severity. Actions are pinned by SHA and `persist-credentials: false`.
- A multi-stage Docker build runs as the `node` user, with a HEALTHCHECK on `/health`. `GEO=1` bakes
  in the DB-IP databases.
- Fly.io (always on) and Render (free, sleeps when idle) are both configured.

### 4.12 The flow detector (in progress, see `docs/ML_PLAN.md`)
- **Goal:** replay real labelled flows from CIC-DDoS2019, score each one with a trained model and with
  the old rule-based scorer, and measure honestly whether the model beats the rules on a held-out day.
- **Data:** the cleaning is done and tested (`ml/src/cic.py`).
  - Column names are stripped and repeated columns dropped, with a check that the copies match.
  - Columns that leak the label are dropped: Flow ID, source and destination IPs, source port,
    SimillarHTTP, and the row index.
  - `inf` becomes NaN and those rows are dropped, with the drops counted per label.
  - Labels are normalised across the two days.
  - Every benign row is kept. Attacks are sampled uniformly, up to a cap per file and label, using
    seeded priorities.
- **Method:**
  - Train on one capture day and test on the other. No random split, because near-duplicate flows
    inflate the score.
  - The threshold is chosen on validation only.
  - Baselines are the ported rules and a logistic regression. The main model is LightGBM, exported to
    ONNX and run in Node with `onnxruntime-node`, with a 200-row parity test against Python.
- **Status:** not yet run on real data, so there are no results yet.

## 5. Numbers you may quote, and numbers you may not

| Number | Source | Safe to quote |
|---|---|---|
| 124 backend tests passing | `cd backend && npm test`, 2026-11-28 | Yes. Re-run before quoting. |
| Spike detection table (0 false alarms in 300 series, recall by noise type) | README, `npm run spikes:simulate` | Yes, and always say "on simulated series" |
| IP classifier AP 0.387 against 0.336 base rate (1.15×), refused | the training run on 2026-11-27 | Yes, as a negative result |
| Tour at 60 fps on an Apple M1 at 1440×900 | README, measured | Yes, with the hardware named |
| Radar refresh every 15 min, blacklist every 6 h, 10 Radar calls per refresh | code constants | Yes |
| Any flow detector accuracy, F1 or AUC | nothing measured yet | **No** |
| "Detects attacks in real time" | Radar lags by up to about 15 minutes, and arcs are trend samples | **No**. Say "near-real-time trends". |

---

## 6. Interview question bank

The answers are short, so you can say them out loud. Go deeper using section 4.

### 6.1 Overview and motivation
1. **Walk me through the project.** Use section 1: real data sources, a globe over a WebSocket,
   spike detection, a classifier with guardrails, and honesty about what is simulated.
2. **Why did you build it?** Most attack maps animate fake data. I wanted one that is honest, plus a
   chance to practise real-time systems, statistics and ML under real constraints like quotas,
   privacy and accessibility.
3. **Who is the user?** People reviewing the project, who need to understand it in a minute or two,
   and operators watching for spikes on a wall display.
4. **What is real and what is simulated?** Real: Radar trends, routes, vectors and series; AbuseIPDB
   reported IPs; offline geolocation. Simulated: the replay pace, since each arc is a weighted sample
   of a 24-hour trend, and demo mode, which is labelled.
5. **What does one arc mean?** One sample drawn from Radar's country-pair share over the last 24 hours,
   weighted by that share. It is not one observed attack.
6. **Why not show attacker-to-victim pairs from AbuseIPDB?** AbuseIPDB has no victims and Radar has no
   IPs. Joining them would invent relationships that don't exist.
7. **What was the hardest part?** Pick one and go deep: quota-safe scheduling across restarts, spike
   detection on skewed noise, or guardrails that refuse a weak model.
8. **What are you most proud of?** The honesty rules are enforced in code and tests, not just stated
   in docs. For example, a test checks that a listed IP and its unlisted neighbour get the same
   lookup answer.
9. **What would you do differently?** Plan for horizontal scaling earlier: Redis for rate limits and
   fan-out, with a shared quota schedule. And start label collection earlier, because the classifier
   is limited by how many labels it has.
10. **How long did it take, and how did you plan it?** Answer from your own experience. The phases
    are in the git history (rebuild, live data, tour, deployment).

### 6.2 Architecture and design
11. **Draw the architecture.** Section 3.
12. **Why one process rather than microservices?** One deployable, no network hops, simple ops. The
    load is tiny: 10 Radar calls every 15 minutes and about one event a second.
13. **What does the Intelligence class do?** It is the single owner of upstream state and source
    health. Routes, the API and the WebSocket all read from it, so there is one source of truth.
14. **Why push over WebSocket instead of polling REST?** Events arrive about once a second. Push
    avoids a request every second per client and makes arcs appear instantly.
15. **What is in the snapshot, and why send one?** Status, spikes, vectors, targets, corridors,
    threats and the last 50 events. A new client renders fully at once instead of waiting for
    deltas.
16. **Why is MongoDB optional?** The map must work without it. It only adds restart continuity: the
    event buffer and the series baseline.
17. **Why a 3-day TTL?** About 90,000 events a day fits a free Atlas cluster, and nothing needs older
    replayed events.
18. **How does the system degrade when a source fails?** Each Radar part fails on its own. The state
    goes `partial`, `stale` or `error`, the last good data stays, and the UI shows the state. With
    no keys, it runs in labelled demo mode.
19. **How is configuration handled?** `loadConfig` validates every variable at startup (integer
    ranges, an https webhook, a minimum token length) and exits with a message that never repeats
    a secret value.
20. **Why are error messages kept free of URLs?** They reach clients through `/health`. A URL can
    contain a webhook secret or a token.

### 6.3 Node.js and backend
21. **How does `poll()` work?** The task returns its own next delay, which allows adaptive back-off.
    Errors are caught and retried after a minute. Delays are clamped to 2³¹−1 ms, because
    `setTimeout` fires immediately above that.
22. **Why `Promise.allSettled` and not `Promise.all`?** `all` rejects as soon as one fails. With
    `allSettled`, nine good Radar parts still update when one breaks.
23. **How do you shut down gracefully?** On SIGINT or SIGTERM: stop the generator and pollers,
    terminate sockets, close the server and `closeAllConnections()`, and disconnect MongoDB. If
    that takes over 10 s, force-exit with a timer that doesn't keep the process alive (`unref()`).
24. **Why `unref()` on the heartbeat interval?** So the timer alone can't keep the process alive, for
    example in tests.
25. **How are file writes made safe?** Write to `.tmp`, then `rename`, which is atomic on the same
    filesystem, so a crash never leaves half-written JSON.
26. **What happens if MongoDB goes down while running?** Saves are skipped when the connection isn't
    ready, failures are logged once, and connection retries happen every 30 s. The map keeps
    working.
27. **Why do the models load only after the connection?** So index builds never run against a closed
    connection.
28. **What is `trust proxy` and why does it matter?** Behind a proxy, every request's socket IP is the
    proxy's. Without the right hop count, rate limits would hit the proxy (blocking everyone), or a
    client could spoof its IP through `X-Forwarded-For`.
29. **Why is the client IP read from the right of X-Forwarded-For?** Clients control the left side.
    Only the entries added by your own trusted proxies, on the right, can be believed.
30. **Why Express 5?** It is the current major version, with native async error handling. Each
    route here is small and synchronous anyway.
31. **How does the CSV export stay safe?** It uses `csv-writer` for proper quoting, and the fields are
    server-generated values, not user input.
32. **How is `limit` validated?** With a regex for 1 to 4 digits, then a 1 to 1000 range check. Anything
    else is a 400 with a clear message.

### 6.4 External APIs, quotas and data engineering
33. **How do you stay inside AbuseIPDB's 5 calls a day across restarts?** The next allowed time is
    saved to disk before calling. A restart reads it and waits.
34. **Why reserve the slot *before* the call?** If the process dies mid-request, the call may already
    have counted. Reserving first means a crash loop can't use up the quota.
35. **How are retries chosen?** By failure type. No HTTP status means no quota was spent, so retry
    in 15 minutes. A 401 or 403 means the key was rejected and no quota was spent, so retry in
    1 minute. Anything else waits at least 6 hours, or `Retry-After`.
36. **How do you protect against API schema changes?** Strict parsers check the envelope and fields,
    and drop rows that don't fit. An unexpected envelope throws a named UpstreamError, which shows
    in `/health`.
37. **Why the `mitigationProduct=DDOS` filter?** Without it, Radar's layer 7 numbers include WAF and
    bot-management blocks, which would mislabel non-DDoS traffic.
38. **Why is a layer 3 origin a data-centre country?** In network-layer attacks the source IPs can be
    spoofed, so Radar reports where Cloudflare received the traffic.
39. **What is the difference between layer 3/4 and layer 7 attacks?** Network and transport floods
    (SYN, UDP, reflection and amplification) exhaust bandwidth or connection state. Application floods
    (HTTP request floods) exhaust the server's application resources and look like real requests.
40. **How do week-over-week vectors work?** Radar's `7d` and `7dcontrol` ranges return this week and
    the previous week. The change in share is computed per vector, and the biggest movers are shown.
41. **How does offline geolocation work?** DB-IP Lite MaxMind-format databases are read with
    `maxmind`. DB-IP stores 0,0 for addresses it can't place. Those count as imprecise and fall back
    to the country's centre.
42. **What happens without the geo database?** IPs are placed at their country's point, and the
    classifier switches off, because it needs ASN features.

### 6.5 Real-time and WebSocket
43. **How is the WebSocket secured?**
    - An Origin check, because CORS doesn't apply to WebSockets (cross-site WebSocket hijacking).
    - At most 500 clients, 20 per IP, and client messages capped at 1 KB.
    - A heartbeat, and backpressure termination.
44. **What is backpressure here?** If a client reads slower than events arrive, `bufferedAmount`
    grows. Past 1 MB the socket is terminated, so one slow client can't grow server memory without
    limit.
45. **Why a ping/pong heartbeat?** Half-open TCP connections, such as a laptop that went to sleep or
    a NAT that dropped the mapping, never send a close. Without pings they would count toward the
    limits forever.
46. **How does the client reconnect?** Exponential backoff from 1 s to a 30 s cap, multiplied by a
    random 0.5–1.0 factor (jitter), so all tabs don't reconnect at the same instant after a deploy
    (the thundering-herd problem).
47. **Why is the first connect deferred with `setTimeout(0)`?** React StrictMode mounts, unmounts and
    remounts in development. Deferring means the throwaway mount never opens a socket.
48. **How would you scale to 100,000 viewers?** Several stateless instances behind a load balancer,
    a pub/sub fan-out (Redis or NATS), and a single ingest worker that owns the quota schedule. Batch
    events per tick, or move to SSE or a CDN-friendly stream. Rate limits move to Redis.
49. **WebSocket or SSE?** Traffic here is server to client only, so SSE would work and is simpler
    behind proxies. WebSocket was chosen for one bidirectional-capable channel and the mature `ws`
    library. Either is defensible.
50. **How do you test the WebSocket?** Integration tests start the real server on a random port and
    check: snapshot then events, a foreign Origin refused, the per-IP cap freed on close, and an
    oversized message not crashing the server.

### 6.6 Statistics and spike detection
51. **Explain your spike detector.** A robust z-score on log values against a 24-hour median and MAD,
    with hysteresis to enter and exit. Details in 4.4.
52. **Why median and MAD instead of mean and standard deviation?** Robustness. The spike itself, and
    past bursts, inflate the mean and standard deviation and hide the spike. The median and MAD have
    a 50% breakdown point.
53. **What is the 1.4826 constant?** It makes MAD a consistent estimator of the standard deviation
    for normal data, so z-scores mean the same thing.
54. **Why take logs?** Multiplicative noise makes raw traffic right-skewed. Logs make it roughly
    symmetric, so ordinary bursts stop looking extreme, and a threshold means a relative change.
55. **What is hysteresis and why use it?** Different thresholds to enter (3.5) and exit (2). Without
    it, a noisy plateau around one threshold flips on and off and creates many spikes.
56. **Why require 2 consecutive points?** One noisy point shouldn't page anyone. The z ≥ 6 rule still
    catches a single extreme jump at once.
57. **Why keep spike points out of the baseline?** Otherwise a long spike raises its own baseline and
    "ends" itself.
58. **What does the 0.05 scale floor do?** A flat series has MAD 0, which would make any wobble an
    infinite z. On the log scale, 0.05 is about a 5% change.
59. **What happens on missing data?** A gap longer than 3 normal intervals closes any open spike and
    clears pending points. Gaps are never filled in.
60. **How did you evaluate it with no labelled real spikes?** A simulation harness: 300 series per
    noise model (gaussian, daily cycle, log-normal), with injected surges. I measured the
    false-alarm rate and the recall at 3× for 2 hours and 2× for 90 minutes. Weaknesses are reported
    (10% recall for 2× surges under skewed noise).
61. **What are its limits?** Thresholds tuned on simulation; a permanent level shift stays a spike
    until retention drops its old baseline; Radar lags by about 15 minutes, so it isn't instant.
62. **Why not Prophet, an ARIMA model or an isolation forest?** There are only 3 days of 15-minute
    data, a dependency-free Node runtime, and a need to explain alerts. A robust z-score is
    transparent and good enough. With weeks of history, seasonal decomposition (STL plus residual
    scoring) would be next.
63. **How do you avoid alert fatigue?** One alert per spike, a 30-minute cooldown, persisted dedupe,
    and alerts only on start.

### 6.7 The IP classifier (ML)
64. **What does it predict?** Whether a blacklisted IP will have an AbuseIPDB DDoS report
    (category 4).
65. **Why is a model needed at all?** Labels cost 1 API call each (1,000 a day) and the blacklist has
    up to 10,000 IPs. The model scores the rest from free metadata.
66. **What are the features?** IP version, hosting or ISP keywords in the AS name, `log1p` of the
    report age, missing ASN, top-30 countries and top-50 ASNs one-hot (each with at least 5 rows).
67. **Why aren't report categories used as features?** They *are* the label. Using them is
    leakage, and the model would look perfect.
68. **Why split by network rather than by row?** IPs in the same `/24` share an owner and behaviour.
    A random split puts neighbours in both train and test and inflates the score.
69. **Why use a hash for the split?** It is deterministic and stable as data grows: an IP never
    changes split, and no split file needs to be stored.
70. **Why logistic regression?** Small data (hundreds to a few thousand labels), so a simple model
    generalises better. It also gives exact per-feature explanations, has no dependencies, and is
    easy to inspect.
71. **How is class imbalance handled?** Class weights of `n / (2·n_class)` in the loss, so each class
    contributes equally.
72. **Why standardize?** Gradient descent converges better, L2 regularisation treats features fairly,
    and contributions become comparable.
73. **Why L2?** Many sparse one-hot features on little data. L2 shrinks the noisy ASN and country
    weights.
74. **How was the threshold chosen?** By maximising F0.5 on validation, because a false "DoS source"
    flag costs more than a miss. Test data is never used to choose anything.
75. **Why average precision instead of accuracy or ROC-AUC?** With imbalance, accuracy rewards
    "always no". AP focuses on how well the positive class is ranked, and its random baseline is the
    positive rate, which makes the 1.2× guardrail meaningful.
76. **Why handle ties in AP?** With tied scores, the input order would otherwise decide the result.
    Grouping ties makes AP order-independent.
77. **What are the guardrails?** At least 500 rows and minimum counts per class per split. The model
    is saved only if AP is at least 1.2× the base rate. A 30-day staleness state. It switches off
    without the ASN database. The file is shape-checked when loaded.
78. **What was the result?** AP 0.387 against 0.336 base rate, which is 1.15×, below the 1.2× bar,
    so it was **not shipped**. Collection continues. If it stays below the bar at 2,000 to 3,000
    labels, the conclusion is that the free metadata doesn't predict DDoS reports, and that is a
    valid finding.
79. **Isn't a failed model a bad look?** No. Shipping a model that's barely better than chance would
    be worse. The guardrail working is the point, and I can show the numbers.
80. **How is a prediction explained?** Contribution = weight × standardized value. They sum exactly
    to the logit, so the top 3 plus "other" reproduce the score, and a test checks the arithmetic.
81. **What does "not calibrated" mean here?** Class weighting shifts the probabilities, so a score
    ranks IPs but isn't a true probability. The docs say so.
82. **What are the biases in the labels?** Crowd-sourced reports. A missing DDoS report doesn't mean
    an IP is innocent (label noise and under-reporting). The blacklist itself is skewed toward
    networks that get reported often.
83. **How would you improve it?** More labels; ASN reputation features such as reports per ASN,
    built only from training data; gradient-boosted trees once there is enough data; probability
    calibration (Platt or isotonic) on validation.

### 6.8 The flow detector on CIC-DDoS2019 (in progress)
84. **What is CIC-DDoS2019?** A labelled dataset from the Canadian Institute for Cybersecurity.
    CICFlowMeter flow features (about 80) from two capture days of reflection and exploitation
    DDoS attacks plus benign traffic.
85. **Why not a random train/test split?** Flows from the same attack are near-duplicates. A random
    split puts them on both sides and gives scores close to 100% that don't generalise. Training on
    one day and testing on the other is the honest test.
86. **Which columns leak, and why drop them?** Flow ID, source and destination IP, source port,
    timestamp, SimillarHTTP, and the row index. They identify lab hosts or sessions, so a model would
    learn "which attacker machine" instead of "what an attack looks like".
87. **How do you handle `inf` and NaN?** Rate features divide by flow duration, and a 0 µs flow gives
    `inf`. They become NaN, the rows are dropped, and the drops are counted per label so a skewed
    drop is visible.
88. **How do you handle the imbalance?** Attacks outnumber benign by orders of magnitude. All benign
    rows are kept, and attacks are capped per file and label, so one huge attack file can't dominate.
89. **Doesn't sampling change the metrics?** Yes. Precision and PR-AUC depend on prevalence, so the
    test prevalence is recorded next to them. Per-attack recall and the benign false-positive rate
    don't depend on prevalence, so they are reported too.
90. **How does the sampler work?** Each row gets a seeded random priority, and the lowest N per key
    are kept. That is an exact uniform sample without replacement, whatever the chunking, which the
    tests check.
91. **Why stream from the zip files?** The extracted data takes tens of GB, and the machine has
    about 6 GB free. Pandas reads the zip members in chunks.
92. **What is the rules baseline?** The original hand-written scorer: 60% packet-rate score, plus
    bonuses for amplification and high-risk ports, UDP flood and SYN flood. Offline it has no
    AbuseIPDB part, because lab IPs are private, so its maximum is 0.8. It's compared on the same
    test flows.
93. **Why LightGBM?** Strong on tabular data, fast on a CPU, handles skewed features without scaling,
    and exports to ONNX.
94. **Why ONNX in Node rather than a Python service?** It keeps one Node service and one deployable,
    with no network hop. The runtime is the same one Python uses, so parity can be tested.
95. **How do you guarantee training and serving give the same results?** The feature order and
    transforms are stored in a preprocessing spec, and a test checks that Node matches Python on 200
    fixed rows within 1e-5.
96. **What if the test F1 is above 0.99?** Treat it as a warning sign:
    - Check exact duplicates across days.
    - Train a model on only the destination port and protocol to see how much they explain alone.
    - Check the `Inbound` column for lab-layout leakage.
    - Write the findings down before quoting anything.
97. **What is an "unseen attack" result?** An attack type present only on the test day (likely
    PortMap). Its recall shows whether the model generalises beyond attacks it was trained on.
98. **How is the threshold chosen?** On a time-ordered validation hold-out within the training day.
    It's frozen before the test day is scored.
99. **What results do you have?** None yet. It hasn't been run on the real data, and no number will be
    quoted until `ml/results/metrics.json` exists.

### 6.9 Security
100. **What is the threat model?** A public read-only dashboard. The risks are scraping or abusing
     the APIs, reconstructing the blacklist, leaking secrets, SSRF through the webhook, resource
     exhaustion through WebSockets, and XSS.
101. **How are secrets handled?** Environment variables only, `.env` git-ignored, error messages and
     logs never echo them, and a least-privilege Radar token.
102. **What is SSRF and how is it limited here?** It's when an attacker makes the server request
     internal addresses. The webhook URL comes only from the environment, must be `https`, and
     literal private hosts are refused. Redirects are blocked, with a 5 s timeout. The remaining
     gap (a DNS name that resolves to a private address) is documented.
103. **Why compare the metrics token in constant time?** A normal string comparison stops at the
     first wrong character, so response timing can leak the token one character at a time.
104. **Why rate limit `/lookup` more tightly?** It's the only endpoint that takes an address from the
     caller, so it is the one an attacker would use to probe.
105. **What does Helmet give you?** CSP, HSTS-ready headers, `X-Content-Type-Options`, frame
     protection and more. `upgrade-insecure-requests` is disabled, because it breaks plain-http
     localhost in Safari.
106. **How do you prevent XSS?** React escapes output, there's a strict CSP with no third-party font
     downloads, and no `dangerouslySetInnerHTML` with server data.
107. **Was anything leaked in the repo?** Be honest. Values that looked like real keys were once
     committed in `.env.example`. They were removed from the working tree. The correct fix is to
     revoke and rotate the keys. Rewriting history alone doesn't help once a repo is public.
108. **How is the supply chain protected?** Lockfiles, `npm ci`, `npm audit` in CI, GitHub Actions
     pinned by commit SHA, `persist-credentials: false`, and few dependencies.

### 6.10 Frontend, Three.js and performance
109. **How are arcs drawn?** As great-circle curves between lat/lon points turned into 3D
     coordinates, rendered as tubes, with a wider invisible tube for picking. A domestic attack has
     no path, so it is drawn as a pulse.
110. **How do you avoid GPU memory leaks?** Every removed arc, dot or cloud has its geometry and
     material disposed, and the scene's `dispose()` frees the renderer, controls and textures.
     Arcs are removed by index, never with a `splice` inside a `forEach`.
111. **How do you keep a wall display smooth for days?** Bounded arrays (arcs, 50 events, 1,000
     points), resources freed, the pixel ratio capped, and dot counts capped in the tour.
112. **How is hover and click done in 3D?** Raycasting against the picking meshes. The opaque core
     blocks anything behind the globe.
113. **What if WebGL isn't available?** The flat map is shown instead, and the tour falls back to a
     readable 2D page.
114. **How is state managed?** One reducer over WebSocket messages, plus small hooks for filters and
     persisted settings. No Redux, because the app doesn't need it.
115. **How do filters work without server calls?** They filter client-side, are saved in local
     storage, and can be overridden by URL parameters one setting at a time. Unknown parameters are
     ignored.
116. **How was performance measured?** Frame rate in each tour scene on an Apple M1 at 1440×900, and
     bundle size. Budget: at most 2,000 dots (800 on a phone) and a pixel ratio of at most 1.5.

### 6.11 Accessibility and UX
117. **How is it accessible?**
     - Information never relies on colour alone (icon plus word for severity, rings against discs).
     - WCAG AA contrast and 44 px targets.
     - Keyboard control of the globe, a skip link and an accessible combobox.
     - Focus is managed, reduced motion is respected, and screen readers aren't sent ticking
       timers.
     - Everything on the map is also in a list.
     - An axe audit runs in CI.
118. **Why mirror the map in lists?** A canvas is invisible to screen readers and hard to use without
     a pointer. The lists make every arc and dot reachable.
119. **How do you enforce the design system?** `tokens.css` is the only place a colour is defined,
     and a test fails if a stylesheet uses a raw colour. Contrast and colour-blind separation are
     measured.
120. **What is kiosk mode?** `?kiosk=1` gives larger numbers, auto-rotation, a cursor that hides when
     idle and no controls. Escape leaves it. It's built for wall displays.

### 6.12 Testing
121. **What is your testing strategy?** Unit tests for the pure logic (parsers, spikes, metrics, the
     classifier, IP maths), integration tests on the real HTTP and WebSocket server with mocked
     upstreams, and e2e in a real browser, including accessibility.
122. **How do you mock external APIs?** An injected `fetch` that returns the shapes from each API's
     published documentation. No real network in tests.
123. **How do you test time-dependent code?** `now` is injected (Intelligence, Notifier,
     refreshBlacklist), so tests can step time forward.
124. **How do you test the spike detector?** Synthetic series with known surges, gaps and flat lines,
     plus the simulation harness for rates.
125. **What does e2e cover?**
     - The page loads, the WebSocket connects and the globe isn't blank.
     - Pause, filters and links, the keyboard, 320 px, the phone menu and sheet, and kiosk mode.
     - Reduced motion, the no-WebGL fallback, and every tour scene, both in demo and against a
       faked live server.
     - The axe audit.
126. **How did you fix flaky e2e tests?** Answer from your own experience. Tour step-bar and accessibility
     flakiness was fixed during the tour work. Explain the cause you found, usually waiting on
     animation or state instead of on fixed timeouts.

### 6.13 DevOps and deployment
127. **Describe the Docker image.** A multi-stage build: Node 24 Alpine builds the frontend, then a
     production-only `npm ci` for the backend. It runs as the non-root `node` user, has a
     HEALTHCHECK on `/health`, and can bake in the geo databases with `GEO=1`.
128. **Why is `/health` always 200 even when a source fails?** It's a liveness check: restarting
     won't fix Cloudflare being down. Data health is in the body (`mode`, `radar.state`,
     `abuse.state`), and you alert on that.
129. **What is in CI?** Backend tests on Node 22 and 24, frontend lint, tests and build, e2e in
     Chromium, and `npm audit`.
130. **Fly.io or Render?** Fly is always on and billed by usage. Render's free plan sleeps after 15
     minutes, so the blacklist is downloaded again after each wake and spike history starts over.
     Fine for a demo link.
131. **How do you monitor it?** Prometheus `/metrics`: last success time per source, source state,
     active spikes, clients, events replayed, uptime and memory. Alert on stale data.
132. **Why write the Prometheus format by hand?** It's a few lines of text and saves a dependency.

### 6.14 System design and scaling
133. **What breaks first under load?** WebSocket fan-out from one process (CPU spent on JSON
     encoding and sends), then memory per socket. The upstream load stays fixed: it doesn't depend
     on the number of viewers.
134. **How would you run several instances?** Split ingest (one leader that owns the quota
     schedule) from serving (stateless fan-out nodes), with Redis pub/sub for events and state,
     Redis rate limits, and shared storage for the cache files.
135. **Why can't it scale out today?** The ring buffer, rate-limit counters and quota schedule are
     per process and on local disk. The README says so.
136. **How would you cut the bandwidth per client?** Batch events per tick, send short field names
     or binary encoding, enable `permessage-deflate`, and send only what changed in `state`.
137. **How would you store a year of data?** A time-series database (TimescaleDB or ClickHouse) for
     series and aggregates, with downsampling. Raw replay events don't need to be kept.

### 6.15 DDoS domain knowledge
138. **What is an amplification or reflection attack?** The attacker spoofs the victim's IP and sends
     small requests to open servers (DNS, NTP, memcached, SSDP, CLDAP), which send much larger
     replies to the victim.
139. **What is a SYN flood?** Many TCP SYNs that are never completed fill the server's half-open
     connection table. SYN cookies are the classic defence.
140. **Why can a layer 3 source IP be spoofed but a layer 7 one usually can't?** UDP and raw packets
     don't need a handshake. HTTP needs a completed TCP handshake, so the source IP is real, though
     it may be a botnet node or a proxy.
141. **How are DDoS attacks mitigated?** Anycast scrubbing (Cloudflare and similar), rate limiting,
     SYN cookies, BCP38 ingress filtering against spoofing, and challenges for layer 7.
142. **What is the difference between DoS and DDoS?** A DoS comes from one source. A DDoS comes from
     many, usually a botnet, so it can't be blocked by a single IP.
143. **Why might AbuseIPDB "DDoS" reports be unreliable?** Victims of reflection attacks report the
     reflectors, which are innocent misconfigured servers, not the attacker.

### 6.16 Ethics, licensing and honesty
144. **Are there licensing constraints?** Radar data is CC BY-NC 4.0 (non-commercial use) and DB-IP
     Lite is CC BY 4.0 (attribution). Check AbuseIPDB's terms. The credits section covers this.
145. **Could the map harm anyone?** It could if it published exact abusive IPs as a "hit list", or let
     people probe the blacklist. That is why the data is masked to `/24` or `/48`, membership is
     answered per network, and the map has a 1,000-point cap with half at most flagged.
146. **How do you make sure you never overstate results?** A model is saved only when it beats the
     guardrail, numbers are quoted from generated files, negative results are reported, and
     simulated data is labelled in the UI.

### 6.17 Curveballs
147. **If Cloudflare Radar shut down tomorrow?** The map would drop to its stale state and then show
     an error. The source layer is one client class, so another feed could replace it, and demo
     mode still works.
148. **Your classifier failed. Why keep it in the project?** It shows sound ML practice: a leak-free
     split, a threshold chosen on validation, a baseline-relative metric, and a guardrail that
     stopped a weak model. The infrastructure is ready for when labels are enough.
149. **How do you know the spike detector works on real traffic?** I don't, fully. It is validated on
     simulation, and I say so. Next I would collect real spikes from Radar's history and measure the
     alert precision against Cloudflare's published incident reports.
150. **What would you add with another month?**
     - Finish the flow detector and its Model vs Rules comparison.
     - Seasonal baselines for spikes.
     - Horizontal scaling with Redis.
     - Probability calibration for the classifier.
151. **Explain one bug you found and fixed.** Pick a real one from `git log` and explain its cause.
     Good candidates: the tour's intermittent e2e and accessibility failures. Or the design traps the
     code comments document: `setTimeout` firing immediately for delays above 2³¹−1 ms; DB-IP's 0,0
     for "unknown"; AP being inflated by tie order; StrictMode's throwaway mount opening a socket.
152. **Why should we believe your numbers?** Every number traces to a script or a test, guardrails
     refuse weak results, and the limits are written next to the results.
