---
name: oplm-antibody-paired
description: "OPLM's paired antibody heavy/light chains: OAS paired, PairedAbNGS (NaturalAntibody) and the lab's internal data, every species, tissue and disease state, human pairs annotated by abstar 1.1.0 against one germline database. Four nested clustering levels (100/99/95/90% identity, one row per cluster with its members) and three eval tiers (random, lineage-excluded, held-out donors) of 25,000 eval and 25,000 test human pairs each, the tiers of the earlier human AbLM corpora. Reach for it to train or evaluate a paired antibody language model."
metadata:
  version: 1.0.0
  tools: datascience@1.2.0
  license: cc-by-nc-4.0
---
# oplm-antibody-paired

Hub: `brineylab/oplm-antibody-paired`, tag `v1.0.0`

OPLM's paired antibody training data (heavy/light pairs), rebuilt at a wider scope than the human AbLM corpora: every species, every tissue (cord blood included), every disease state, antigen-sorted and cultured samples included, with no per-donor cap and no class ceiling. Human pairs are annotated by one tool at one version against one germline database: abstar 1.1.0, database `human` (sha256 `32043e8ebf5b87964366f77d05934977ac0e921ab53b862da29943a70e4c1a7e`). OAS data of every other species keeps OAS's own IgBLAST annotation (`annotator` = `oas-igblast`) and is training data only. Its sibling is `oplm-antibody-unpaired`; a donor held out of one is held out of both. The layout is `oplm-antibody-sequences` 2.0.0's.

**Licence: CC BY-NC 4.0.** Attribute **NaturalAntibody** (PairedAbNGS, naturalantibody.com/paired-ab-ngs) and **OAS** (Olsen, Boyles and Deane, *Protein Science* 2022, [10.1002/pro.4205](https://doi.org/10.1002/pro.4205); Kovaltsuk et al., *J Immunol* 2018).

## Files

```
c100/train/shard-00000.parquet …   one row per 100% cluster
c99/train/ …  c95/train/ …  c90/train/ …
random_eval.parquet   random_test.parquet
lineage_eval.parquet  lineage_test.parquet
donor_eval.parquet    donor_test.parquet
people.parquet  manifest.parquet
```

- **`c{100,99,95,90}/train/`**: one row per MMseqs2 linclust cluster (version 1, amino acids of the variable domain, nested 100 → 99 → 95 → 90). Columns:
  - `sequence_id`, `sequence_heavy` and `sequence_light` (each variable domain's amino acids, FWR1 through FWR4): the cluster's representative, the training row with the least md5 of its key; the levels are nested subsets of one training set;
  - `member_ids`, `member_sequences_heavy`, `member_sequences_light`: every training row in the cluster, the representative first, the rest in `md5(sequence_id)` order;
  - per-row source: `person_id`, `source`, `species`, `annotator` for the representative, and `member_person_ids`, `member_sources`, `member_species`, `member_annotators` aligned with `member_ids`.

  All four folders hold the same training rows, grouped differently. Shards hold up to 1,000,000 rows, row groups of 10,000, zstd; a cluster is never split over shards and rows follow a seeded shuffle, so any subset of shards is a uniform sample of clusters.
- **Held-out files**, 25,000 rows each, columns `sequence_id`, `sequence_heavy`, `locus_heavy`, `cdr_mask_aa_heavy`, `sequence_light`, `locus_light`, `cdr_mask_aa_light`, `person_id`, `source`, `species`, `annotator`. Each `cdr_mask_aa_*` is one digit per residue of its chain's `sequence_*`: `0` framework, `1`, `2`, `3` the CDR.
  - `random`: whole c90 clusters of training donors; no training row shares their c90 cluster.
  - `lineage`: whole heavy-chain lineages of training donors; no training row shares a lineage with them. Lineages are heavy-chain only.
  - `donor`: held-out donors' rows; `eval` from the selection donors and `test` from the reporting donors, listed in `manifest.parquet`.
  The three tiers are exactly the earlier AbLM corpora's paired tiers (campaign cd7aeb4e), matched into this build by nucleotide key. The lineage tier is heavy-chain only; the donor tier's four donors are `hdflujoy` D316135 and D340608 and `sahd` 212-30-0008-0 and 212-30-0003-0.

  Nothing that shares a c100 cluster or a lineage with an eval or test row is in training. Every held-out row is human.
- **`people.parquet`**: one row per person: route, annotator, abstar version, germline database and its sha256, rows in, after the filter and after the within-person dedup, role (`train`, `selection`, `reporting`) and training rows.
- **`manifest.parquet`**: one cell, `manifest`, holding the JSON of every count, taken from the written files and the build's stage records: annotation pins, rows removed by each step, training rows by source, species and annotator, each level's clusters and members, each tier's rows, people and species, and the held-out donors.

## Reading it

```python
from huggingface_hub import snapshot_download
path = snapshot_download("brineylab/oplm-antibody-paired", repo_type="dataset", revision="v1.0.0",
                         allow_patterns=["c90/train/*", "*_eval.parquet", "*_test.parquet", "manifest.parquet"])
```

To drop a source or a species, filter the rows (or the `member_*` lists) on `source` or `species`.

## Recipe

**Source:** the build of branch `flyloft/48961772` of the antibody-corpus-rebuild project (flyloft campaign 48961772), staged under `params.toml`'s `stage` on bcr; it follows campaign cd7aeb4e. Human pairs come from OAS paired, PairedAbNGS (re-downloaded) and the lab's internal paired data (hdoverload, udaseq, sahd, hdflujoy; re-annotated from the original CSVs); a person whose earlier shard matched its routes reuses that shard. OAS paired data of other species keeps its own annotation (route `oas_nonhuman_paired`). L2677 and L6667 are not in the build.

**Source pull dates** (from the run records of flyloft campaign 48961772, which staged the raw inputs; the build recorded no other pull date):
- OAS paired and OAS non-human paired: units fetched from OPIG by the shard runs on 2026-12-11. A person whose cd7aeb4e shard matched its routes reuses that shard instead (80 OAS paired people), so its OAS data was pulled by campaign cd7aeb4e, 2026-11-24 to 2026-11-25.
- PairedAbNGS: the AIRR archive re-downloaded from naturalantibody.com/paired-ab-ngs on 2026-12-11 (acquire run 6c530f49); persons seeded from cd7aeb4e (88 across the NaturalAb route) carry that campaign's 2026-11-24 to 2026-11-25 pull.
- Internal CSVs: copied from `/mnt/data/shared/archive/AbLM_training_data/` (`HDfluJOY_SAHD_memory_AbLM.csv`, `HDfluJOY_SAHD_naive_AbLM.csv`, `HD_overload_pairs_Bcells_.csv`, `UDAseq_memory_250514.csv`, `_250610.csv`, `_250708.csv`) into the build root and re-annotated on 2026-12-11. These are lab files, not downloads; their dates are the lab's own file versions.

**Clustering:** MMseqs2 built from master, commit `2a3dafc46f9a1bc79af96b4c11a24d63a7b0b4d4` (past release 18-8cc5c), as shipped in `datascience@1.2.0` and printed by `mmseqs version` in the staged build's `cluster-paired.json`. The sequence clustered is each pair's heavy and light variable-domain amino acids (`sequence_vdj_aa_heavy` followed by `sequence_vdj_aa_light`, FWR1 through FWR4 of each, concatenated with no separator), distinct sequences only. Every level runs `mmseqs linclust --min-seq-id <0.90|0.95|0.99|1.0> -c 0.8 --cov-mode 0 --linclust-version 1`, i.e. 80% coverage of both the shorter and the longer sequence (coverage mode 0), with the other parameters at MMseqs2 defaults. The levels are nested: c100 clusters all distinct sequences, and each lower level clusters the previous level's representatives only.

**Held-out donors:** the four paired donors above, as the reporting and selection sets of the earlier paired release; no new paired donors. A pair whose heavy or light chain fails the filter is dropped whole. The dedup key is the heavy and light nucleotide sequence together.

**Steps**, one job in `datascience@1.2.0`, staged under `<out>/.work/` so a rerun skips a finished piece:
1. **Stage A:** the training rows of consecutive shards (about `pack_rows` each) are written partitioned by a hash bucket of their c90 cluster. The levels are nested, so a bucket holds whole clusters at every level.
2. **Stage B:** one bucket at a time, each level's clusters are aggregated into a representative and its members, shuffled by `md5` of the cluster id and cut into shards of `shard_rows`.
3. The held-out files, `people.parquet` and `manifest.parquet` are written from the assignment table and the shards.

`params.toml`: `corpus`, `stage`, `shard_rows = 1000000`, `bucket_rows = 30000000`, `pack_rows = 25000000`, `limit = 0`.

**The test** checks: compression and file sizes; each level's columns, row count and member total against the manifest; the levels' rows strictly decreasing; the representative first in its member list; the six held-out files' columns, 25,000 rows, masks (digits, one per residue), loci, human species and abstar annotator; no held-out sequence id, amino-acid sequence or donor, and nothing from L2677/L6667, among the training members of c100 and c90.

## Compute

Measured on the build: see the record. The staged build's shards and global stages ran as separate flyloft runs; this recipe's own cook is stage A and B above on bcr's `cpu` partition.

## Gotchas

- **L2677 and L6667 are never in the dataset**, in any form: they are reserved for cross-model comparison.
- **Non-human rows are training data only:** every held-out row is human and abstar-annotated.
- **The paired clustering is not split:** the paired set (6,054,285 distinct heavy+light amino-acid sequences before exclusions) fits one node, so every level was one linclust over the whole set, with no split by locus, V-gene family or shard. (The sibling `oplm-antibody-unpaired` is split by V-gene family for memory.)
- **Training rows exclude** every row sharing a c100 cluster or a lineage with an eval or test row, and a nucleotide sequence already held by another person is kept once (held-out donors keep their copy). `manifest.parquet` counts both.
- **Annotation quality filter:** `productive`, `vj_in_frame`, no stop codon, `locus` in IGH/IGK/IGL and the region fields non-null; the manifest counts what it removed.
