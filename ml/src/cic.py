"""Load and clean CIC-DDoS2019 CSVs, streaming from the zips so nothing is extracted to disk."""
import re
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

DAYS = ('01-12', '03-11')  # CIC's training day, CIC's testing day
CHUNK_ROWS = 250_000

# Identify a host, a lab session or a row, not traffic behaviour: they leak the label.
LEAKY = {'Flow ID', 'Source IP', 'Destination IP', 'Source Port', 'Timestamp', 'SimillarHTTP', 'Unnamed: 0'}
KEEP_META = ('Timestamp',)  # kept on rows for time-ordered splits, never a feature


def clean_columns(names):
    """Strip spaces; mark repeats of an earlier name (e.g. the second Fwd Header Length) as None."""
    seen, out = set(), []
    for raw in names:
        name = re.sub(r'\.\d+$', '', raw.strip())  # pandas renames a repeated header to 'X.1'
        out.append(None if name in seen else name)
        seen.add(name)
    return out


def attack_type(label):
    """'DrDoS_DNS' -> 'DNS', 'UDP-lag' / 'UDPLag' -> 'UDP-lag', 'BENIGN' -> 'BENIGN'."""
    key = re.sub(r'^DrDoS_', '', str(label).strip()).upper().replace('-', '').replace('_', '')
    return {'UDPLAG': 'UDP-lag', 'SYN': 'SYN', 'PORTMAP': 'Portmap', 'NETBIOS': 'NetBIOS',
            'WEBDDOS': 'WebDDoS'}.get(key, key)


def sources(raw_dir):
    """Yield (day, file name, open()) for each CSV, inside a zip or loose, under raw_dir/<day>/."""
    for day in DAYS:
        for path in sorted((Path(raw_dir) / day).glob('*')):
            if path.suffix.lower() == '.zip':
                with zipfile.ZipFile(path) as archive:
                    members = [m for m in archive.namelist() if m.lower().endswith('.csv')]
                for member in members:
                    yield day, Path(member).name, lambda p=path, m=member: zipfile.ZipFile(p).open(m)
            elif path.suffix.lower() == '.csv':
                yield day, path.name, lambda p=path: open(p, 'rb')


def read_chunks(opener, chunk_rows=CHUNK_ROWS):
    """Yield (chunk, repeat_mismatches): stripped names, no repeated columns, no leaky columns, inf -> NaN."""
    with opener() as handle:
        reader = pd.read_csv(handle, chunksize=chunk_rows, low_memory=False, encoding='latin-1')
        for chunk in reader:
            names = clean_columns(chunk.columns)
            # Count cells where a dropped repeat differs from the copy we keep, so dropping it is checked
            first = {n: i for i, n in reversed(list(enumerate(names))) if n is not None}
            mismatches = sum(
                int((chunk.iloc[:, i].astype(str) != chunk.iloc[:, first[re.sub(r'\.\d+$', '', raw.strip())]]
                     .astype(str)).sum())
                for i, (raw, n) in enumerate(zip(chunk.columns, names)) if n is None)
            chunk = chunk.loc[:, [n is not None for n in names]]
            chunk.columns = [n for n in names if n is not None]
            chunk = chunk.drop(columns=[c for c in chunk.columns if c in LEAKY and c not in KEEP_META])
            chunk['Label'] = chunk['Label'].map(attack_type)
            numeric = chunk.columns.difference(['Label', *KEEP_META])
            chunk[numeric] = chunk[numeric].apply(pd.to_numeric, errors='coerce').astype('float64')
            chunk[numeric] = chunk[numeric].replace([np.inf, -np.inf], np.nan)
            yield chunk, mismatches


class Sampler:
    """Uniform sample without replacement of up to `cap` rows per key, across chunks.

    Every row gets a seeded random priority and the `cap` smallest survive, which is exactly a
    uniform sample of the whole stream however it was chunked. cap=None keeps every row.
    """

    def __init__(self, cap, seed):
        self.cap, self.rng, self.kept = cap, np.random.default_rng(seed), {}

    def add(self, key, rows):
        rows = rows.assign(_priority=self.rng.random(len(rows)))
        if key in self.kept:
            rows = pd.concat([self.kept[key], rows], ignore_index=True)
        self.kept[key] = rows if self.cap is None else rows.nsmallest(self.cap, '_priority')

    def result(self):
        frames = [f.drop(columns='_priority') for f in self.kept.values()]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
