# Catalytic sites filled in by hand

Use `catalytic_sites_template.json` when the sites of a dataset come from a source other
than M-CSA, such as a paper, mutagenesis data or a structure model. Files from M-CSA are
made automatically by `scripts/build_catalytic_sites.py`.

## Steps

1. Copy the template into the dataset's folder, next to its annotation table, and name it after the dataset:
   `datasets/PT012345/PT012345_catalytic.json`, or for a curated dataset `Clavaminate_synthase-like/T000011_catalytic.json`.
2. Fill in the values in `<angle brackets>`. Delete optional lines you don't need, and delete the `_help` fields if you like.
3. Add the alignment columns and check the residues:

   ```bash
   python scripts/build_catalytic_sites.py --db-dir ../PhyloNaP_data/PhyloNaP_database --from PT012345 PT012345
   ```

   The script looks up each residue by its number in the reference's full sequence (`<ID>.fasta`),
   checks that the amino acid there matches, and finds its column in the trimmed alignment.
   It then rewrites the file with `column` and `name` filled in. Residues it can't place are
   printed with the reason and kept under `not_placed`.
4. Open the tree page. The sites appear in the "Catalytic site" section and in the header.

Run step 3 again after editing the file or after the alignment is recomputed. It always
starts from the residue numbers, so earlier columns don't matter.

## What to fill in

| Field | Required | What it is |
|---|---|---|
| `source` | yes | One sentence on where the sites come from. It must not be `M-CSA`: files whose source is M-CSA are overwritten when M-CSA files are rebuilt. |
| `source_label` | yes | A few words for the section title, e.g. `literature` gives "Catalytic site (literature)". |
| `source_url`, `retrieved` | no | A link to the source, and the date. |
| `caveat` | no | A sentence shown under the key, for limits of the evidence. |
| `evidence_types` | no | Names for kinds of evidence, each with the sentence shown on the page ("Evidence: …"). |
| `references[]` | yes | One entry per reference sequence, i.e. a sequence of this dataset whose residues you describe. |
| `references[].tip` | yes | The sequence ID as in the tree and annotation table (e.g. `PE0000362539`). |
| `references[].enzyme_name` | yes | Shown on the page. The part before the first comma is used as the short name. |
| `references[].uniprot`, `mcsa_id`, `ec`, `url`, `note`, `evidence_type` | no | Shown when filled. `url` makes the name a link. |
| `sites[]` | yes | One entry per position. |
| `sites[].evidence[]` | yes | What is known for each reference protein at this position. Give several entries when several references have a residue at the same alignment position. |
| `evidence[].tip` | yes | The reference sequence the residue is in. It must also be listed in `references`. |
| `evidence[].residue` | yes | Three-letter code plus number, numbered on the **full** sequence (the `.fasta` file, not the alignment), e.g. `His103`. |
| `evidence[].resid` | yes | The same number as a plain number, e.g. `103`. |
| `evidence[].roles` | yes | Comma-separated roles, e.g. `metal ligand` or `proton acceptor, proton donor`. Shown in the summary line. |
| `evidence[].note` | no | What the residue does. |
| `evidence[].location`, `evidence_type` | no | Shown when filled. |
| `sites[].site_group` | no | A group shown before the roles, e.g. `metal centre`. |
| `column`, `name`, `catalytic` | — | Leave them out; the script fills them in. |

If you put two residues in one site entry and they don't line up in the alignment, the
script splits them into two positions. If you give them as separate sites and they do line
up, it merges them into one position named after both, e.g. `His550/His544`.

## Filled example

The first position of T000011, His103 of HynE:

```json
{
 "source": "PhyloNaP structural analysis: AlphaFold3 apo pocket + Boltz-1 holo co-folds, anchored on HynE",
 "source_label": "structure models",
 "source_url": "https://mibig.secondarymetabolites.org/repository/BGC0002126/",
 "retrieved": "2026-11-18",
 "evidence_types": {"structure_model_holo": "contact seen in a Boltz co-fold with Fe(II), 2-oxoglutarate and the substrate"},
 "references": [
  {"tip": "PE0000362539", "uniprot": "", "mcsa_id": null,
   "enzyme_name": "HynE, beta-hydroxylase of the hypeptin pathway",
   "ec": [], "url": "https://mibig.secondarymetabolites.org/repository/BGC0002126/"}
 ],
 "sites": [
  {"site_group": "metal centre",
   "evidence": [
    {"tip": "PE0000362539", "uniprot": "", "residue": "His103", "resid": 103, "mcsa_id": null,
     "roles": "metal ligand", "note": "NE2 coordinates the Fe(II) at 2.19 A in the Boltz holo model.",
     "location": "", "evidence_type": "structure_model_holo"}
   ]}
 ]
}
```
