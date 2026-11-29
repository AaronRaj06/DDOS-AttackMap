"""python -m unittest discover -s tests   (run from ml/)"""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import pandas as pd

from src.cic import Sampler, attack_type, clean_columns
from src.prepare import prepare

# The real files' quirks in miniature: leading spaces, a repeated header, inf, NaN, leaky columns.
HEADER = ('Unnamed: 0,Flow ID, Source IP, Source Port, Destination IP, Destination Port, Protocol,'
          ' Timestamp, Flow Packets/s, Fwd Header Length, Fwd Header Length,SimillarHTTP, Label')


def rows(label, n, start=0, pps='10'):
    return [f'{i},id{i},172.16.0.5,{1000 + i},192.168.50.1,53,17,2018-12-01 10:00:{i % 60:02d}.0,{pps},20,20,0,{label}'
            for i in range(start, start + n)]


class CleaningTest(unittest.TestCase):
    def test_columns_are_stripped_and_repeats_marked(self):
        self.assertEqual(clean_columns([' A', 'B', 'B.1', ' A']), ['A', 'B', None, None])

    def test_attack_type_is_canonical_across_days(self):
        self.assertEqual([attack_type(x) for x in ['DrDoS_DNS', 'UDP-lag', 'UDPLag', 'Syn', ' BENIGN', 'Portmap']],
                         ['DNS', 'UDP-lag', 'UDP-lag', 'SYN', 'BENIGN', 'Portmap'])

    def test_sampler_caps_per_key_and_is_seeded(self):
        frame = pd.DataFrame({'x': range(100)})
        picks = []
        for _ in range(2):
            s = Sampler(10, seed=1)
            for part in (frame[:30], frame[30:]):  # chunking must not matter
                s.add('k', part)
            picks.append(sorted(s.result()['x']))
        self.assertEqual(len(picks[0]), 10)
        self.assertEqual(picks[0], picks[1])
        self.assertEqual(len(Sampler(None, 1).result()), 0)


class PrepareTest(unittest.TestCase):
    def test_report_counts_drops_and_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp, 'raw')
            (raw / '01-12').mkdir(parents=True)
            (raw / '03-11').mkdir()
            train = [HEADER, *rows('BENIGN', 5), *rows('DrDoS_DNS', 50, 5), *rows('DrDoS_DNS', 2, 55, pps='Infinity')]
            with zipfile.ZipFile(raw / '01-12' / 'CSV-01-12.zip', 'w') as z:  # read from inside the zip
                z.writestr('01-12/DrDoS_DNS.csv', '\n'.join(train))
            Path(raw / '03-11' / 'Portmap.csv').write_text('\n'.join([HEADER, *rows('BENIGN', 3), *rows('Portmap', 4, 3, pps='')]))

            report = prepare(raw, Path(tmp, 'out'), Path(tmp, 'results'), attack_cap=20, seed=7, log=lambda *_: None)

            self.assertEqual(report['by_day'], {'01-12': {'BENIGN': 5, 'DNS': 52}, '03-11': {'BENIGN': 3, 'Portmap': 4}})
            self.assertEqual(report['sampled']['01-12'], {'BENIGN': 5, 'DNS': 20})
            self.assertEqual(report['sampled']['03-11'], {'BENIGN': 3})  # Portmap rows had a blank rate
            self.assertEqual(report['only_on_test_day'], ['Portmap'])
            self.assertEqual(report['repeated_column_cell_mismatches'], 0)
            dns = next(r for r in report['by_file'] if r['label'] == 'DNS')
            self.assertEqual((dns['dropped_nan'], dns['first_ts']), (2, '2018-12-01 10:00:05.0'))

            sample = pd.read_parquet(Path(tmp, 'out', '01-12.parquet'))
            for leaky in ['Flow ID', 'Source IP', 'Source Port', 'Destination IP', 'SimillarHTTP', 'Unnamed: 0']:
                self.assertNotIn(leaky, sample.columns)
            self.assertEqual(list(sample.columns).count('Fwd Header Length'), 1)
            self.assertIn('Timestamp', sample.columns)
            self.assertTrue(json.loads(Path(tmp, 'results', 'label_report.json').read_text()))

    def test_no_data_never_writes_a_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                prepare(Path(tmp), Path(tmp, 'out'), Path(tmp, 'results'), 20, 7, log=lambda *_: None)
            self.assertFalse(Path(tmp, 'results').exists())


if __name__ == '__main__':
    unittest.main()
