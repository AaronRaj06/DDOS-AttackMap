# ml/: flow-level DDoS detection on CIC-DDoS2019

```bash
cd ml
uv venv --python 3.12 .venv            # or: python3.12 -m venv .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m unittest discover -s tests -t .
.venv/bin/python -m src.prepare        # label report + per-day samples
```

**Data:** put the CIC-DDoS2019 `CSV-01-12.zip` in `data/raw/01-12/` and `CSV-03-11.zip` in
`data/raw/03-11/`. Don't extract them: the scripts read straight from the zips. Loose `.csv` files in
those folders also work.

**Outputs:** `results/` is committed and holds the numbers that every doc quotes. `data/` is git-ignored.
See [DATA_NOTES.md](DATA_NOTES.md) for the cleaning and sampling decisions, and
[../docs/ML_PLAN.md](../docs/ML_PLAN.md) for the overall plan.
