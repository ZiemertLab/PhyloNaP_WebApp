#!/usr/bin/env python3
"""Index of MITE entries in PhyloNaP datasets: which tree, and which tip, holds each MITE ID.

MITE (Minimum Information about a Tailoring Enzyme) IDs are read from the MITE column of
every dataset's annotation table. The result is written to <db-dir>/mite_index.tsv with
one row per (MITE ID, dataset, tip):

    mite_id  dataset_id  leaf_id  source  n_proteins  primary

`primary` is 1 for the one dataset a MITE ID opens by default (/embed/mite/<MITE_ID>):
curated datasets before automatic ones, then the smallest tree, then the lowest dataset ID.
The web app reads the file on first use; restart it after rebuilding the index.

Usage:
    python scripts/build_mite_index.py --db-dir /path/to/PhyloNaP_database

Only the Python standard library is needed.
"""

import argparse
import csv
import os
import re
import sqlite3
import sys

MITE_RE = re.compile(r'MITE\d{7}')
COLUMN_NAMES = {'mite', 'miteid'}
FIELDS = ['mite_id', 'dataset_id', 'leaf_id', 'source', 'n_proteins', 'primary']


def mite_column(header):
    for name in header:
        if re.sub(r'[^a-z0-9]', '', name.lower()) in COLUMN_NAMES:
            return name
    return None


def read_dataset(path):
    """[(mite_id, leaf_id)] of one annotation table."""
    found = []
    with open(path, newline='') as handle:
        reader = csv.DictReader(handle, delimiter='\t')
        column = mite_column(reader.fieldnames or [])
        if not column:
            return found
        id_column = 'ID' if 'ID' in reader.fieldnames else reader.fieldnames[0]
        for row in reader:
            for mite_id in MITE_RE.findall(row.get(column) or ''):
                found.append((mite_id, row[id_column]))
    return found


def primary_order(row):
    return (0 if row['source'] == 'curated' else 1, row['n_proteins'] or 10 ** 9, row['dataset_id'])


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--db-dir', required=True, help='the PhyloNaP_database folder (holds phylonap.db)')
    parser.add_argument('--out', help='output file (default: <db-dir>/mite_index.tsv)')
    args = parser.parse_args()

    connection = sqlite3.connect(os.path.join(args.db_dir, 'phylonap.db'))
    connection.row_factory = sqlite3.Row
    rows = []
    datasets = connection.execute('select dataset_id, source, metadata, N_proteins from datasets order by dataset_id').fetchall()
    for i, dataset in enumerate(datasets):
        if i and i % 5000 == 0:
            print('%d / %d datasets read' % (i, len(datasets)), file=sys.stderr)
        if not dataset['metadata']:
            continue
        path = os.path.join(args.db_dir, dataset['metadata'])
        try:
            found = read_dataset(path)
        except (OSError, csv.Error, UnicodeDecodeError) as error:
            print('%s: skipped (%s)' % (dataset['dataset_id'], error), file=sys.stderr)
            continue
        for mite_id, leaf_id in sorted(set(found)):
            rows.append({'mite_id': mite_id, 'dataset_id': dataset['dataset_id'], 'leaf_id': leaf_id,
                         'source': dataset['source'] or '', 'n_proteins': dataset['N_proteins'], 'primary': 0})

    by_mite = {}
    for row in rows:
        by_mite.setdefault(row['mite_id'], []).append(row)
    for entries in by_mite.values():
        min(entries, key=primary_order)['primary'] = 1

    out = args.out or os.path.join(args.db_dir, 'mite_index.tsv')
    rows.sort(key=lambda r: (r['mite_id'], -r['primary'], primary_order(r), r['leaf_id']))
    with open(out, 'w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, delimiter='\t', lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)

    trees = {r['dataset_id'] for r in rows}
    multi = sorted((len({r['dataset_id'] for r in e}), m) for m, e in by_mite.items())
    print('%d MITE IDs in %d datasets -> %s' % (len(by_mite), len(trees), out), file=sys.stderr)
    for count, mite_id in reversed(multi[-5:]):
        if count > 1:
            print('  %s is in %d datasets' % (mite_id, count), file=sys.stderr)


if __name__ == '__main__':
    main()
