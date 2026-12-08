#!/usr/bin/env python3
"""Catalytic sites from M-CSA for PhyloNaP datasets.

For every sequence of a dataset whose UniProt ID is described in M-CSA
(Mechanism and Catalytic Site Atlas, https://www.ebi.ac.uk/thornton-srv/m-csa/),
the curated catalytic residues are placed on the dataset alignment. The result is
written next to the dataset files as <dataset_id>_catalytic.json. The file is small:
it holds only the reference proteins, and for every catalytic position its M-CSA
description, the residue number in the full reference sequence (stable, so positions
can be placed again on a recomputed alignment) and the column in the current trimmed
alignment. The web app reads the amino acid of every other sequence at that column
from the alignment file itself.

Usage:
    python scripts/build_catalytic_sites.py --db-dir /path/to/PhyloNaP_database PT038484 [more ids]
    python scripts/build_catalytic_sites.py --db-dir /path/to/PhyloNaP_database --all
    python scripts/build_catalytic_sites.py --db-dir /path/to/PhyloNaP_database --from T000011 T000012

--from places the sites of another dataset's catalytic-site file (any source) on the
given datasets, using the residue numbers in the full reference sequences. Use it when
the reference proteins are in another dataset too, or after an alignment was recomputed
(give the same dataset as source and target).

A file filled in by hand from scripts/catalytic_template/ has no alignment columns yet:
save it as <dataset folder>/<ID>_catalytic.json and run --from <ID> <ID> to add them.
Fields whose name starts with "_" (the template's help texts) are dropped.

Only the Python standard library is needed. All M-CSA residues and entries are
downloaded once per run and matched to the datasets locally. A catalytic-site file
from another source (anything but "source": "M-CSA") is never overwritten.
"""

import argparse
import csv
import datetime
import difflib
import json
import os
import sqlite3
import sys
import urllib.parse
import urllib.request

API = 'https://www.ebi.ac.uk/thornton-srv/m-csa/api/'
THREE_TO_ONE = {
    'Ala': 'A', 'Arg': 'R', 'Asn': 'N', 'Asp': 'D', 'Cys': 'C', 'Gln': 'Q', 'Glu': 'E', 'Gly': 'G',
    'His': 'H', 'Ile': 'I', 'Leu': 'L', 'Lys': 'K', 'Met': 'M', 'Phe': 'F', 'Pro': 'P', 'Ser': 'S',
    'Thr': 'T', 'Trp': 'W', 'Tyr': 'Y', 'Val': 'V', 'Sec': 'U', 'Pyl': 'O',
}
EMPTY = {'', 'nan', 'none', '-'}


def read_fasta(path):
    seqs, name = {}, None
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if line.startswith('>'):
                name = line[1:].split()[0]
                seqs[name] = []
            elif name is not None:
                seqs[name].append(line)
    return {k: ''.join(v) for k, v in seqs.items()}


def api_get(view):
    query = urllib.parse.urlencode({'format': 'json'})
    request = urllib.request.Request(API + view + '/?' + query, headers={'User-Agent': 'phylonap-build'})
    with urllib.request.urlopen(request, timeout=120) as response:
        data = json.load(response)
    results = data['results'] if isinstance(data, dict) else data
    while isinstance(data, dict) and data.get('next'):
        with urllib.request.urlopen(urllib.request.Request(data['next'], headers={'User-Agent': 'phylonap-build'}), timeout=120) as response:
            data = json.load(response)
        results.extend(data['results'])
    return results


def position_to_column(full, row):
    """Alignment column (0-based) of every residue (1-based) of the full sequence.

    The stored alignments are trimmed, so a row is the full sequence with some residues
    removed. The two are matched first; residues that were trimmed away get no column.
    """
    columns = [i for i, ch in enumerate(row) if ch not in '-.']
    ungapped = ''.join(row[i] for i in columns).upper()
    matcher = difflib.SequenceMatcher(None, full.upper(), ungapped, autojunk=False)
    mapping = {}
    for a, b, size in matcher.get_matching_blocks():
        for k in range(size):
            mapping[a + k + 1] = columns[b + k]
    return mapping


class Mcsa:
    """All M-CSA residues (by UniProt ID) and entries (by M-CSA ID), downloaded once."""

    def __init__(self):
        self.residues = {}
        for residue in api_get('residues'):
            for uniprot in {seq.get('uniprot_id') for seq in residue.get('residue_sequences') or []}:
                if uniprot:
                    self.residues.setdefault(uniprot, []).append(residue)
        self.entries = {e['mcsa_id']: e for e in api_get('entries')}

    def residues_for(self, uniprot_ids):
        seen, out = set(), []
        for uniprot in uniprot_ids:
            for residue in self.residues.get(uniprot, []):
                if id(residue) not in seen:
                    seen.add(id(residue))
                    out.append(residue)
        return out


def build(dataset, db_dir, mcsa):
    """Returns the catalytic-site record of one dataset, or None when M-CSA has nothing for it."""
    folder = os.path.join(db_dir, os.path.dirname(dataset['alignment']))
    with open(os.path.join(db_dir, dataset['metadata']), newline='') as handle:
        rows = list(csv.DictReader(handle, delimiter='\t'))
    tip_of = {}
    for row in rows:
        uniprot = (row.get('Uniprot_ID') or '').strip()
        if uniprot.lower() not in EMPTY:
            tip_of.setdefault(uniprot, row['ID'])
    if not tip_of:
        return None

    residues = mcsa.residues_for(sorted(tip_of))
    if not residues:
        return None
    alignment = read_fasta(os.path.join(db_dir, dataset['alignment']))
    full = read_fasta(os.path.join(db_dir, dataset['sequences']))

    # every curated residue of a protein of this dataset, placed on the alignment
    placed, skipped, maps = [], [], {}
    for residue in residues:
        for seq in residue.get('residue_sequences') or []:
            uniprot, tip = seq.get('uniprot_id'), tip_of.get(seq.get('uniprot_id'))
            if not tip or seq.get('resid') is None or tip not in alignment or tip not in full:
                continue
            name = '%s%d' % (seq['code'], seq['resid'])
            item = {
                'uniprot': uniprot, 'tip': tip, 'residue': name, 'code': seq['code'], 'resid': seq['resid'],
                'mcsa_id': residue['mcsa_id'],
                'roles': residue.get('roles_summary') or '', 'note': residue.get('main_annotation') or '',
                'location': residue.get('function_location_abv') or '',
            }
            sequence = full[tip]
            letter = THREE_TO_ONE.get(seq['code'])
            if seq['resid'] > len(sequence) or (letter and sequence[seq['resid'] - 1].upper() != letter):
                skipped.append(dict(item, reason='the stored sequence has a different residue at this position'))
                continue
            if tip not in maps:
                maps[tip] = position_to_column(sequence, alignment[tip])
            column = maps[tip].get(seq['resid'])
            if column is None:
                skipped.append(dict(item, reason='this position was trimmed from the alignment'))
                continue
            placed.append(dict(item, column=column))
    if not placed:
        return None

    # reference proteins, the one with the most placed residues first
    count = {}
    for item in placed:
        count[item['uniprot']] = count.get(item['uniprot'], 0) + 1
    order = sorted(count, key=lambda u: (-count[u], u))

    # residues of different reference proteins that fall on the same alignment column are one site
    by_column = {}
    for item in placed:
        by_column.setdefault(item['column'], []).append(item)
    sites, used = [], set()
    for column in sorted(by_column):
        evidence = sorted(by_column[column], key=lambda e: order.index(e['uniprot']))
        # a position is named by the residues M-CSA reports there, each in its own protein's numbering
        reported = []
        for e in evidence:
            if e['residue'] not in reported:
                reported.append(e['residue'])
        name = '/'.join(reported)
        if name in used:
            name += ' (%s)' % evidence[0]['uniprot']
        used.add(name)
        sites.append({
            'name': name,
            'column': column + 1,  # 1-based column of the alignment file named in the record
            'catalytic': sorted({e['code'] for e in evidence}),
            # resid: residue number in the full reference sequence (UniProt numbering)
            'evidence': [{k: e[k] for k in ('uniprot', 'tip', 'residue', 'resid', 'mcsa_id', 'roles', 'note', 'location')} for e in evidence],
        })

    entries = mcsa.entries
    references = []
    for uniprot in order:
        ids = sorted({item['mcsa_id'] for item in placed if item['uniprot'] == uniprot})
        for mcsa_id in ids:
            entry = entries.get(mcsa_id, {})
            references.append({
                'uniprot': uniprot, 'tip': tip_of[uniprot], 'mcsa_id': mcsa_id,
                'enzyme_name': entry.get('enzyme_name') or '', 'ec': entry.get('all_ecs') or [],
                'url': 'https://www.ebi.ac.uk/thornton-srv/m-csa/entry/%d/' % mcsa_id,
            })
    return {
        'source': 'M-CSA', 'source_url': 'https://www.ebi.ac.uk/thornton-srv/m-csa/',
        'retrieved': datetime.date.today().isoformat(),
        'alignment': os.path.basename(dataset['alignment']),
        'references': references,
        'sites': sites,
        'not_placed': [{k: e[k] for k in ('uniprot', 'tip', 'residue', 'resid', 'mcsa_id', 'reason')} for e in skipped],
    }


def transfer(source, source_id, dataset, db_dir):
    """Places the sites of a catalytic-site record on another dataset (or a recomputed alignment).

    Every evidence residue is looked up by its number in the full sequence of its reference
    tip, which must be in the target dataset with the same residue there. Residues of one
    position that land on different columns of the new alignment become separate positions.
    """
    alignment = read_fasta(os.path.join(db_dir, dataset['alignment']))
    full = read_fasta(os.path.join(db_dir, dataset['sequences']))
    maps, by_column, skipped = {}, {}, []
    for site in source['sites']:
        extra = {k: v for k, v in site.items() if k not in ('name', 'column', 'catalytic', 'evidence') and not k.startswith('_')}
        for e in site['evidence']:
            e = {k: v for k, v in e.items() if not k.startswith('_')}
            tip, letter = e['tip'], THREE_TO_ONE.get(e['residue'][:3])
            if tip not in alignment or tip not in full:
                skipped.append(dict(e, reason='the reference sequence is not in this dataset'))
                continue
            sequence = full[tip]
            if e['resid'] > len(sequence) or (letter and sequence[e['resid'] - 1].upper() != letter):
                skipped.append(dict(e, reason='the stored sequence has a different residue at this position'))
                continue
            if tip not in maps:
                maps[tip] = position_to_column(sequence, alignment[tip])
            column = maps[tip].get(e['resid'])
            if column is None:
                skipped.append(dict(e, reason='this position was trimmed from the alignment'))
                continue
            slot = by_column.setdefault(column, {'extra': extra, 'evidence': []})
            slot['evidence'].append(e)
    sites, used = [], set()
    for column in sorted(by_column):
        evidence = by_column[column]['evidence']
        name = '/'.join(dict.fromkeys(e['residue'] for e in evidence))
        if name in used:
            name += ' (%s)' % evidence[0]['tip']
        used.add(name)
        sites.append(dict({'name': name, 'column': column + 1, 'catalytic': sorted({e['residue'][:3] for e in evidence})},
                          **by_column[column]['extra'], evidence=evidence))
    placed_tips = {e['tip'] for site in sites for e in site['evidence']}
    record = {k: v for k, v in source.items()
              if k not in ('sites', 'not_placed', 'alignment', 'references', 'placed_from') and not k.startswith('_')}
    if source_id != dataset['dataset_id']:
        record['placed_from'] = source_id
    elif source.get('placed_from'):
        record['placed_from'] = source['placed_from']
    record.update({
        'alignment': os.path.basename(dataset['alignment']),
        'references': [{k: v for k, v in r.items() if not k.startswith('_')} for r in source['references'] if r['tip'] in placed_tips],
        'sites': sites,
        'not_placed': [{k: e.get(k) for k in ('uniprot', 'tip', 'residue', 'resid', 'mcsa_id', 'reason')} for e in skipped],
    })
    return record


def placeholders(value, where=''):
    """Fields still holding a template text such as '<YYYY-MM-DD>' (see scripts/catalytic_template/)."""
    if isinstance(value, dict):
        return [w for k, v in value.items() for w in placeholders(v, where + '.' + k if where else k)]
    if isinstance(value, list):
        return [w for i, v in enumerate(value) for w in placeholders(v, '%s[%d]' % (where, i))]
    return [where] if isinstance(value, str) and value.startswith('<') and value.endswith('>') else []


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--db-dir', required=True, help='the PhyloNaP_database folder (holds phylonap.db)')
    parser.add_argument('--all', action='store_true', help='every dataset of the database')
    parser.add_argument('--from', dest='source', metavar='DATASET_ID',
                        help="place the sites of this dataset's catalytic-site file instead of asking M-CSA")
    parser.add_argument('datasets', nargs='*', help='dataset IDs, e.g. PT038484')
    args = parser.parse_args()
    if not args.all and not args.datasets:
        parser.error('give dataset IDs or --all')

    connection = sqlite3.connect(os.path.join(args.db_dir, 'phylonap.db'))
    connection.row_factory = sqlite3.Row
    ids = [r[0] for r in connection.execute('select dataset_id from datasets order by dataset_id')] if args.all else args.datasets
    if args.source:
        source_row = connection.execute('select * from datasets where dataset_id = ?', (args.source,)).fetchone()
        if not source_row:
            parser.error(args.source + ' is not in the database')
        with open(os.path.join(args.db_dir, os.path.dirname(source_row['metadata']), args.source + '_catalytic.json')) as handle:
            source = json.load(handle)
        for dataset_id in ids:
            dataset = connection.execute('select * from datasets where dataset_id = ?', (dataset_id,)).fetchone()
            target = os.path.join(args.db_dir, os.path.dirname(dataset['metadata']), dataset_id + '_catalytic.json')
            if dataset_id != args.source and os.path.exists(target):
                with open(target) as handle:
                    if json.load(handle).get('placed_from') != args.source:
                        print(dataset_id + ': already has its own catalytic-site file; not replaced')
                        continue
            record = transfer(source, args.source, dataset, args.db_dir)
            with open(target, 'w') as handle:
                json.dump(record, handle, indent=1, ensure_ascii=False)
            print('%s: %d positions placed from %s (%d residues not placed) -> %s' % (
                dataset_id, len(record['sites']), args.source, len(record['not_placed']), target))
            for e in record['not_placed']:
                print('  not placed: %s of %s: %s' % (e.get('residue'), e.get('tip'), e.get('reason')))
            for where in placeholders(record):
                print('  still a template placeholder: ' + where)
        return
    print('downloading M-CSA residues and entries ...', file=sys.stderr)
    mcsa = Mcsa()
    written = 0
    for dataset_id in ids:
        dataset = connection.execute('select * from datasets where dataset_id = ?', (dataset_id,)).fetchone()
        if not dataset:
            print(dataset_id + ': not in the database', file=sys.stderr)
            continue
        if not dataset['alignment'] or not dataset['sequences'] or not dataset['metadata']:
            if not args.all:
                print(dataset_id + ': no alignment, sequences or metadata file in the database')
            continue
        target = os.path.join(args.db_dir, os.path.dirname(dataset['metadata']), dataset_id + '_catalytic.json')
        if os.path.exists(target):
            with open(target) as handle:
                if json.load(handle).get('source') != 'M-CSA':
                    print(dataset_id + ': keeps its catalytic sites from another source')
                    continue
        try:
            record = build(dataset, args.db_dir, mcsa)
        except (OSError, KeyError, ValueError) as error:
            print('%s: skipped (%s)' % (dataset_id, error), file=sys.stderr)
            continue
        if not record:
            if not args.all:
                print(dataset_id + ': no M-CSA protein in this dataset')
            continue
        written += 1
        with open(target, 'w') as handle:
            json.dump(record, handle, separators=(',', ':'))
        print('%s: %d positions from %d reference proteins (%d residues not placed) -> %s' % (
            dataset_id, len(record['sites']), len({r['uniprot'] for r in record['references']}), len(record['not_placed']), target))
    print('%d catalytic-site files written' % written, file=sys.stderr)


if __name__ == '__main__':
    main()
