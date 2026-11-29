# CIC-DDoS2019: data notes

Counts live in [`results/label_report.md`](results/label_report.md), which `src/prepare.py` generates.
This file explains each decision. It never repeats a number from that report by hand.

## Source
CIC-DDoS2019, Canadian Institute for Cybersecurity, University of New Brunswick. You get it through a
registration form, and it can't be redistributed, so `ml/data/` is git-ignored. The two capture days
are `01-12` (which CIC calls the training day) and `03-11` (which CIC calls the testing day).
`prepare.py` streams the CSVs straight out of the zips because the extracted files take tens of GB.

## Cleaning, in order (`src/cic.py`)
1. **Leading spaces in column names** (for example `' Label'`) are stripped.
2. **Repeated columns.** `Fwd Header Length` appears twice, and pandas reads the second one as
   `Fwd Header Length.1`. Only the first copy is kept. The report counts every cell where the
   dropped copy differs from the kept one (`repeated_column_cell_mismatches`), so this step is
   checked, not assumed.
3. **Columns that leak the label are dropped:** `Flow ID`, `Source IP`, `Destination IP`,
   `Source Port`, `SimillarHTTP` and `Unnamed: 0`. They identify a lab host, a session or a row, not
   how the traffic behaves. A model trained on them learns "which attacker machine" instead of "what
   an attack looks like". `Timestamp` stays on the rows only so the validation split can be ordered
   by time. It is never a feature.
4. **`inf` becomes NaN**, and the same goes for unparseable values. This happens in rate columns
   such as `Flow Bytes/s` and `Flow Packets/s` when a flow lasts 0 µs. Rows with any NaN are dropped,
   and the report counts drops **per label**, so a drop that hits one class harder is visible.
5. **Labels are normalised** across days, because the same attack is named differently on each day
   (`DrDoS_DNS` becomes `DNS`, and both `UDP-lag` and `UDPLag` become `UDP-lag`).

## Sampling (`Sampler` in `src/cic.py`)
Benign flows are a tiny fraction of the data, so they are scarce and **all of them are kept**. Attack
flows are sampled uniformly, without replacement, **up to a cap for each file and label** (20,000 by
default, seed 7). Each row gets a seeded random priority and the lowest ones are kept. The result is
the same however the file is split into chunks, and the unit tests check this.

**Why a cap per file and label:** without it, one huge file (TFTP, for example) would dominate the
attack class, and the model would learn mostly that attack.

**What sampling does to the metrics:** precision and PR-AUC depend on the attack/benign ratio, and
that ratio is set by the cap, not by real traffic. `metrics.json` records the test-day ratio next to
every precision figure. Recall per attack type and the false-positive rate on benign traffic don't
depend on the ratio, so they are reported as well.

## Things still to check once the real files are here
- Whether the timestamps put `03-11` before `01-12`. If they do, the split is "a different capture",
  not "a later capture".
- Which attack types appear on only one day (`only_on_test_day`, `only_on_train_day` in the report).
- `Inbound` and `Destination Port`: these may still leak through the lab layout. Phase 2 tests a
  model trained on those two columns alone.
- Constant columns, and exact duplicate rows shared between the train and test days.
