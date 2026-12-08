# app.py
import sys
import uuid
import subprocess
import queue
import threading
from datetime import datetime
import time

import re

from flask import Flask, render_template, request, redirect, url_for, Response, session, jsonify
from flask import send_from_directory
from werkzeug.utils import secure_filename
import os
import csv
import gzip
import json
import pandas as pd
import ast
from flask_socketio import SocketIO, emit
import logging
import string
import random
import re
from Bio import SeqIO
from io import StringIO
import logging

cache = {}

from logging.handlers import RotatingFileHandler

MAX_SEQUENCES = 100
# Setup logging configuration
def setup_app_logging():
    # Create logs directory if it doesn't exist
    script_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.path.join(script_dir, '..', 'logs')
    log_dir = os.path.abspath(log_dir)  # Normalize the path
    os.makedirs(log_dir, exist_ok=True)
    
    # Configure root logger
    root_logger = logging.getLogger()
    
    # Only configure if not already configured
    if not root_logger.handlers:
        # Set global log level
        root_logger.setLevel(logging.INFO)
        
        # Create rotating file handler for app logs
        file_handler = RotatingFileHandler(
            os.path.join(log_dir, 'app.log'),
            maxBytes=10*1024*1024,  # 10MB
            backupCount=5
        )
        
        # Log format
        formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(formatter)
        
        # Add handler to root logger
        root_logger.addHandler(file_handler)
        
        # Also add console handler for development
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)
        
        # Setup specific loggers
        db_logger = logging.getLogger('phylonap.db')
        db_logger.setLevel(logging.DEBUG)
        
        # Add specific file for database operations
        db_file_handler = RotatingFileHandler(
            os.path.join(log_dir, 'database.log'),
            maxBytes=5*1024*1024,  # 5MB
            backupCount=3
        )
        db_file_handler.setFormatter(formatter)
        db_logger.addHandler(db_file_handler)
    
    return root_logger

# ── Bootstrap-value mapping for jplace trees ─────────────────────────────────

def _parse_newick_internal_nodes(nwk_str):
    """Parse Newick string, return internal-node info.

    For each internal node yields (label, annotation, leaf_set):
      * label  – node name (= bootstrap value in original trees)
      * annotation – {N} edge annotation (in jplace trees)
      * leaf_set – frozenset of all descendant leaf names
    """
    nwk_str = nwk_str.strip().rstrip(';').strip()
    stack, current_leaves, results = [], set(), []
    i, n = 0, len(nwk_str)

    def _read_until(stop):
        nonlocal i
        text, ann = '', ''
        while i < n and nwk_str[i] not in stop:
            if nwk_str[i] == '{':
                end = nwk_str.index('}', i)
                ann = nwk_str[i + 1:end]
                i = end + 1
            else:
                text += nwk_str[i]
                i += 1
        return text, ann

    while i < n:
        c = nwk_str[i]
        if c == '(':
            stack.append(current_leaves)
            current_leaves = set()
            i += 1
        elif c == ')':
            i += 1
            label, ann1 = _read_until(',:();')
            ann2 = ''
            if i < n and nwk_str[i] == ':':
                i += 1
                _, ann2 = _read_until(',();')
            annotation = ann1 or ann2
            node_leaves = frozenset(current_leaves)
            results.append((label, annotation, node_leaves))
            parent = stack.pop()
            current_leaves = parent | current_leaves
        elif c == ',':
            i += 1
        elif c in ' \t\n\r':
            i += 1
        else:
            name, ann1 = _read_until(',:();')
            if i < n and nwk_str[i] == ':':
                i += 1
                _, _ = _read_until(',();')
            if name:
                current_leaves.add(name)
    return results


_STRUCTURE_IMAGE_INDEX = None


def _structure_image_index():
    """List the structure images shipped in static/ once, grouped by ID.

    Returns {'bgc': {'BGC0000001': ['BGC0000001_1.png', ...]},
             'reaction': {'MITE0000001': ['MITE0000001_reaction_1.png', ...]}}
    The folders are read on first use; restart the app after adding images.
    """
    global _STRUCTURE_IMAGE_INDEX
    if _STRUCTURE_IMAGE_INDEX is not None:
        return _STRUCTURE_IMAGE_INDEX
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
    index = {'bgc': {}, 'reaction': {}}
    patterns = {
        'bgc': ('images', re.compile(r'^(BGC\d+(?:\.\d+)?)_(\d+)\.png$')),
        'reaction': ('images_reactions', re.compile(r'^(.+)_reaction_(\d+)(?:_(\d+))?\.png$')),
    }
    for kind, (folder, pattern) in patterns.items():
        try:
            names = os.listdir(os.path.join(static_dir, folder))
        except OSError:
            names = []
        found = {}
        for name in names:
            m = pattern.match(name)
            if m:
                order = tuple(int(g) if g else 0 for g in m.groups()[1:])
                found.setdefault(m.group(1), []).append((order, name))
        index[kind] = {key: [name for _, name in sorted(files)] for key, files in found.items()}
    _STRUCTURE_IMAGE_INDEX = index
    return index


AMINO_ACIDS_THREE = {
    'A': 'Ala', 'R': 'Arg', 'N': 'Asn', 'D': 'Asp', 'C': 'Cys', 'Q': 'Gln', 'E': 'Glu', 'G': 'Gly',
    'H': 'His', 'I': 'Ile', 'L': 'Leu', 'K': 'Lys', 'M': 'Met', 'F': 'Phe', 'P': 'Pro', 'S': 'Ser',
    'T': 'Thr', 'W': 'Trp', 'Y': 'Tyr', 'V': 'Val', 'U': 'Sec', 'O': 'Pyl',
}


def load_catalytic_sites(catalytic_path, alignment_path):
    """M-CSA catalytic sites of a dataset (from scripts/build_catalytic_sites.py), with the
    amino acid of every sequence at each site read from the alignment file.

    The stored record holds only the sites and their alignment columns; here the column of
    each site is cut out of the alignment, so `values` maps tip -> one three-letter code
    (or 'gap') per site. Returns None when the record or the alignment cannot be used.
    """
    with open(catalytic_path) as f:
        record = json.load(f)
    sites = record.get('sites') or []
    if not sites or not alignment_path or not os.path.exists(alignment_path):
        return None
    columns = [site['column'] - 1 for site in sites]
    values = {}
    for seq in SeqIO.parse(alignment_path, 'fasta'):
        row = str(seq.seq)
        cells = []
        for col in columns:
            letter = row[col].upper() if col < len(row) else '-'
            cells.append('gap' if letter in '-.' else AMINO_ACIDS_THREE.get(letter, letter))
        values[seq.id] = cells
    # the columns belong to the alignment the record was built from; if the reference
    # residues are no longer there, the alignment changed and the record must be rebuilt
    for i, site in enumerate(sites):
        for e in site.get('evidence', []):
            got = values[e['tip']][i] if e['tip'] in values else None
            col = columns[i]
            if got != e['residue'][:3]:
                logging.getLogger(__name__).warning(f"{catalytic_path}: {e['residue']} of {e['uniprot']} is {got} in the alignment "
                                   f"(column {col + 1}); rebuild the catalytic sites for this dataset")
                return None
    record['values'] = values
    return record


def find_structure_images(df):
    """Structure images available for the IDs in a dataset's annotation table.

    Lets the tree page know up front which tips have a BGC product or reaction
    image, instead of asking the server for every possible file name.
    """
    index = _structure_image_index()
    result = {'bgc': {}, 'reaction': {}}
    columns = {
        'bgc': [c for c in df.columns if re.sub(r'[^a-z0-9]', '', str(c).lower()) in ('mibig', 'mibigid')],
        'reaction': [c for c in df.columns if re.sub(r'[^a-z0-9]', '', str(c).lower()) in ('mite', 'miteid')],
    }
    for kind, cols in columns.items():
        for col in cols:
            for value in df[col].dropna().astype(str).unique():
                for raw in re.split(r'[;,|]', value):
                    raw = raw.strip()
                    if not raw or raw.lower() == 'nan':
                        continue
                    candidates = [raw]
                    if kind == 'bgc':
                        if raw.isdigit():
                            candidates = ['BGC' + raw]
                        candidates.append(candidates[0].split('.')[0])
                    for cand in candidates:
                        if cand in index[kind]:
                            result[kind][raw] = index[kind][cand]
                            break
    return result


MITE_ID_RE = re.compile(r'MITE\d{7}')
MIBIG_ID_RE = re.compile(r'BGC\d{7}')
_MITE_INDEX = None


def mite_index(database_dir):
    """{MITE ID: [{'dataset_id', 'leaf_id', 'source', 'n_proteins', 'primary'}, ...]}, primary first.

    Read once from <database>/mite_index.tsv (made by scripts/build_mite_index.py);
    restart the app after rebuilding the index. Empty if the file is missing.
    """
    global _MITE_INDEX
    if _MITE_INDEX is not None:
        return _MITE_INDEX
    index = {}
    path = os.path.join(database_dir, 'mite_index.tsv')
    try:
        with open(path, newline='') as handle:
            for row in csv.DictReader(handle, delimiter='\t'):
                row['primary'] = row.get('primary') == '1'
                row['n_proteins'] = int(row['n_proteins']) if (row.get('n_proteins') or '').isdigit() else None
                index.setdefault(row.pop('mite_id'), []).append(row)
    except OSError:
        logging.getLogger(__name__).warning(f"No MITE index at {path}; run scripts/build_mite_index.py")
    for entries in index.values():
        entries.sort(key=lambda r: not r['primary'])
    _MITE_INDEX = index
    return index


# MITE annotation fields, by normalised column name, in the order they are shown.
# Curated and automatic datasets name them differently; whichever are present are used.
MITE_ANNOTATION_FIELDS = ['enzymename', 'genename', 'tailoring', 'functioncategory', 'description',
                          'enzymefunction', 'reactiondescription', 'cofactorsorganic', 'cofactorsinorganic',
                          'product', 'mibigid', 'mibig']
EMBED_LABEL = 'Tip label'


def mibig_ids(df):
    """MIBiG cluster IDs of every row ('BGC0000033, BGC0000269', without versions; '' for none)."""
    out = pd.Series([''] * len(df), index=df.index)
    for col in df.columns:
        if re.sub(r'[^a-z0-9]', '', str(col).lower()) in ('mibigid', 'mibig'):
            found = df[col].astype(str).map(lambda v: ', '.join(dict.fromkeys(MIBIG_ID_RE.findall(v))))
            out = out.where(out != '', found)
    return out


def embed_metadata(df):
    """The small annotation table sent to an embedded tree.

    Keeps the tip ID, a tip label (the MITE ID for MITE entries; the species for every other tip,
    after its MIBiG ID if it has one), the species, the MIBiG ID, and the MITE annotation fields,
    filled for MITE entries only.
    Returns (table, columns in display order, the MITE annotation columns).
    """
    norm = {c: re.sub(r'[^a-z0-9]', '', str(c).lower()) for c in df.columns}
    mite_cols = [c for c in df.columns if norm[c] in ('mite', 'miteid')]
    species_col = next((c for c in df.columns if norm[c] == 'species'), None)
    out = pd.DataFrame({'ID': df['ID'].astype(str)})
    mite_ids = pd.Series([''] * len(df), index=df.index)
    for col in mite_cols:
        found = df[col].astype(str).map(lambda v: ', '.join(MITE_ID_RE.findall(v)))
        mite_ids = mite_ids.where(mite_ids != '', found)
    is_mite = mite_ids != ''
    species = df[species_col].where(df[species_col].notna(), None) if species_col else pd.Series([None] * len(df), index=df.index)
    mibig = mibig_ids(df)
    with_mibig = [f"{b} · {s}" if isinstance(s, str) and s.strip() else b for b, s in zip(mibig, species)]
    labels = species.where(mibig == '', pd.Series(with_mibig, index=df.index, dtype=object))
    out[EMBED_LABEL] = mite_ids.where(is_mite, labels)
    out['MITE_ID'] = mite_ids.where(is_mite, None)
    if species_col:
        out['Species'] = species
    annotation_cols = ['MITE_ID']
    used = set()
    for field in MITE_ANNOTATION_FIELDS:
        col = next((c for c in df.columns if norm[c] == field and c not in used), None)
        if col is None:
            continue
        if field in ('mibigid', 'mibig'):
            continue     # shown for every tip, below
        values = df[col].where(is_mite & df[col].notna(), None)
        values = values.where(values.astype(str).str.strip().str.lower() != 'no description', None)
        if values.notna().any():
            used.add(col)
            out[col] = values
            annotation_cols.append(col)
    if (mibig != '').any():
        out['MIBiG_ID'] = mibig.where(mibig != '', None)
        annotation_cols.append('MIBiG_ID')
    columns = [EMBED_LABEL] + (['Species'] if species_col else []) + annotation_cols
    return out, columns, annotation_cols


# fields of the one-line summary on a MITE callout: enzyme · tailoring · description (first one present of each)
MITE_SUMMARY_FIELDS = [('enzymename', 'genename'), ('tailoring', 'functioncategory'), ('description',)]


def find_mite_entries(df):
    """[{'tip', 'mite', 'summary'}] for every MITE ID in a dataset's annotation table.

    summary is e.g. 'AviG4 · Methylation · O-methyltransferase', and mibig the MIBiG cluster IDs
    (BGC0000033, without the version), for the callout cards on the tree.
    """
    norm = {c: re.sub(r'[^a-z0-9]', '', str(c).lower()) for c in df.columns}
    columns = [c for c in df.columns if norm[c] in ('mite', 'miteid')]
    if not columns or 'ID' not in df.columns:
        return []
    mibig_of = mibig_ids(df)
    summary_cols = []
    for options in MITE_SUMMARY_FIELDS:
        col = next((c for f in options for c in df.columns if norm[c] == f), None)
        if col:
            summary_cols.append(col)
    entries = []
    for col in columns:
        for idx, value in df[col].dropna().astype(str).items():
            ids = MITE_ID_RE.findall(value)
            if not ids:
                continue
            parts = []
            for scol in summary_cols:
                v = df.at[idx, scol]
                v = '' if v is None or v != v else str(v).strip()
                if v and v.lower() != 'no description' and v not in parts:
                    parts.append(v)
            mibig = [b for b in mibig_of[idx].split(', ') if b]
            for mite_id in ids:
                entries.append({'tip': str(df.at[idx, 'ID']), 'mite': mite_id, 'mibig': mibig,
                                'summary': ' · '.join(parts)})
    return entries


def build_bootstrap_mapping(original_nwk, jplace_nwk):
    """Map jplace edge-annotations → bootstrap values by leaf-set matching.

    Returns ``{"edge_num": "bootstrap_value", ...}`` (both strings).
    Returns an empty dict when no mapping can be built.
    """
    try:
        orig_nodes = _parse_newick_internal_nodes(original_nwk)
        jplace_nodes = _parse_newick_internal_nodes(jplace_nwk)

        leafset_to_bs = {}
        for label, _ann, leaves in orig_nodes:
            if label:
                try:
                    float(label)
                    leafset_to_bs[leaves] = label
                except ValueError:
                    pass

        if not leafset_to_bs:
            return {}

        mapping = {}
        for _label, annotation, leaves in jplace_nodes:
            if annotation and leaves in leafset_to_bs:
                mapping[annotation] = leafset_to_bs[leaves]
        return mapping
    except Exception:
        return {}

# ─────────────────────────────────────────────────────────────────────────────

def create_app():
    """Application factory function"""
    flask_app = Flask(__name__)
    print("FLASK APP STARTED")

    # Register custom Jinja2 test for regex matching
    def _regex_matches(value, pattern):
        """Jinja2 test:  {% if var is matches('^Superfamily_\\d+$') %}"""
        if not isinstance(value, str):
            return False
        return bool(re.match(pattern, value))
    flask_app.jinja_env.tests['matches'] = _regex_matches

    # Setup logging first
    setup_app_logging()
    logger = logging.getLogger('phylonap')
    logger.info("PhyloNaP application starting")
    
    try:
        # Load configuration - KEEP YOUR ORIGINAL METHOD
        flask_app.config.from_pyfile("config_update.py")

        
        # Validate required directories
        database_dir = flask_app.config['DB_DIR']
        if not os.path.exists(database_dir):
            raise Exception(f"Database directory does not exist: {database_dir}")
        
        tmp_directory = flask_app.config["TMP_DIRECTORY"]
        if not os.path.exists(tmp_directory):
            raise Exception(f"Temporary directory does not exist: {tmp_directory}")
        
        print(f"\n\n\nresults dir = {tmp_directory}\n\n\n")
        
        # Store directories in app config for access in routes
        flask_app.config['DATABASE_DIR'] = database_dir
        flask_app.config['TMP_DIR'] = tmp_directory
        
        # Initialize SocketIO
        socketio = SocketIO(flask_app)
        flask_app.socketio = socketio
        
        # Job queue variables
        flask_app.job_queue = queue.Queue()
        flask_app.active_jobs = {}
        flask_app.queued_jobs = []
        flask_app.max_concurrent_jobs = 1
        flask_app.queue_lock = threading.Lock()
        flask_app.cache = {}
        

        
        # Global cache for the db_structure
        flask_app.DB_STRUCTURE = None
        
        # Import and register database functions AFTER app creation
        try:
            from .db import (
                init_app, get_db_structure, refresh_db_structure, 
                filter_datasets, get_filter_options, get_dataset_by_id, get_db_structure
            )
            init_app(flask_app)
            logger.info("Database functions imported and initialized successfully")
            
            # Test database connection immediately
            with flask_app.app_context():
                try:
                    from .db import query_db
                    test_result = query_db("SELECT COUNT(*) as count FROM datasets", one=True)
                    dataset_count = test_result['count'] if test_result else 0
                    logger.info(f"Database connection successful: {dataset_count:,} datasets found")
                except Exception as e:
                    logger.warning(f"Database test failed: {e}, but continuing...")
            
        except ImportError as e:
            logger.error(f"Failed to import database functions: {e}")
            # Provide fallback functions
            def get_db_structure(): 
                return {'superfamilies': []}
            def filter_datasets(**kwargs): 
                return {'datasets': [], 'total_count': 0, 'filters_applied': {}}
            def get_filter_options(): 
                return {
                    'superfamilies': [],
                    'sources': [],
                    'data_types': [],
                    'reviewed_options': ['yes', 'no'],
                    'dataset_names': [],
                    'hmm_names': []
                }
            def get_dataset_by_id(dataset_id):
                return None
        
        # Register routes
        register_routes(flask_app)
        register_socketio_events(flask_app.socketio, flask_app)
        
        # Initialize database structure in app context
        with flask_app.app_context():
            try:
                flask_app.DB_STRUCTURE = get_db_structure()
                logger.info(f"Database loaded with {len(flask_app.DB_STRUCTURE.get('superfamilies', []))} superfamilies")
            except Exception as e:
                logger.error(f"Error loading database structure: {e}")
                flask_app.DB_STRUCTURE = {'superfamilies': []}
        
        # Start job processing
        start_job_processing(flask_app)
        
        return flask_app
        
    except Exception as e:
        logger.error(f"Error creating Flask app: {e}", exc_info=True)
        raise

def register_routes(app):
    """Register all Flask routes"""
    
    @app.route('/')
    def home():
        return render_template('home.html')
    @app.route('/download')
    def download():
        try:
            download_path = app.config.get('DOWNLOAD_FILE')
            if download_path and os.path.exists(download_path):
                # Get file size in a readable format
                file_size = os.path.getsize(download_path)
                if file_size > 1024**3:  # GB
                    file_size_str = f"{file_size / (1024**3):.1f} GB"
                elif file_size > 1024**2:  # MB
                    file_size_str = f"{file_size / (1024**2):.1f} MB"
                else:  # KB
                    file_size_str = f"{file_size / 1024:.1f} KB"
            else:
                file_size_str = None
        except Exception as e:
            app.logger.error(f"Error getting download path: {e}", exc_info=True)
            download_path = None
            file_size_str = None

        return render_template('download.html', 
                        download_path=download_path,
                        file_size=file_size_str)

    @app.route('/download_file')
    def download_file():
        """Actual file download endpoint"""
        try:
            download_path = app.config.get('DOWNLOAD_FILE')
            if download_path and os.path.exists(download_path):
                directory = os.path.dirname(download_path)
                filename = os.path.basename(download_path)
                return send_from_directory(directory, filename, as_attachment=True)
            else:
                return "File not found", 404
        except Exception as e:
            app.logger.error(f"Error downloading file: {e}", exc_info=True)
            return "Download error", 500

    @app.route('/analyse')
    def analyse():
        return render_template('analyse.html')

    @app.route('/parse_gbk', methods=['POST'])
    def parse_gbk():
        """Parse a GenBank (.gbk/.gb/.gbff) file and return protein FASTA sequences."""
        file = request.files.get('gbk_file')
        if file is None or file.filename == '':
            return jsonify({'error': 'No GenBank file uploaded'}), 400

        filename_lower = file.filename.lower()
        if not any(filename_lower.endswith(ext) for ext in ('.gbk', '.gb', '.gbff', '.genbank')):
            return jsonify({'error': 'File must be a GenBank file (.gbk, .gb, .gbff, or .genbank)'}), 400

        try:
            content = file.read().decode('utf-8', errors='replace')
            records = list(SeqIO.parse(StringIO(content), 'genbank'))
            if not records:
                return jsonify({'error': 'No valid GenBank records found in the file'}), 400

            fasta_lines = []
            protein_count = 0
            for record in records:
                for feature in record.features:
                    if feature.type == 'CDS':
                        translation = feature.qualifiers.get('translation', [None])[0]
                        if translation is None:
                            continue
                        # Use locus_tag as primary ID, fall back to protein_id, then gene
                        locus_tag = feature.qualifiers.get('locus_tag', [None])[0]
                        protein_id = feature.qualifiers.get('protein_id', [None])[0]
                        gene_name = feature.qualifiers.get('gene', [None])[0]
                        product = feature.qualifiers.get('product', ['unknown product'])[0]

                        seq_id = locus_tag or protein_id or gene_name or f'CDS_{protein_count + 1}'
                        header = f'>{seq_id} {product}'
                        fasta_lines.append(header)
                        fasta_lines.append(translation)
                        protein_count += 1

            if protein_count == 0:
                return jsonify({'error': 'No CDS features with protein translations found in the GenBank file'}), 400
            if protein_count > 100:
                return jsonify({'error': f'Too many proteins ({protein_count}) in the GenBank file. Please upload a file with 100 or fewer proteins.'}), 400
            fasta_text = '\n'.join(fasta_lines)
            return jsonify({'fasta': fasta_text, 'protein_count': protein_count})

        except Exception as e:
            app.logger.error(f'Error parsing GenBank file: {e}')
            return jsonify({'error': f'Failed to parse GenBank file: {str(e)}'}), 400

    @app.route('/help')
    def help_page():
        return render_template('help.html')

    @app.route('/view', methods=['GET', 'POST'])
    def view():
        if request.method == 'GET':
            print("Rendering view.html")
            return render_template('view.html')
        
        if request.method == 'POST':
            try:
                # Import validation functions
                from .upload_check import validate_all_files
                
                # Get uploaded files
                tree_file = request.files.get('tree_file')
                metadata_file = request.files.get('metadata_file')
                alignment_file = request.files.get('alignment_file')
                
                # Get form data
                dataset_name = request.form.get('dataset_name', 'User Dataset')
                superfamily_name = request.form.get('superfamily_name', 'User Data')
                description = request.form.get('description', 'User uploaded dataset')
                
                # Validate required files
                if not tree_file or not metadata_file:
                    return render_template('view.html', error="Tree file and metadata file are required")
                
                # Read file contents into memory (don't save to disk)
                try:
                    tree_content = tree_file.read().decode('utf-8')
                    metadata_content = metadata_file.read().decode('utf-8')
                    alignment_content = alignment_file.read().decode('utf-8') if alignment_file else None
                except UnicodeDecodeError:
                    return render_template('view.html', error="Files must be in UTF-8 text format")
                
                # Create temporary file-like objects for validation
                import tempfile
                import os
                
                with tempfile.NamedTemporaryFile(mode='w', suffix='.nwk', delete=False) as tmp_tree:
                    tmp_tree.write(tree_content)
                    tmp_tree_path = tmp_tree.name
                
                with tempfile.NamedTemporaryFile(mode='w', suffix='.tsv', delete=False) as tmp_metadata:
                    tmp_metadata.write(metadata_content)
                    tmp_metadata_path = tmp_metadata.name
                
                tmp_alignment_path = None
                if alignment_content:
                    with tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False) as tmp_alignment:
                        tmp_alignment.write(alignment_content)
                        tmp_alignment_path = tmp_alignment.name
                
                try:
                    # Validate files using our validation functions
                    validation_result = validate_all_files(
                        tmp_tree_path, 
                        tmp_metadata_path, 
                        tmp_alignment_path if tmp_alignment_path else tmp_metadata_path,  # Use metadata path if no alignment
                        "user@temp.com"  # Dummy email for validation
                    )
                    
                    if not validation_result['overall_valid']:
                        return render_template('view.html', error=f"File validation failed: {validation_result['summary']}")
                    
                    # Parse metadata to get column names
                    import pandas as pd
                    from io import StringIO
                    
                    # Try TSV first, then CSV
                    try:
                        df = pd.read_csv(StringIO(metadata_content), sep='\t')
                    except:
                        try:
                            df = pd.read_csv(StringIO(metadata_content), sep=',')
                        except Exception as e:
                            return render_template('view.html', error=f"Could not parse metadata file: {str(e)}")
                    
                    # Convert metadata to JSON format
                    metadata_json = df.to_json(orient='records')
                    metadata_columns = df.columns.tolist()
                    
                    # Store data in session for view_render route
                    session_id = str(uuid.uuid4())
                    session['view_data'] = {
                        'session_id': session_id,
                        'tree_content': tree_content,
                        'metadata_json': metadata_json,
                        'metadata_columns': metadata_columns,
                        'dataset_name': dataset_name,
                        'superfamily_name': superfamily_name,
                        'description': description,
                        'alignment_content': alignment_content
                    }
                    
                    # Redirect to view_render with session ID
                    return redirect(url_for('view_render', session_id=session_id))
                    
                finally:
                    # Clean up temporary files
                    try:
                        os.unlink(tmp_tree_path)
                        os.unlink(tmp_metadata_path)
                        if tmp_alignment_path:
                            os.unlink(tmp_alignment_path)
                    except:
                        pass
                
            except Exception as e:
                app.logger.error(f"Error in view upload: {e}", exc_info=True)
                return render_template('view.html', error=f"Error processing files: {str(e)}")

    # The new tree viewer (templates/tree_v2.html) is the default; the previous page stays under /view_render_legacy
    @app.route('/view_render_legacy/<session_id>', endpoint='view_render_legacy')
    @app.route('/view_render/<session_id>')
    def view_render(session_id):
        legacy = request.path.startswith('/view_render_legacy')
        try:
            # Get data from session
            view_data = session.get('view_data')
            
            if not view_data or view_data.get('session_id') != session_id:
                return render_template('error.html', error_message="Session expired or invalid. Please upload your files again."), 404
            
            return render_template('phylotree_render.html' if legacy else 'tree_v2.html',
                             legacy_url=url_for('view_render_legacy', session_id=session_id),
                             nwk_data=view_data['tree_content'],
                             metadata=view_data['metadata_json'],
                             metadata_list=view_data['metadata_columns'],
                             datasetDescr=view_data['description'],
                             superfamily_name=view_data['superfamily_name'],
                             dataset_name=view_data['dataset_name'],
                             source='user',
                             cite=None)
            
        except Exception as e:
            app.logger.error(f"Error in view_render: {e}", exc_info=True)
            return render_template('error.html', error_message=f"Error displaying tree: {str(e)}"), 500

    @app.route('/view_client')
    def view_client():
        """Client-side viewer that reads data from sessionStorage without backend processing"""
        try:
            # Get session parameter for identification
            session_id = request.args.get('session', 'unknown')
            
            # Render a special template that will read from sessionStorage
            return render_template('view_client.html', session_id=session_id)
            
        except Exception as e:
            app.logger.error(f"Error in view_client: {e}", exc_info=True)
            return render_template('error.html', error_message=f"Error loading client viewer: {str(e)}"), 500

    @app.route('/debug')
    def debug():
        """Debug page to check sessionStorage"""
        return render_template('debug.html')
    
    @app.route('/view_client_debug')
    def view_client_debug():
        """Simple debug version of client viewer"""
        session_id = request.args.get('session', 'unknown')
        return render_template('view_client_debug.html', session_id=session_id)
    
    # Uploaded trees stay in the browser (sessionStorage); the page reads them there.
    # The new tree viewer is the default, the previous page stays under /view_client_legacy.
    @app.route('/view_client_legacy', endpoint='view_client_legacy')
    @app.route('/view_client_working')
    def view_client_working():
        session_id = request.args.get('session', 'unknown')
        if request.path.startswith('/view_client_legacy'):
            return render_template('view_client_working.html', session_id=session_id)
        return render_template('tree_v2.html',
                               client_data=True,
                               legacy_url=url_for('view_client_legacy', session=session_id),
                               nwk_data='', metadata='[]', metadata_list=[],
                               datasetDescr='', superfamily_name='', dataset_name='',
                               source='user', cite=None)

    @app.route('/api/datasets')
    def api_datasets():
        """API endpoint to get paginated dataset data"""
        try:
            from .db import filter_datasets
            
            # Get pagination parameters
            page = request.args.get('page', 1, type=int)
            per_page = min(request.args.get('per_page', 25, type=int), 100)
            offset = (page - 1) * per_page
            
            # Get filter parameters - FIXED: Pass individual parameters, not a dict
            hmm_name = request.args.get('hmm_name', '').strip()
            source = request.args.get('source', '').strip()
            data_type = request.args.get('data_type', '').strip()
            reviewed = request.args.get('reviewed', '').strip()
            dataset_name = request.args.get('dataset_name', '').strip()
            superfamily = request.args.get('superfamily', '').strip()
            
            # Numeric filters
            min_proteins = request.args.get('min_proteins', 0, type=int)
            max_proteins = request.args.get('max_proteins', type=int)
            min_characterized = request.args.get('min_characterized', 0, type=int)
            max_characterized = request.args.get('max_characterized', type=int)
            min_np_val = request.args.get('min_np_val', 0, type=int)
            max_np_val = request.args.get('max_np_val', type=int)
            min_np_pred = request.args.get('min_np_pred', 0, type=int)
            max_np_pred = request.args.get('max_np_pred', type=int)
            
            # Get sort parameters
            sort_by = request.args.get('sort_by', 'superfamily_name')
            sort_order = request.args.get('sort_order', 'asc')
            
            # Call filter_datasets with individual parameters (matching the function signature)
            result = filter_datasets(
                superfamily=superfamily if superfamily else None,
                source=source if source else None,
                min_proteins=min_proteins,
                max_proteins=max_proteins,
                hmm_name=hmm_name if hmm_name else None,  # This maps to the hmm_name parameter
                dataset_name=dataset_name if dataset_name else None,
                reviewed=reviewed if reviewed else None,
                data_type=data_type if data_type else None,
                min_characterized=min_characterized,
                max_characterized=max_characterized,
                min_np_val=min_np_val,
                max_np_val=max_np_val,
                min_np_pred=min_np_pred,
                max_np_pred=max_np_pred,
                sort_by=sort_by,
                sort_order=sort_order,
                limit=per_page,
                offset=offset
            )
            
            # Calculate pagination info
            total_count = result['total_count']
            total_pages = (total_count + per_page - 1) // per_page
            
            pagination = {
                'page': page,
                'per_page': per_page,
                'total_count': total_count,
                'total_pages': total_pages,
                'has_prev': page > 1,
                'has_next': page < total_pages,
                'showing_from': offset + 1 if total_count > 0 else 0,
                'showing_to': min(offset + per_page, total_count)
            }
            
            return jsonify({
                'datasets': result['datasets'],
                'pagination': pagination,
                'filters_applied': result.get('filters_applied', {})
            })
            
        except Exception as e:
            app.logger.error(f"Error in api_datasets: {e}", exc_info=True)
            return jsonify({'error': str(e)}), 500

    @app.route('/api/filter_options')
    
    def get_filter_options_api():
        from .db import get_filter_options
        try:
            # Get all possible filter parameters from request
            hmm_name = request.args.get('hmm_name')
            source = request.args.get('source')
            dataset_name = request.args.get('dataset_name')
            data_type = request.args.get('data_type')
            reviewed = request.args.get('reviewed')
            
            # Get numeric parameters
            min_proteins = request.args.get('min_proteins', type=int)
            max_proteins = request.args.get('max_proteins', type=int)
            min_characterized = request.args.get('min_characterized', type=int)
            max_characterized = request.args.get('max_characterized', type=int)
            min_np_val = request.args.get('min_np_val', type=int)
            max_np_val = request.args.get('max_np_val', type=int)
            min_np_pred = request.args.get('min_np_pred', type=int)
            max_np_pred = request.args.get('max_np_pred', type=int)
            
            # Call the updated function with all parameters
            options = get_filter_options(
                hmm_name=hmm_name,
                source=source,
                dataset_name=dataset_name,
                data_type=data_type,
                reviewed=reviewed,
                min_proteins=min_proteins,
                max_proteins=max_proteins,
                min_characterized=min_characterized,
                max_characterized=max_characterized,
                min_np_val=min_np_val,
                max_np_val=max_np_val,
                min_np_pred=min_np_pred,
                max_np_pred=max_np_pred
            )
            
            return jsonify(options)
            
        except Exception as e:
            logging.error(f"Error in filter options API: {e}", exc_info=True)
            return jsonify({'error': str(e)}), 500

    @app.route('/database')
    def database_page():
        """Database page - loads data via AJAX"""
        try:
            from .db import get_filter_options
            
            # Get filter options for initial page load
            filter_options = get_filter_options()
            
            # Get current filter/sort parameters for pre-populating form
            current_filters = {
                'hmm_names': request.args.get('hmm_names', ''),  # CHANGED: removed 'superfamily'
                'source': request.args.get('source', ''),
                'data_type': request.args.get('data_type', ''),
                'reviewed': request.args.get('reviewed', ''),
                'dataset_name': request.args.get('dataset_name', ''),
                'min_proteins': request.args.get('min_proteins', 0, type=int),
                'max_proteins': request.args.get('max_proteins', type=int),
                'min_characterized': request.args.get('min_characterized', 0, type=int),
                'max_characterized': request.args.get('max_characterized', type=int),
                'min_np_val': request.args.get('min_np_val', 0, type=int),
                'max_np_val': request.args.get('max_np_val', type=int),
                'min_np_pred': request.args.get('min_np_pred', 0, type=int),
                'max_np_pred': request.args.get('max_np_pred', type=int),
            }
            
            current_sort = {
                'sort_by': request.args.get('sort_by', 'superfamily_name'),
                'sort_order': request.args.get('sort_order', 'asc')
            }
            
            return render_template(
                'database.html',
                filter_options=filter_options,
                current_filters=current_filters,
                current_sort=current_sort,
                datasets=[],
                pagination=None
            )
            
        except Exception as e:
            app.logger.error(f"Error in database_page: {e}", exc_info=True)
            return render_template('database.html', 
                             filter_options={
                                 'superfamilies': [],
                                 'sources': [],
                                 'data_types': [],
                                 'reviewed_options': ['yes', 'no'],
                                 'dataset_names': [],
                                 'hmm_names': []
                             }, 
                             current_filters={}, 
                             current_sort={},
                             datasets=[], 
                             pagination=None)

    # The new tree viewer (templates/tree_v2.html) is the default. The previous page stays under
    # /phylotree_render_legacy for one release; /phylotree_v2 is the old preview address, kept for links.
    @app.route('/phylotree_render_legacy', methods=['POST','GET'], endpoint='tree_renderer_legacy')
    @app.route('/phylotree_v2', methods=['GET'], endpoint='tree_renderer_v2')
    @app.route('/phylotree_render', methods=['POST','GET'])
    def tree_renderer(embed_dataset_id=None, embed=False):
        template_name = 'phylotree_render.html' if request.path.startswith('/phylotree_render_legacy') else 'tree_v2.html'
        dataset_id = embed_dataset_id or request.args.get('dataset_id')
        # ?mite=MITE0000048: mark every MITE entry of the tree, this one most of all, and zoom to it
        mite_focus = (request.args.get('mite') or '').strip().upper() or None
        superfamilyName = request.args.get('superfamily')
        datasetName = request.args.get('dataset')
        
        app.logger.info(f"Tree render request - ID: '{dataset_id}', Superfamily: '{superfamilyName}', Dataset: '{datasetName}'")
        
        try:
            # Import database functions - ADD THIS LINE
            from .db import query_db,get_dataset_by_id
            
            dataset = None
            
            # Try ID-based lookup first (more reliable)
            if dataset_id:
                dataset = get_dataset_by_id(dataset_id)
                app.logger.debug(f"ID-based lookup for dataset_id={dataset_id}: {'Found' if dataset else 'Not found'}")
    
            # Fallback to name-based lookup
            if not dataset and superfamilyName and datasetName:
                dataset = query_db("""
                    SELECT * FROM datasets 
                    WHERE superfamily_name = ? AND name = ?
                """, (superfamilyName, datasetName), one=True)
                
                if dataset:
                    # Convert to the same format as get_dataset_by_id
                    dataset = get_dataset_by_id(dataset['dataset_id'])
                
                app.logger.debug(f"Name-based lookup for '{superfamilyName}'/'{datasetName}': {'Found' if dataset else 'Not found'}")
        
            # Validate we found a dataset
            if not dataset:
                if dataset_id:
                    error_msg = f"Dataset with ID '{dataset_id}' not found"
                elif superfamilyName and datasetName:
                    error_msg = f"Dataset '{datasetName}' not found in superfamily '{superfamilyName}'"
                else:
                    error_msg = "Missing dataset identification parameters"

                app.logger.error(error_msg)
                if embed:
                    return render_template(
                        'embed_message.html', title="This tree is not available right now",
                        text="It may have been updated or moved. The PhyloNaP website has the current trees."), 404
                return render_template('error.html', error_message=error_msg), 404
            
            # Get file paths from the dataset record
            database_dir = app.config['DATABASE_DIR']
            tree_link = dataset['tree_file']
            metadata_link = dataset['metadata_file']
            metadata_columns = dataset['metadata_columns']
            datasetDescr = dataset['description']
            rooting_method = dataset.get('tree_rooting_method', None)
            source = dataset['source']
            cite = dataset.get('cite', None)
            
            app.logger.debug(f"Found dataset: {dataset['dataset_name']} (ID: {dataset['id']})")
            app.logger.debug(f"Tree file: {tree_link}")
            app.logger.debug(f"Metadata file: {metadata_link}")
            
            if not tree_link:
                app.logger.error("No tree file path found in dataset")
                return render_template('error.html', 
                                 error_message="Dataset has no tree file information"), 404
            
            if not metadata_link:
                app.logger.error("No metadata file path found in dataset")
                return render_template('error.html', 
                                 error_message="Dataset has no metadata file information"), 404
            
            # Validate file paths
            tree_path = os.path.join(database_dir, tree_link)
            metadata_path = os.path.join(database_dir, metadata_link)
            
            if not os.path.exists(tree_path):
                app.logger.error(f"Tree file not found: {tree_path}")
                return render_template('error.html', 
                                 error_message=f"Tree file not found: {tree_link}"), 404
            
            if not os.path.exists(metadata_path):
                app.logger.error(f"Metadata file not found: {metadata_path}")
                return render_template('error.html', 
                                 error_message=f"Metadata file not found: {metadata_link}"), 404

            # Read tree content
            app.logger.info(f"Reading tree file: {tree_path}")
            with open(tree_path, 'r') as f:
                tree_content = f.read()
                
            app.logger.info(f"Tree content length: {len(tree_content)}")
            
            # Read metadata
            app.logger.info(f"Reading metadata file: {metadata_path}")
            df = pd.read_csv(metadata_path, sep='\t')
            app.logger.info(f"Metadata loaded: {len(df)} rows, {len(df.columns)} columns")
            app.logger.debug(f"Metadata columns: {metadata_columns}")

            # an embedded tree gets only the tip labels, MIBiG IDs and MITE annotations, not the whole table
            full_df = df
            default_tip_label = dataset.get('default_tip_label')
            mite_columns = []
            if embed:
                df, metadata_columns, mite_columns = embed_metadata(full_df)
                default_tip_label = EMBED_LABEL
                # empty fields left out: most tips have no MITE annotations
                metadata_json = json.dumps([{k: v for k, v in row.items() if v is not None and v == v}
                                            for row in df.to_dict(orient='records')], separators=(',', ':'))
            else:
                metadata_json = df.to_json(orient='records')

            structure_images = find_structure_images(df) if template_name == 'tree_v2.html' else None

            # catalytic sites from M-CSA, placed on the alignment by scripts/build_catalytic_sites.py
            catalytic_sites = None
            catalytic_path = os.path.join(os.path.dirname(metadata_path), f"{dataset['id']}_catalytic.json")
            if template_name == 'tree_v2.html' and not embed and os.path.exists(catalytic_path):
                try:
                    alignment_link = dataset.get('alignment')
                    catalytic_sites = load_catalytic_sites(
                        catalytic_path, os.path.join(database_dir, alignment_link) if alignment_link else None)
                except Exception as ce:
                    app.logger.warning(f"Catalytic site file could not be read: {ce}")

            mite = None
            if template_name == 'tree_v2.html' and (embed or mite_focus):
                entries = find_mite_entries(full_df)
                focus = mite_focus if any(e['mite'] == mite_focus for e in entries) else None
                others = [r['dataset_id'] for r in mite_index(database_dir).get(focus, [])
                          if r['dataset_id'] != dataset['id']] if focus else []
                mite = {'focus': focus, 'entries': entries, 'otherDatasets': sorted(set(others)),
                        'columns': mite_columns}
                mite_tips = {e['tip'] for e in entries}
                # tips of characterised clusters that are not MITE entries: {tip: 'BGC0000033'}
                mite['mibig'] = {tip: bgc for tip, bgc in zip(full_df['ID'].astype(str), mibig_ids(full_df))
                                 if bgc and tip not in mite_tips}

            return render_template(template_name,
                             embed=embed,
                             mite=mite,
                             dataset_id=dataset['id'],
                             structure_images=structure_images,
                             catalytic_sites=catalytic_sites,
                             tree_model=dataset.get('tree_model'),
                             default_tip_label=default_tip_label,
                             nwk_data=tree_content,
                             metadata=metadata_json,
                             metadata_list=metadata_columns,
                             datasetDescr=datasetDescr,
                             rooting_method=rooting_method,
                             superfamily_name=dataset['superfamily_name'],
                             superfamily_hmm_names=dataset.get('superfamily_hmm_names', []),
                             ec_numbers=dataset.get('ec_numbers', []),
                             pfams=dataset.get('pfams', []),
                             cog_category=dataset.get('cog_category', []),
                             dataset_name=dataset['dataset_name'],
                             source=source,
                             cite=cite)

        except Exception as e:
            app.logger.error(f"Error in tree_renderer: {e}", exc_info=True)
            return render_template('error.html', 
                             error_message=f"Error loading tree data: {str(e)}"), 500
    # ---------- embedding in other websites ----------
    #
    # /embed/tree/<PT id>      a tree, as a page made to sit in an <iframe> on another site
    # /embed/mite/<MITE id>    the tree that holds this MITE entry, zoomed to it
    # /api/mite/<MITE id>      where a MITE entry is, as JSON
    #
    # Which sites may frame these pages: EMBED_FRAME_ANCESTORS in the config (default: any).

    def _embed_headers(response):
        ancestors = app.config.get('EMBED_FRAME_ANCESTORS', '*')
        response.headers['Content-Security-Policy'] = f"frame-ancestors {ancestors}"
        response.headers.pop('X-Frame-Options', None)
        return response

    @app.route('/embed/tree/<dataset_id>')
    def embed_tree(dataset_id):
        result = tree_renderer(embed_dataset_id=dataset_id, embed=True)
        response = app.make_response(result)
        return _embed_headers(response)

    @app.route('/embed/mite/<mite_id>')
    def embed_mite(mite_id):
        mite_id = mite_id.strip().upper()
        entries = mite_index(app.config['DATABASE_DIR']).get(mite_id)
        if not entries:
            # a normal state, not an error: most MITE entries have no tree yet
            response = app.make_response(render_template(
                'embed_message.html', title=f"No PhyloNaP tree for {mite_id} yet",
                text="PhyloNaP doesn't have a tree with this enzyme yet. "
                     "When its enzyme family is added, the tree will show up here."))
            return _embed_headers(response)
        args = request.args.to_dict()
        args['mite'] = mite_id
        return redirect(url_for('embed_tree', dataset_id=entries[0]['dataset_id'], **args))

    @app.route('/api/mite/<mite_id>')
    def api_mite(mite_id):
        mite_id = mite_id.strip().upper()
        entries = mite_index(app.config['DATABASE_DIR']).get(mite_id)
        if not entries:
            response = jsonify({'mite_id': mite_id, 'error': 'not found'})
            response.status_code = 404
        else:
            primary = entries[0]
            response = jsonify({
                'mite_id': mite_id,
                'dataset_id': primary['dataset_id'],
                'leaf_id': primary['leaf_id'],
                'embed_url': url_for('embed_mite', mite_id=mite_id, _external=True),
                'tree_url': url_for('tree_renderer', dataset_id=primary['dataset_id'], mite=mite_id, _external=True),
                'other_datasets': [{'dataset_id': r['dataset_id'], 'leaf_id': r['leaf_id']} for r in entries[1:]],
            })
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

    @app.after_request
    def compress_response(response):
        """gzip text responses: a large tree page is several times smaller over the network."""
        if (response.direct_passthrough or response.status_code < 200 or response.status_code >= 300
                or 'Content-Encoding' in response.headers
                or 'gzip' not in request.headers.get('Accept-Encoding', '').lower()
                or not (response.mimetype or '').startswith(('text/', 'application/json', 'application/javascript'))):
            return response
        data = response.get_data()
        if len(data) < 2048:
            return response
        response.set_data(gzip.compress(data, compresslevel=6))
        response.headers['Content-Encoding'] = 'gzip'
        response.headers['Content-Length'] = str(len(response.get_data()))
        response.vary.add('Accept-Encoding')
        return response

    @app.route('/download/alignment/<dataset_id>')
    def download_alignment(dataset_id):
        try:
            from .db import get_dataset_by_id
            
            dataset = get_dataset_by_id(dataset_id)
            if not dataset:
                return "Dataset not found", 404
            
            alignment_file = dataset.get('alignment', '')
            if not alignment_file:
                return "No alignment file available for this dataset", 404
            
            database_dir = app.config['DATABASE_DIR']
            alignment_path = os.path.join(database_dir, alignment_file)
            
            if not os.path.exists(alignment_path):
                return "Alignment file not found", 404
            
            return send_from_directory(
                os.path.dirname(alignment_path),
                os.path.basename(alignment_path),
                as_attachment=True,
                download_name=f"{dataset_id}_alignment.fasta"
            )
            
        except Exception as e:
            app.logger.error(f"Error downloading alignment for {dataset_id}: {e}")
            return "Download error", 500
    @app.route('/download/sequences/<dataset_id>')
    def download_sequences(dataset_id):
        try:
            from .db import get_dataset_by_id
            
            dataset = get_dataset_by_id(dataset_id)
            if not dataset:
                return "Dataset not found", 404
            
            sequences_file = dataset.get('sequences', '')
            if not sequences_file:
                return "No sequences file available for this dataset", 404
            
            database_dir = app.config['DATABASE_DIR']
            sequences_path = os.path.join(database_dir, sequences_file)
            
            if not os.path.exists(sequences_path):
                return "Sequences file not found", 404
            
            return send_from_directory(
                os.path.dirname(sequences_path),
                os.path.basename(sequences_path),
                as_attachment=True,
                download_name=f"{dataset_id}_sequences.fasta"
            )
            
        except Exception as e:
            app.logger.error(f"Error downloading sequences for {dataset_id}: {e}")
            return "Download error", 500

    @app.route('/api/sequence/<dataset_id>/<leaf_id>')
    def get_single_sequence(dataset_id, leaf_id):
        """Return a single sequence from a dataset's FASTA file by leaf/sequence ID."""
        try:
            from .db import get_dataset_by_id

            dataset = get_dataset_by_id(dataset_id)
            if not dataset:
                return jsonify({"error": "Dataset not found"}), 404

            # Try sequences file first, then alignment
            fasta_file = dataset.get('sequences', '') or dataset.get('alignment', '')
            if not fasta_file:
                return jsonify({"error": "No sequence file available for this dataset"}), 404

            database_dir = app.config['DATABASE_DIR']
            fasta_path = os.path.join(database_dir, fasta_file)

            if not os.path.exists(fasta_path):
                return jsonify({"error": "Sequence file not found on server"}), 404

            # Parse FASTA and find the matching sequence
            found_record = None
            fasta_io = open(fasta_path, 'r')
            try:
                for record in SeqIO.parse(fasta_io, "fasta"):
                    if record.id == leaf_id or record.name == leaf_id or record.description.startswith(leaf_id):
                        found_record = record
                        break
            finally:
                fasta_io.close()

            if not found_record:
                return jsonify({"error": f"Sequence '{leaf_id}' not found in dataset"}), 404

            # Return as FASTA
            fasta_content = f">{found_record.description}\n{str(found_record.seq)}\n"

            from flask import make_response
            response = make_response(fasta_content)
            response.headers['Content-Disposition'] = f'attachment; filename={leaf_id}.fasta'
            response.headers['Content-Type'] = 'text/plain'
            return response

        except Exception as e:
            app.logger.error(f"Error getting sequence {leaf_id} from {dataset_id}: {e}")
            return jsonify({"error": "Server error retrieving sequence"}), 500

    @app.route('/api/sequences/<dataset_id>', methods=['POST'])
    def get_bulk_sequences(dataset_id):
        """Return multiple sequences from a dataset's FASTA file by a list of leaf IDs."""
        try:
            from .db import get_dataset_by_id

            data = request.get_json()
            if not data or 'ids' not in data:
                return jsonify({"error": "Missing 'ids' in request body"}), 400

            leaf_ids = set(data['ids'])
            if not leaf_ids:
                return jsonify({"error": "Empty IDs list"}), 400

            dataset = get_dataset_by_id(dataset_id)
            if not dataset:
                return jsonify({"error": "Dataset not found"}), 404

            fasta_file = dataset.get('sequences', '') or dataset.get('alignment', '')
            if not fasta_file:
                return jsonify({"error": "No sequence file available for this dataset"}), 404

            database_dir = app.config['DATABASE_DIR']
            fasta_path = os.path.join(database_dir, fasta_file)

            if not os.path.exists(fasta_path):
                return jsonify({"error": "Sequence file not found on server"}), 404

            found_records = []
            fasta_io = open(fasta_path, 'r')
            try:
                for record in SeqIO.parse(fasta_io, "fasta"):
                    if record.id in leaf_ids or record.name in leaf_ids:
                        found_records.append(f">{record.description}\n{str(record.seq)}")
                        if len(found_records) == len(leaf_ids):
                            break
            finally:
                fasta_io.close()

            if not found_records:
                return jsonify({"error": "No matching sequences found"}), 404

            fasta_content = "\n".join(found_records) + "\n"

            from flask import make_response
            response = make_response(fasta_content)
            response.headers['Content-Type'] = 'text/plain'
            return response

        except Exception as e:
            app.logger.error(f"Error getting bulk sequences from {dataset_id}: {e}")
            return jsonify({"error": "Server error retrieving sequences"}), 500

    # User data download routes (for view page uploaded data)
    @app.route('/download/user/tree/<session_id>')
    def download_user_tree(session_id):
        try:
            view_data = session.get('view_data')
            if not view_data or view_data.get('session_id') != session_id:
                return "Session expired", 404
            
            tree_content = view_data.get('tree_content')
            if not tree_content:
                return "No tree data found", 404
            
            from flask import make_response
            response = make_response(tree_content)
            response.headers['Content-Disposition'] = f'attachment; filename={view_data.get("dataset_name", "dataset")}.nwk'
            response.headers['Content-Type'] = 'text/plain'
            return response
            
        except Exception as e:
            app.logger.error(f"Error downloading user tree: {e}")
            return "Download error", 500

    @app.route('/download/user/metadata/<session_id>')
    def download_user_metadata(session_id):
        try:
            view_data = session.get('view_data')
            if not view_data or view_data.get('session_id') != session_id:
                return "Session expired", 404
            
            # Convert JSON back to TSV format for download
            import pandas as pd
            import json
            from io import StringIO
            
            metadata_json = view_data.get('metadata_json')
            if not metadata_json:
                return "No metadata found", 404
            
            # Parse JSON and convert to TSV
            metadata_data = json.loads(metadata_json)
            df = pd.DataFrame(metadata_data)
            
            # Convert to TSV string
            tsv_content = df.to_csv(sep='\t', index=False)
            
            from flask import make_response
            response = make_response(tsv_content)
            response.headers['Content-Disposition'] = f'attachment; filename={view_data.get("dataset_name", "dataset")}_metadata.tsv'
            response.headers['Content-Type'] = 'text/tab-separated-values'
            return response
            
        except Exception as e:
            app.logger.error(f"Error downloading user metadata: {e}")
            return "Download error", 500

    @app.route('/download/user/alignment/<session_id>')
    def download_user_alignment(session_id):
        try:
            view_data = session.get('view_data')
            if not view_data or view_data.get('session_id') != session_id:
                return "Session expired", 404
            
            alignment_content = view_data.get('alignment_content')
            if not alignment_content:
                return "No alignment data found", 404
            
            from flask import make_response
            response = make_response(alignment_content)
            response.headers['Content-Disposition'] = f'attachment; filename={view_data.get("dataset_name", "dataset")}_alignment.fasta'
            response.headers['Content-Type'] = 'text/plain'
            return response
            
        except Exception as e:
            app.logger.error(f"Error downloading user alignment: {e}")
            return "Download error", 500


    # Add other routes here...
    @app.route('/submit', methods=['POST'])
    def submit():
        sequence = request.form['sequence']
        file = request.files.get('file')
        email = request.form.get('email', '').strip()

        if sequence == '' and (file is None or file.filename == ''):
            return 'No fasta sequence was uploaded', 400

        if email and not re.match(r"[^@]+@[^@]+\.[^@]+", email):
            return 'Invalid email address format', 400

        # ── Validate & fix FASTA ─────────────────────────────────────────
        if file and file.filename != '':
            filename = secure_filename(file.filename)
            raw_content = file.read().decode('utf-8', errors='replace')
        else:
            filename = 'sequence.fasta'
            raw_content = sequence

        validation = validate_and_fix_fasta(raw_content)

        if not validation['valid']:
            error_detail = ' | '.join(validation['errors'])
            app.logger.warning(f"FASTA validation failed: {error_detail}")
            return render_template('error.html', error_message=f"Invalid FASTA input: {error_detail}"), 400

        # Use the (possibly corrected) content from here on
        content = validation['fixed_content']
        # ─────────────────────────────────────────────────────────────────

        job_id = str(uuid.uuid4())
        print('Job ID:', job_id, flush=True)
        tmp_directory = app.config['TMP_DIR']
        os.makedirs(os.path.join(tmp_directory, job_id))

        status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
        with open(status_file, 'w') as f:
            f.write('queued')

        file_path = os.path.join(tmp_directory, job_id, filename)
        with open(file_path, 'w') as f:
            f.write(content)

        # Log any auto-fixes so they appear in the job log
        if validation['warnings']:
            log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
            with open(log_file, 'w') as f:
                for w in validation['warnings']:
                    f.write(f"[AUTO-FIX] {w}\n")

        metadata = {
            'filename': filename,
            'submission_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'email': email if email else None,
            'fasta_warnings': validation['warnings'],
        }
        metadata_file = os.path.join(tmp_directory, job_id, 'metadata.json')
        with open(metadata_file, 'w') as f:
            json.dump(metadata, f)

        with app.queue_lock:
            app.queued_jobs.append((job_id, filename, datetime.now()))
            queue_position = len(app.queued_jobs)

            log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
            with open(log_file, 'a') as f:
                f.write(f"Job {job_id} added to queue at position {queue_position} on "
                        f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"Current active jobs: {len(app.active_jobs)}/{app.max_concurrent_jobs}\n")
                f.write(f"Total jobs in queue: {len(app.queued_jobs)}\n")
                if queue_position > 1:
                    f.write(f"Estimated wait time: ~{(queue_position - 1) * 15} minutes\n")
                else:
                    f.write("Your job will start as soon as a processing slot is available.\n")
                if email:
                    f.write(f"Email notification will be sent to {email} when the job is completed.\n")

        return redirect(url_for('results', job_id=job_id))


    @app.route('/api/validate_fasta', methods=['POST'])
    def api_validate_fasta():
        """
        Client-side pre-validation endpoint.
        Accepts JSON  { "content": "<fasta string>" }
        or multipart  file field named 'file'.
        Returns validation result so the UI can warn the user before submission.
        """
        content = None
        if request.is_json:
            content = request.get_json().get('content', '')
        elif 'file' in request.files:
            content = request.files['file'].read().decode('utf-8', errors='replace')
        else:
            content = request.form.get('content', '')

        if not content:
            return jsonify({'valid': False, 'errors': ['No content provided.'],
                            'warnings': [], 'record_count': 0, 'fixed': False})

        # No size cap needed — sequence count is limited to MAX_SEQUENCES
        result = validate_and_fix_fasta(content)
        result.pop('fixed_content', None)
        return jsonify(result)

    # Add other routes...
    @app.route('/results/<job_id>', methods=['GET'])
    def results(job_id):
        tmp_directory = app.config['TMP_DIR']
        status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
        log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
        summary_file = os.path.join(tmp_directory, job_id, 'summary.json')
        
        # Default values
        status = 'pending'
        log_content = []
        summary_data = None
        
        # Get current status
        if os.path.exists(status_file):
            with open(status_file, 'r') as f:
                status = f.read().strip()
        
        # Get log content
        if os.path.exists(log_file):
            with open(log_file, 'r') as f:
                log_content = f.readlines()
                log_content = [line.strip() for line in log_content]
        
        # Get summary data if job is finished
        if status == 'finished' and os.path.exists(summary_file):
            try:
                with open(summary_file, 'r') as f:
                    summary_data = json.load(f)
            except json.JSONDecodeError:
                summary_data = None
        
        return render_template(
            'results.html', 
            job_id=job_id,
            status=status,
            log_content=log_content,
            summary=summary_data
        )

    @app.route('/job_status/<job_id>', methods=['GET'])
    def job_status(job_id):
        """Return the current job status and progress without using sockets"""
        tmp_directory = app.config['TMP_DIR']
        status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
        log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
        summary_file = os.path.join(tmp_directory, job_id, 'summary.json')
        
        # Default response
        response = {
            'status': 'pending',
            'progress': 0,
            'log_lines': [],
            'summary': None,
            'queue_position': None,
            'estimated_start': None,
            'active_since': None,
            'total_queue': None
        }
        
        # Check status
        if os.path.exists(status_file):
            with open(status_file, 'r') as f:
                status = f.read().strip()
                response['status'] = status
                
                if status == 'queued':
                    response['progress'] = 0
                    
                    # Get queue information
                    with app.queue_lock:
                        for i, (queued_job_id, _, enqueue_time) in enumerate(app.queued_jobs):
                            if queued_job_id == job_id:
                                response['queue_position'] = i + 1
                                wait_minutes = i * 15
                                est_start = datetime.now().timestamp() + (wait_minutes * 60)
                                response['estimated_start'] = est_start
                                break
                        
                        response['total_queue'] = len(app.queued_jobs)
                    
                elif status == 'running':
                    response['progress'] = 50
                    with app.queue_lock:
                        if job_id in app.active_jobs:
                            response['active_since'] = app.active_jobs[job_id].timestamp()
                    
                elif status == 'finished':
                    response['progress'] = 100
        
        # Get log lines
        if os.path.exists(log_file):
            with open(log_file, 'r') as f:
                log_lines = f.readlines()
                response['log_lines'] = log_lines[-10:]
        
        # Get summary data if finished
        if response['status'] == 'finished' and os.path.exists(summary_file):
            try:
                with open(summary_file, 'r') as f:
                    response['summary'] = json.load(f)
            except json.JSONDecodeError:
                response['summary'] = None
        
        return jsonify(response)
    def _placement_file(job_id, query, tree_id, filename):
        """Path of a file in a placement result folder, or None if it is missing or the request is malformed."""
        parts = [job_id, query, tree_id]
        if any((not part) or '/' in part or '\\' in part or part in ('.', '..') for part in parts):
            return None
        base = os.path.realpath(app.config['TMP_DIR'])
        folder = os.path.realpath(os.path.join(base, *parts))
        if not folder.startswith(base + os.sep) or not os.path.isfile(os.path.join(folder, filename)):
            return None
        return folder, filename

    @app.route('/download/aligned_query/<job_id>/<query>/<tree_id>')
    def download_aligned_query(job_id, query, tree_id):
        """The query sequence aligned to the reference alignment of a tree."""
        found = _placement_file(job_id, query, tree_id, f'{query}_al.fa')
        if not found:
            return "Aligned query not found", 404
        return send_from_directory(found[0], found[1], as_attachment=True)

    @app.route('/download/placement/<job_id>/<query>/<tree_id>')
    def download_placement(job_id, query, tree_id):
        """The placement result (.jplace) of a query on a tree."""
        found = _placement_file(job_id, query, tree_id, 'epa_result.jplace')
        if not found:
            return "Placement file not found", 404
        return send_from_directory(found[0], found[1], as_attachment=True)

    # The new tree viewer (templates/tree_v2.html) is the default. The previous page stays under
    # /jplace_render_legacy for one release; /jplace_v2 is the old preview address, kept for links.
    @app.route('/jplace_render_legacy', endpoint='jplace_render_legacy')
    @app.route('/jplace_v2', endpoint='jplace_render_v2')
    @app.route('/jplace_render.html')
    def jplace_render():
        use_v2 = not request.path.startswith('/jplace_render_legacy')
        jobId = request.args.get('jobId')
        query = request.args.get('query')
        treeId = request.args.get('treeId')
        
        try:
            # Import database functions
            from .db import get_dataset_by_id
            
            # Get dataset information using the treeId
            dataset = get_dataset_by_id(treeId)
            
            if not dataset:
                app.logger.error(f"Dataset with ID '{treeId}' not found")
                return render_template('error.html', error_message=f"Dataset with ID '{treeId}' not found"), 404
            
            # Get file paths from the dataset record
            database_dir = app.config['DATABASE_DIR']
            tmp_directory = app.config['TMP_DIR']
            
            # Construct the jplace file path
            file_path = os.path.join(tmp_directory, jobId, query, treeId, 'epa_result.jplace')
            
            # Check if jplace file exists
            if not os.path.exists(file_path):
                app.logger.error(f"Jplace file not found: {file_path}")
                return render_template('error.html', error_message=f"Jplace file not found"), 404
            
            # Read the jplace file content
            with open(file_path, 'r') as file:
                jplace_content = file.read()
            
            app.logger.info(f"Reading jplace file: {file_path}")
            app.logger.info(f"Jplace content length: {len(jplace_content)}")
            
            # Get metadata file path from dataset
            metadata_link = dataset['metadata_file']
            metadata_columns = dataset['metadata_columns']
            datasetDescr = dataset['description']
            source = dataset['source']
            cite = dataset.get('cite', None)
            rooting_method = dataset.get('tree_rooting_method', None)
            
            if not metadata_link:
                app.logger.error("No metadata file path found in dataset")
                return render_template('error.html', error_message="Dataset has no metadata file information"), 404
            
            # Read metadata
            metadata_path = os.path.join(database_dir, metadata_link)
            
            if not os.path.exists(metadata_path):
                app.logger.error(f"Metadata file not found: {metadata_path}")
                return render_template('error.html', error_message=f"Metadata file not found: {metadata_link}"), 404
            
            app.logger.info(f"Reading metadata file: {metadata_path}")
            df = pd.read_csv(metadata_path, sep='\t')
            metadata_json = df.to_json(orient='records')
            
            app.logger.info(f"Metadata loaded: {len(df)} rows, {len(df.columns)} columns")

            # --- Build bootstrap mapping (original tree → jplace edges) ---
            bootstrap_mapping_json = '{}'
            tree_link = dataset.get('tree_file', '')
            if tree_link:
                orig_tree_path = os.path.join(database_dir, tree_link)
                if os.path.exists(orig_tree_path):
                    try:
                        with open(orig_tree_path, 'r') as tf:
                            orig_tree_nwk = tf.read().strip()
                        jplace_obj = json.loads(jplace_content)
                        jplace_tree_str = jplace_obj.get('tree', '')
                        if orig_tree_nwk and jplace_tree_str:
                            bs_map = build_bootstrap_mapping(orig_tree_nwk, jplace_tree_str)
                            if bs_map:
                                bootstrap_mapping_json = json.dumps(bs_map)
                                app.logger.info(f"Bootstrap mapping: {len(bs_map)} edges mapped")
                    except Exception as bse:
                        app.logger.warning(f"Bootstrap mapping failed: {bse}")

            return render_template('tree_v2.html' if use_v2 else 'jplace_render.html',
                             dataset_id=treeId,
                             default_tip_label=dataset.get('default_tip_label'),
                             structure_images=find_structure_images(df) if use_v2 else None,
                             tree_model=dataset.get('tree_model'),
                             placement={'jobId': jobId, 'query': query, 'treeId': treeId},
                             nwk_data=jplace_content, 
                             metadata=metadata_json, 
                             metadata_list=metadata_columns, 
                             datasetDescr=datasetDescr,
                             rooting_method=rooting_method,
                             superfamily_name=dataset['superfamily_name'],
                             superfamily_hmm_names=dataset.get('superfamily_hmm_names', []),
                             ec_numbers=dataset.get('ec_numbers', []),
                             pfams=dataset.get('pfams', []),
                             cog_category=dataset.get('cog_category', []),
                             dataset_name=dataset['dataset_name'],
                             source=source,
                             cite=cite,
                             bootstrap_mapping=bootstrap_mapping_json)
        
        except Exception as e:
            app.logger.error(f"Error in jplace_render: {e}", exc_info=True)
            return render_template('error.html', error_message=f"Error loading jplace data: {str(e)}"), 500

    @app.route('/healthcheck')
    def healthcheck():
        return jsonify({"status": "ok", "timestamp": datetime.now().isoformat()})

    # Add other routes...
    @app.route('/tutorial',methods=['POST','GET'])
    def tutorial():
        return render_template('tutorial.html')

    @app.route('/upload',methods=['POST','GET'])
    def upload_dataset():
        if request.method == 'POST':
            try:
                print(f"POST request received for upload!")
                print(f"Request form data: {dict(request.form)}")
                print(f"Request files: {dict(request.files)}")
                
                # Get upload folder from config
                upload_folder = app.config.get('UPLOAD_FOLDER')
                if not upload_folder:
                    print("UPLOAD_FOLDER not set in config, using TMP_DIR/uploads")
                    upload_folder = os.path.join(app.config['TMP_DIR'], 'uploads')
                
                print(f"Upload folder: {upload_folder}")
                
                # Create upload directory if it doesn't exist
                os.makedirs(upload_folder, exist_ok=True)
                print(f"Upload directory created/exists: {os.path.exists(upload_folder)}")
                
                # Generate unique dataset ID first (needed for file renaming)
                dataset_id = f"T{datetime.now().strftime('%y%m%d%H%M%S')}"
                
                # Process uploaded files - rename with submission ID
                uploaded_files = {}
                file_mappings = {
                    'tree_file': ('tree', '.nwk'),
                    'metadata_file': ('metadata', '.tsv'), 
                    'alignment_file': ('alignment', '.fasta'),
                    'hmm_file': ('hmm', '.hmm'),
                    'iqtree_file': ('iqtree', '.iqtree')
                }
                
                for form_field, (file_type, extension) in file_mappings.items():
                    files = request.files.getlist(form_field)
                    for file in files:
                        if file and file.filename:
                            # Create new filename with submission ID
                            new_filename = f"{dataset_id}_{file_type}{extension}"
                            filepath = os.path.join(upload_folder, new_filename)
                            file.save(filepath)
                            uploaded_files[file_type] = new_filename
                            print(f"Uploaded {file_type} file saved as: {filepath}")
                            app.logger.info(f"Uploaded {file_type} file saved as: {filepath}")
                
                # Get form data
                form_data = request.form.to_dict()
                app.logger.info(f"Form data received: {form_data}")
                
                # Parse evolutionary model
                evolutionary_model = ""
                model_input_type = form_data.get('model_input_type', 'text')
                
                if model_input_type == 'text':
                    evolutionary_model = form_data.get('evolutionary_model_text', '').strip()
                elif model_input_type == 'file' and 'iqtree' in uploaded_files:
                    # Parse evolutionary model from IQ-TREE file
                    iqtree_path = os.path.join(upload_folder, uploaded_files['iqtree'])
                    try:
                        with open(iqtree_path, 'r') as f:
                            for line in f:
                                if "Best-fit model according to BIC:" in line:
                                    # Extract model after "BIC: "
                                    model_part = line.split("Best-fit model according to BIC:")[1].strip()
                                    evolutionary_model = model_part
                                    print(f"Extracted evolutionary model from IQ-TREE: {evolutionary_model}")
                                    break
                                elif "Best-fit model according to AIC:" in line and not evolutionary_model:
                                    # Fallback to AIC if BIC not found
                                    model_part = line.split("Best-fit model according to AIC:")[1].strip()
                                    evolutionary_model = model_part
                                    print(f"Extracted evolutionary model from IQ-TREE (AIC): {evolutionary_model}")
                    except Exception as e:
                        print(f"Error parsing IQ-TREE file: {e}")
                        evolutionary_model = "Could not parse IQ-TREE file"
                
                print(f"Final evolutionary model: {evolutionary_model}")
                
                # Parse metadata columns if provided
                metadata_columns = []
                if 'metadata_columns' in form_data and form_data['metadata_columns']:
                    metadata_columns = [col.strip() for col in form.data['metadata_columns'].split(',') if col.strip()]
                
                # Parse HMM names if provided
                hmm_names = []
                if 'hmm_name' in form_data and form.data['hmm_name']:
                    hmm_names = [hmm.strip() for hmm in form.data['hmm_name'].split(',') if hmm.strip()]
                
                # Create structured JSON according to your schema
                dataset_entry = {
                    "name": form_data.get('dataset_name', ''),
                    "id": dataset_id,
                    "description": form.data.get('dataset_description', ''),  # Fixed field name
                    "tree": uploaded_files.get('tree', ''),
                    "metadata": uploaded_files.get('metadata', ''),
                    "sequences": uploaded_files.get('sequences', ''),
                    "metadata_columns": metadata_columns,
                    "N_proteins": int(form.data.get('n_proteins', 0)) if form.data.get('n_proteins', '').isdigit() else 0,
                    "N_characterized": int(form.data.get('n_characterized', 0)) if form.data.get('n_characterized', '').isdigit() else 0,
                    "N_np_val": int(form.data.get('n_np_val', 0)) if form.data.get('n_np_val', '').isdigit() else 0,
                    "N_np_pred": int(form.data.get('n_np_pred', 0)) if form.data.get('n_np_pred', '').isdigit() else 0,
                    "alignment": uploaded_files.get('alignment', ''),
                    "evolutionary_model": evolutionary_model,  # New field
                    "source": form.data.get('source', 'user_submitted'),
                    "cite": {
                        "name": form.data.get('authors', ''),  # Fixed field name
                        "doi": form.data.get('paper_link', '')  # Fixed field name
                    },
                    "data_type": form.data.get('data_type', 'protein'),
                    "reviewed": form.data.get('reviewed', 'no')
                }
                
                superfamily_name = form.data.get('superfamily', 'other')
                
                # Create the full structure
                submission_data = {
                    "superfamilies": [
                        {
                            "name": superfamily_name,
                            "hmm_name": hmm_names,
                            "datasets": [dataset_entry]
                        }
                    ],
                    "submission_metadata": {
                        "submission_time": datetime.now().isoformat(),
                        "submitter_email": form.data.get('email', ''),  # Fixed field name
                        "submitter_name": form.data.get('authors', ''),  # Fixed field name
                        "upload_folder": upload_folder
                    }
                }
                
                # Save individual submission JSON file (no locking needed)
                individual_submission_file = os.path.join(upload_folder, f'submission_{dataset_id}.json')
                
                # Create complete submission data for individual file
                individual_submission = {
                    "submission_id": dataset_id,
                    "submission_time": datetime.now().isoformat(),
                    "superfamily": {
                        "name": superfamily_name,
                        "hmm_name": hmm_names,
                        "dataset": dataset_entry
                    },
                    "submitter": {
                        "email": form.data.get('email', ''),
                        "name": form.data.get('authors', ''),
                        "paper_link": form.data.get('paper_link', '')
                    },
                    "files": {
                        "upload_folder": upload_folder,
                        "uploaded_files": uploaded_files
                    }
                }
                
                # Save individual submission file
                with open(individual_submission_file, 'w') as f:
                    json.dump(individual_submission, f, indent=2)
                
                print(f"Successfully saved individual submission to: {individual_submission_file}")
                print(f"File exists after save: {os.path.exists(individual_submission_file)}")
                app.logger.info(f"Individual submission saved: {individual_submission_file}")
                app.logger.info(f"Dataset submission saved with ID: {dataset_id}")

                # Send admin notification email
                try:
                    admin_email = app.config.get('ADMIN_EMAIL', '')
                    if admin_email:
                        admin_script = os.path.join(
                            os.path.dirname(os.path.abspath(__file__)), '..', 'send_admin_notification.sh'
                        )
                        if os.path.isfile(admin_script):
                            submission_time_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            subprocess.run(
                                ['/bin/bash', admin_script,
                                 admin_email,
                                 dataset_id,
                                 dataset_entry.get('name', ''),
                                 form_data.get('authors', ''),
                                 form_data.get('email', ''),
                                 superfamily_name,
                                 submission_time_iso],
                                check=False
                            )
                            app.logger.info(f"Admin notification sent to {admin_email} for submission {dataset_id}")
                        else:
                            app.logger.warning(f"Admin notification script not found: {admin_script}")
                    else:
                        app.logger.warning("ADMIN_EMAIL not configured; skipping admin notification")
                except Exception as notify_err:
                    app.logger.error(f"Failed to send admin notification: {notify_err}")

                # Format submission time for display
                submission_time = datetime.now().strftime("%B %d, %Y at %I:%M %p")
                
                # Get file list for display
                file_list = []
                for file_type, filename in uploaded_files.items():
                    file_list.append({"type": file_type, "name": filename})
                
                return render_template('dataset_uploaded.html', 
                                     dataset_id=dataset_id,
                                     dataset_name=dataset_entry['name'],
                                     email=form.data.get('email', ''),
                                     evolutionary_model=evolutionary_model,
                                     uploaded_files=file_list,
                                     submission_time=submission_time)
                
            except Exception as e:
                app.logger.error(f"Error processing upload: {e}", exc_info=True)
                return render_template('upload.html', 
                                     error=f"Upload failed: {str(e)}",
                                     superfamilies=app.DB_STRUCTURE['superfamilies'] if app.DB_STRUCTURE else [])
        
        # GET request - show upload form
        if app.DB_STRUCTURE is None:
            from .db import get_db_structure
            app.DB_STRUCTURE = get_db_structure()
        superfamilies = app.DB_STRUCTURE['superfamilies']
        superfamilies.append({'name': 'other'})
        return render_template('upload.html', superfamilies=superfamilies)

    @app.route('/get_file',methods=['POST','GET'])
    def get_file():
        the_file = request.args.get('filename')
        return send_from_directory('database', the_file)

    @app.route('/admin/submissions')
    def list_submissions():
        """Admin route to list all submissions"""
        try:
            upload_folder = app.config.get('UPLOAD_FOLDER')
            if not upload_folder:
                upload_folder = os.path.join(app.config['TMP_DIR'], 'uploads')
            
            submissions = []
            if os.path.exists(upload_folder):
                # Find all submission JSON files
                for filename in os.listdir(upload_folder):
                    if filename.startswith('submission_') and filename.endswith('.json'):
                        filepath = os.path.join(upload_folder, filename)
                        try:
                            with open(filepath, 'r') as f:
                                submission_data = json.load(f)
                                submissions.append({
                                    'filename': filename,
                                    'id': submission_data.get('submission_id', 'Unknown'),
                                    'time': submission_data.get('submission_time', 'Unknown'),
                                    'dataset_name': submission_data.get('superfamily', {}).get('dataset', {}).get('name', 'Unknown'),
                                    'superfamily': submission_data.get('superfamily', {}).get('name', 'Unknown'),
                                    'submitter': submission_data.get('submitter', {}).get('name', 'Unknown'),
                                    'email': submission_data.get('submitter', {}).get('email', 'Unknown')
                                })
                        except (json.JSONDecodeError, FileNotFoundError) as e:
                            app.logger.error(f"Error reading submission file {filename}: {e}")
            
            # Sort by submission time (newest first)
            submissions.sort(key=lambda x: x['time'], reverse=True)
            
            return jsonify({
                'status': 'success',
                'submissions': submissions,
                'total_count': len(submissions)
            })
            
        except Exception as e:
            app.logger.error(f"Error listing submissions: {e}", exc_info=True)
            return jsonify({
                'status': 'error',
                'message': str(e)
            }), 500

    # Add more routes as needed...
    @app.route('/debug_hmm')
    def debug_hmm():
        """Temporary debug endpoint to check HMM names in database"""
        try:
            from .db import query_db
            
            # Check what's actually in the superfamily_hmm_names column
            raw_results = query_db("""
                SELECT superfamily_hmm_names, COUNT(*) as count 
                FROM datasets 
                WHERE superfamily_hmm_names IS NOT NULL 
                AND superfamily_hmm_names != '[]'
                AND superfamily_hmm_names != ''
                GROUP BY superfamily_hmm_names
                LIMIT 10
            """)
            
            # Also check if the column exists and what values it has
            sample_data = query_db("""
                SELECT superfamily_hmm_names 
                FROM datasets 
                WHERE superfamily_hmm_names IS NOT NULL 
                LIMIT 5
            """)
            
            return jsonify({
                'status': 'success',
                'grouped_hmm_data': [dict(row) for row in raw_results],
                'sample_hmm_data': [dict(row) for row in sample_data],
                'total_records': len(raw_results)
            })
            
        except Exception as e:
            return jsonify({
                'status': 'error',
                'error': str(e)
            }), 500
    @app.route('/admin/clear_all_jobs')
    def clear_all_jobs():
        """Manually clear all active and queued jobs"""
        try:
            with app.queue_lock:
                active_count = len(app.active_jobs)
                queued_count = len(app.queued_jobs)
                
                # Clear all jobs
                app.active_jobs.clear()
                app.queued_jobs.clear()
                
                return jsonify({
                    'status': 'success',
                    'message': f'Cleared {active_count} active jobs and {queued_count} queued jobs',
                    'active_jobs_cleared': active_count,
                    'queued_jobs_cleared': queued_count,
                    'current_active': len(app.active_jobs),
                    'current_queued': len(app.queued_jobs)
                })
                
        except Exception as e:
            return jsonify({
                'status': 'error',
                'message': f'Error clearing jobs: {str(e)}'
            }), 500

    @app.route('/admin/job_status')
    def admin_job_status():
        """Check current job status"""
        with app.queue_lock:
            return jsonify({
                'active_jobs': len(app.active_jobs),
                'active_job_ids': list(app.active_jobs.keys()),
                'queued_jobs': len(app.queued_jobs),
                'queued_job_ids': [job[0] for job in app.queued_jobs],
                'max_concurrent': app.max_concurrent_jobs
            })
    @app.route('/admin/fix_stuck_jobs')
    def fix_stuck_jobs():
        """Mark all active jobs as failed and clear the queue"""
        try:
            tmp_directory = app.config['TMP_DIR']
            fixed_jobs = []
            
            with app.queue_lock:
                # Fix active jobs
                for job_id in list(app.active_jobs.keys()):
                    # Update status file
                    status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
                    log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
                    
                    if os.path.exists(os.path.dirname(status_file)):
                        with open(status_file, 'w') as f:
                            f.write('failed')
                        
                        with open(log_file, 'a') as f:
                            f.write(f"ERROR: Job manually marked as failed due to stuck container at {datetime.now()}\n")
                        
                        fixed_jobs.append(job_id)
                
                # Clear all jobs from memory
                active_count = len(app.active_jobs)
                queued_count = len(app.queued_jobs)
                app.active_jobs.clear()
                app.queued_jobs.clear()
                
                return jsonify({
                    'status': 'success',
                    'message': f'Fixed {len(fixed_jobs)} stuck jobs, cleared {active_count} active and {queued_count} queued jobs',
                    'fixed_job_ids': fixed_jobs,
                    'active_jobs_cleared': active_count,
                    'queued_jobs_cleared': queued_count
                })
                
        except Exception as e:
            return jsonify({
                'status': 'error',
                'message': f'Error fixing jobs: {str(e)}'
            }), 500

def register_socketio_events(socketio, app):
    """Register SocketIO events"""
    
    @socketio.on('connect')
    def handle_connect():
        emit('status_update', {'status': 'Connected'})

    @socketio.on('request_status')
    def handle_request_status(data):
        job_id = data['job_id']
        read_updates(job_id, app)

def read_updates(job_id, app):
    """Read updates for a job"""
    tmp_directory = app.config['TMP_DIR']
    log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
    status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
    last_position = 0
    json_data_emitted = False

    while True:
        status = read_status(status_file)

        if not os.path.exists(log_file):
            time.sleep(1)
            continue

        with open(log_file, 'r') as f:
            for _ in range(last_position):
                next(f)
            
            for line in f:
                app.socketio.emit('status_update', {'status': status, 'updates': line.strip()})
                print("emitting update:", line.strip())
                last_position += 1

        time.sleep(1)
        if status == 'finished' and not json_data_emitted:
            with open(log_file, 'r') as f:
                new_data = f.read()
                if new_data:
                    lines = new_data.splitlines()
                    for line in lines[last_position:]:
                        app.socketio.emit('status_update', {'status': status, 'updates': line.strip()})
                        
            json_file_path = os.path.join(tmp_directory, job_id, 'summary.json')
            if os.path.exists(json_file_path):
                with open(json_file_path, 'r') as f:
                    row_data_json = f.read()
                    app.socketio.emit('json_data', {'row_data_json': row_data_json}) 
                    json_data_emitted = True
            break

def read_status(status_file):
    if not os.path.exists(status_file):
        time.sleep(10)
    with open(status_file, 'r') as f:
        return f.read().strip()

def is_fasta(content):
    """Check if the content is in FASTA format using Biopython."""
    try:
        fasta_io = StringIO(content)
        records = list(SeqIO.parse(fasta_io, "fasta"))
        return len(records) > 0
    except Exception:
        return False


def validate_and_fix_fasta(content):
    """
    Validate FASTA content, fix common formatting issues, and return
    detailed diagnostics.

    Returns a dict:
    {
        'valid': bool,
        'fixed_content': str,
        'warnings': [str],
        'errors': [str],
        'record_count': int,
        'fixed': bool
    }
    """
    warnings = []
    errors = []
    fixed = False

    if not content or not content.strip():
        return {
            'valid': False,
            'fixed_content': content,
            'warnings': [],
            'errors': ['Input is empty.'],
            'record_count': 0,
            'fixed': False,
        }

    # ── Fix 1: space between '>' and sequence ID ─────────────────────────
    fixed_lines = []
    for line in content.splitlines():
        if line.startswith('> '):
            fixed_lines.append('>' + line[2:].lstrip())
            fixed = True
        else:
            fixed_lines.append(line)

    if fixed:
        warnings.append(
            'Space detected between ">" and sequence ID in one or more headers '
            '(e.g. "> seq1"). This has been corrected automatically.'
        )

    fixed_content = '\n'.join(fixed_lines)

    # ── Fix 2: Windows line endings ──────────────────────────────────────
    if '\r\n' in fixed_content or '\r' in fixed_content:
        fixed_content = fixed_content.replace('\r\n', '\n').replace('\r', '\n')
        warnings.append('Windows-style line endings (CRLF) were detected and converted to Unix (LF).')
        fixed = True

    # ── Check: header-like line without leading '>' ──────────────────────
    # If user pasted a sequence with a header line but forgot to prepend '>',
    # detect it and inform them to add '>' (except when it's a single raw sequence).
    lines = fixed_content.splitlines()
    has_header_line = any(l.strip().startswith('>') for l in lines)
    if not has_header_line and len(lines) > 1:
        for i in range(len(lines) - 1):
            line = lines[i].strip()
            next_line = lines[i + 1].strip() if i + 1 < len(lines) else ''
            if not line or not next_line:
                continue
            # next_line looks like a sequence (letters, * or -)
            next_seq = re.sub(r"\s+", "", next_line).upper()
            if re.match(r'^[A-Z\*\-]+$', next_seq):
                # line looks non-sequence (contains spaces or punctuation) and may be a header
                line_no_spaces = re.sub(r"\s+", "", line)
                if not re.match(r'^[A-Z\*\-]+$', line_no_spaces):
                    errors.append(
                        "It looks like you pasted a sequence with a header line, but header lines must start with '>' at the beginning of the line. "
                        "If you're submitting a single protein sequence without a header, paste only the sequence. "
                        "To include a header, prepend '>' to the header line."
                    )
                    return {
                        'valid': False,
                        'fixed_content': fixed_content,
                        'warnings': warnings,
                        'errors': errors,
                        'record_count': 0,
                        'fixed': fixed,
                    }

    # ── Parse with Biopython ─────────────────────────────────────────────
    # Helper to detect a raw protein sequence (no FASTA header)
    def _is_raw_protein_sequence(txt, max_len=2000):
        seq = re.sub(r"\s+", "", txt).upper()
        if not seq:
            return False, seq
        if len(seq) > max_len:
            return False, seq
        allowed = set('ACDEFGHIKLMNPQRSTVWYBXZJUO*-')
        non_aa = set(seq) - allowed
        return (len(non_aa) == 0), seq

    try:
        records = list(SeqIO.parse(StringIO(fixed_content), "fasta"))
    except Exception as e:
        # If parsing fails, check whether the input is a single raw protein
        is_raw, seq = _is_raw_protein_sequence(fixed_content)
        if is_raw:
            # Add artificial header and re-parse
            warnings.append(
                'Input appears to be a single raw protein sequence without a FASTA header. '
                'An artificial header ">seq1" was added automatically.'
            )
            # Wrap sequence at 60 chars per FASTA convention
            wrapped = '\n'.join([seq[i:i+60] for i in range(0, len(seq), 60)])
            fixed_content = f">seq1\n{wrapped}\n"
            fixed = True
            try:
                records = list(SeqIO.parse(StringIO(fixed_content), "fasta"))
            except Exception as e2:
                errors.append(f'Could not parse FASTA content after adding artificial header: {str(e2)}')
                return {
                    'valid': False,
                    'fixed_content': fixed_content,
                    'warnings': warnings,
                    'errors': errors,
                    'record_count': 0,
                    'fixed': fixed,
                }
        else:
            errors.append(f'Could not parse FASTA content: {str(e)}')
            return {
                'valid': False,
                'fixed_content': fixed_content,
                'warnings': warnings,
                'errors': errors,
                'record_count': 0,
                'fixed': fixed,
            }

    if not records:
        # Maybe the user submitted a single raw sequence without a header
        is_raw, seq = _is_raw_protein_sequence(fixed_content)
        if is_raw:
            warnings.append(
                'Input appears to be a single raw protein sequence without a FASTA header. '
                'An artificial header ">seq1" was added automatically.'
            )
            wrapped = '\n'.join([seq[i:i+60] for i in range(0, len(seq), 60)])
            fixed_content = f">seq1\n{wrapped}\n"
            fixed = True
            records = list(SeqIO.parse(StringIO(fixed_content), "fasta"))
        else:
            errors.append(
                'No valid FASTA records found. '
                'Make sure each sequence starts with a header line beginning with ">".'
            )
            return {
                'valid': False,
                'fixed_content': fixed_content,
                'warnings': warnings,
                'errors': errors,
                'record_count': 0,
                'fixed': fixed,
            }

    # ── Per-record checks ────────────────────────────────────────────────
    seen_ids = {}
    for i, record in enumerate(records, start=1):
        if record.id in ('', '<unknown id>'):
            errors.append(
                f'Record #{i} has an unparseable or empty sequence ID. '
                f'Check the header line for unusual characters.'
            )

        if record.id in seen_ids:
            warnings.append(
                f'Duplicate sequence ID "{record.id}" found '
                f'(records #{seen_ids[record.id]} and #{i}). '
                f'This may cause unexpected results.'
            )
        else:
            seen_ids[record.id] = i

        seq_str = str(record.seq).upper()
        non_aa = set(seq_str) - set('ACDEFGHIKLMNPQRSTVWYBXZJUO*-')
        if non_aa:
            errors.append(
                f'Record "{record.id}" contains unexpected characters: '
                f'{", ".join(sorted(non_aa))}. '
                f'Only protein (amino acid) sequences are accepted.'
            )

        if len(record.seq) == 0:
            errors.append(f'Record "{record.id}" has an empty sequence.')

    # ── Sequence count limit ─────────────────────────────────────────────
    if len(records) > MAX_SEQUENCES:
        errors.append(
            f'Too many sequences ({len(records)}). '
            f'Please submit {MAX_SEQUENCES} or fewer sequences at a time.'
        )

    valid = len(errors) == 0
    return {
        'valid': valid,
        'fixed_content': fixed_content,
        'warnings': warnings,
        'errors': errors,
        'record_count': len(records),
        'fixed': fixed,
    }


def job_processor(app):
    """Process jobs from the queue when slots are available."""
    
    while True:
        # Check if we can process more jobs
        with app.queue_lock:
            can_process = len(app.active_jobs) < app.max_concurrent_jobs and app.queued_jobs
            
            if can_process:
                # Get the next job from the queue
                job_id, filename, _ = app.queued_jobs.pop(0)
                
                # Mark job as active
                app.active_jobs[job_id] = datetime.now()
                
                # Update status file to show job is running
                tmp_directory = app.config['TMP_DIR']
                status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
                with open(status_file, 'w') as f:
                    f.write('running')
                
                # Log the start of processing
                log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
                with open(log_file, 'a') as f:
                    f.write(f"Job moved from queue to processing at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                    
                # Start a thread for this job
                thread = threading.Thread(
                    target=process_job,
                    args=(job_id, filename, app)
                )
                thread.daemon = True
                thread.start()
                
                print(f"Started job {job_id}. Active jobs: {len(app.active_jobs)}", flush=True)
        
        # Wait a bit before checking again
        time.sleep(1)

def process_job(job_id, filename, app):
    """Process a job and mark it as complete when done."""
    
    try:
        tmp_directory = app.config['TMP_DIR']
        database_dir = app.config['DATABASE_DIR']
        
        # Run the original background thread logic
        print('Running job ', job_id, flush=True)
        print("Before subprocess.Popen", flush=True)
        
        process = subprocess.Popen(
            ['docker', 'run', '--rm', '--user', f"{os.getuid()}:{os.getgid()}",
            # '--memory','8g', '--cpus','4', \
            '--name', job_id, '-v', f'{os.path.abspath(database_dir)}:/app/data', 
            '-v', f"{os.path.abspath(os.path.join(tmp_directory, job_id))}:/app/results",
            'phylonap-backend', 'python', '/app/place_enz.py', job_id, filename],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True
        )
        
        # Save logs to file
        log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
        with open(log_file, 'a') as log:
            for line in process.stdout:
                print("process_log ====================", line.strip(), flush=True)
                log.write(line)
                log.flush()

        process.stdout.close()
        return_code = process.wait()

        # Update status based on return code
        status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
        with open(status_file, 'w') as f:
            if return_code == 0:
                f.write('finished')
                
                # Handle email notification...
                try:
                    metadata_file = os.path.join(tmp_directory, job_id, 'metadata.json')
                    if os.path.exists(metadata_file):
                        with open(metadata_file, 'r') as meta_f:
                            metadata = json.load(meta_f)
                            email = metadata.get('email')
                            
                            if email:
                                email_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), '../send_email.sh')
                                
                                if os.path.exists(email_script) and os.path.isfile(email_script):
                                    try:
                                        subprocess.run(['/bin/bash', email_script, email, job_id], check=False)
                                        
                                        with open(log_file, 'a') as log:
                                            log.write(f"Email notification sent to {email}\n")
                                            log.flush()
                                        
                                        print(f"Email notification sent to {email} for job {job_id}", flush=True)
                                    except Exception as e:
                                        print(f"Failed to send email: {str(e)}", flush=True)
                                        with open(log_file, 'a') as log:
                                            log.write(f"ERROR sending email: {str(e)}\n")
                                            log.flush()
                                else:
                                    print(f"Email script not found or not executable: {email_script}", flush=True)
                                    with open(log_file, 'a') as log:
                                        log.write(f"ERROR: Email script not found or not executable: {email_script}\n")
                                        log.flush()
                except Exception as e:
                    print(f"Failed to send email notification: {str(e)}", flush=True)
            else:
                f.write('failed')
                print(f"BACKEND SCRIPT ERROR: Process returned non-zero exit code {return_code}", flush=True)
                
    except Exception as e:
        print(f"Error processing job {job_id}: {e}", flush=True)
        tmp_directory = app.config['TMP_DIR']
        status_file = os.path.join(tmp_directory, job_id, 'output_status.txt')
        with open(status_file, 'w') as f:
            f.write('failed')
        
        log_file = os.path.join(tmp_directory, job_id, 'output_log.txt')
        with open(log_file, 'a') as f:
            f.write(f"ERROR: {str(e)}\n")
    
    finally:
        # Always remove from active jobs when complete
        with app.queue_lock:
            if job_id in app.active_jobs:
                del app.active_jobs[job_id]
                print(f"Completed job {job_id}. Active jobs: {len(app.active_jobs)}", flush=True)

def start_job_processing(app):
    """Start the job processor thread."""
    processor_thread = threading.Thread(target=job_processor, args=(app,))
    processor_thread.daemon = True
    processor_thread.start()
    print("Job processor started", flush=True)
    app.logger.info("Job processor started")

# Create the Flask app using the factory function
app = create_app()

# Initialize database and start job processing only after app creation
# @app.before_first_request
# def initialize_app():
#     """Initialize app components that require app context"""
#     try:
#         # Load database structure
#         app.DB_STRUCTURE = get_db_structure()
#         print(f"Database loaded with {len(app.DB_STRUCTURE['superfamilies'])} superfamilies")
        
#         # Start job processing
#         start_job_processing(app)
        
#     except Exception as e:
#         app.logger.error(f"Error during app initialization: {e}", exc_info=True)
#         # Provide fallback
#         app.DB_STRUCTURE = {'superfamilies': []}

if __name__ == '__main__':
    print("app.config['HOST']", app.config['HOST'])
    print("app.config['PORT']", app.config['PORT'])



