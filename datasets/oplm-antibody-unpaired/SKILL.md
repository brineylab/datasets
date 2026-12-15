---
name: oplm-antibody-unpaired
description: "OPLM's unpaired antibody chains: OAS and the AIRR Data Commons, every species, tissue and disease state, human chains annotated by abstar 1.1.0 against one germline database. Four nested clustering levels (100/99/95/90% amino-acid identity, one row per cluster with its members) and three eval tiers (random, lineage-excluded, held-out donors) of 25,000 eval and 25,000 test human chains each. Reach for it to train or evaluate an unpaired antibody language model."
metadata:
  version: 1.0.0
  tools: datascience@1.2.0
  license: cc-by-4.0
---
# oplm-antibody-unpaired

Hub: `brineylab/oplm-antibody-unpaired`, tag `v1.0.0`

OPLM's unpaired antibody training data (single heavy, kappa and lambda chains), rebuilt at a wider scope than the human AbLM corpora: every species, every tissue (cord blood included), every disease state, antigen-sorted and cultured samples included, with no per-donor cap and no class ceiling. Human data is annotated by one tool at one version against one germline database: abstar 1.1.0, database `human` (sha256 `32043e8ebf5b87964366f77d05934977ac0e921ab53b862da29943a70e4c1a7e`). OAS data of every other species keeps OAS's own IgBLAST annotation (`annotator` = `oas-igblast`) and is training data only. Its sibling is `oplm-antibody-paired`; a donor held out of one is held out of both. The layout is `oplm-antibody-sequences` 2.0.0's.

**Licence: CC BY 4.0.** Attribute the sources: **OAS** (Olsen, Boyles and Deane, *Protein Science* 2022, [10.1002/pro.4205](https://doi.org/10.1002/pro.4205); Kovaltsuk et al., *J Immunol* 2018) and the **AIRR Data Commons**, through its constituent repositories: VDJServer (vdjserver.org) and the iReceptor Public Archive nodes `ipa1.ireceptor.org`, `covid19-1.ireceptor.org`, `greifflab-1.ireceptor.org` and `t1d-1.ireceptor.org`. A person's `person_id` names the original study.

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
  - `sequence_id`, `sequence` (the variable domain's amino acids, FWR1 through FWR4): the cluster's representative, the training row with the least md5 of its key; the levels are nested subsets of one training set;
  - `member_ids`, `member_sequences`: every training row in the cluster, the representative first, the rest in `md5(sequence_id)` order;
  - per-row source: `person_id`, `source`, `species`, `annotator` for the representative, and `member_person_ids`, `member_sources`, `member_species`, `member_annotators` aligned with `member_ids`.

  All four folders hold the same training rows, grouped differently. Shards hold up to 10,000,000 rows (the Hub lists a branch's tree in pages of 1,000 files, which the check reads as one page, so the dataset stays under 1,000 files), row groups of 10,000, zstd; a cluster is never split over shards and rows follow a seeded shuffle, so any subset of shards is a uniform sample of clusters.
- **Held-out files**, 25,000 rows each, columns `sequence_id`, `sequence`, `locus`, `cdr_mask_aa`, `person_id`, `source`, `species`, `annotator`. `cdr_mask_aa` is one digit per residue of `sequence`: `0` framework, `1`, `2`, `3` the CDR.
  - `random`: whole c90 clusters of training donors; no training row shares their c90 cluster.
  - `lineage`: whole heavy-chain lineages of training donors; no training row shares a lineage with them. Lineages are heavy-chain only.
  - `donor`: held-out donors' rows; `eval` from the selection donors and `test` from the reporting donors, listed in `manifest.parquet`.
  

  Nothing that shares a c100 cluster or a lineage with an eval or test row is in training. Every held-out row is human.
- **`people.parquet`**: one row per person: route, annotator, abstar version, germline database and its sha256, rows in, after the filter and after the within-person dedup, role (`train`, `selection`, `reporting`) and training rows.
- **`manifest.parquet`**: every count, taken from the written files and the build's stage records: annotation pins, rows removed by each step, training rows by source, species and annotator, each level's clusters and members, each tier's rows, people and species, and the held-out donors.

## Reading it

```python
from huggingface_hub import snapshot_download
path = snapshot_download("brineylab/oplm-antibody-unpaired", repo_type="dataset", revision="v1.0.0",
                         allow_patterns=["c90/train/*", "*_eval.parquet", "*_test.parquet", "manifest.parquet"])
```

To drop a source or a species, filter the rows (or the `member_*` lists) on `source` or `species`.

## Recipe

**Source:** the build of branch `flyloft/48961772` of the antibody-corpus-rebuild project (flyloft campaign 48961772), staged under `params.toml`'s `stage` on bcr; it follows campaign cd7aeb4e. Human OAS unpaired and ADC chains are re-annotated from nucleotide through the donor manifest; OAS unpaired data of other species keeps its own annotation (route `oas_nonhuman_unpaired`). ADC studies whose reads are too short to lineage-cluster, and studies passing under 1% of their rows, are dropped whole; the manifest lists them via `people.parquet`.

**Source pull dates** (from the run records of flyloft campaign 48961772; the build recorded no other pull date): OAS unpaired and OAS non-human unpaired units were fetched from OPIG by the shard runs on 2026-12-11 to 2026-12-12; the AIRR Data Commons records (VDJServer and the iReceptor nodes named under Licence) were acquired on 2026-12-11 (acquire run 66438fb8). A person whose cd7aeb4e shard matched its routes reuses that shard instead, with that campaign's 2026-11-24 to 2026-11-25 pull.

**Clustering:** MMseqs2 built from master, commit `2a3dafc46f9a1bc79af96b4c11a24d63a7b0b4d4` (past release 18-8cc5c), as shipped in `datascience@1.2.0` and printed by `mmseqs version` in the staged build's cluster stage. The sequence clustered is each chain's variable-domain amino acids (`sequence_vdj_aa`, FWR1 through FWR4), distinct sequences only. Every level runs `mmseqs linclust --min-seq-id <0.90|0.95|0.99|1.0> -c 0.8 --cov-mode 0 --linclust-version 1`, i.e. 80% coverage of both the shorter and the longer sequence (coverage mode 0), with the other parameters at MMseqs2 defaults. The levels are nested: c100 clusters all distinct sequences, and each lower level clusters the previous level's representatives only. Each level is run separately in each V-gene-family partition (see Gotchas).

**Held-out donors (human only):** 5 selection and 10 reporting unpaired donors, drawn healthy, of modest size, at most 2 per study, none in the paired corpus; the paired corpus's four donors are held out here too. Unpaired draws its own eval and test tiers.

**Steps**, one job in `datascience@1.2.0`, staged under `<out>/.work/` so a rerun skips a finished piece:
1. **Stage A:** the training rows of consecutive shards (about `pack_rows` each) are written partitioned by a hash bucket of their c90 cluster. The levels are nested, so a bucket holds whole clusters at every level.
2. **Stage B:** one bucket at a time, each level's clusters are aggregated into a representative and its members, shuffled by `md5` of the cluster id and cut into shards of `shard_rows`.
3. The held-out files, `people.parquet` and `manifest.parquet` are written from the assignment table and the shards.

`params.toml`: `corpus`, `stage`, `shard_rows = 10000000`, `bucket_rows = 30000000`, `pack_rows = 25000000`, `limit = 0`.

**The test** checks: compression and file sizes; each level's columns, row count and member total against the manifest; the levels' rows strictly decreasing; the representative first in its member list; the six held-out files' columns, 25,000 rows, masks (digits, one per residue), loci, human species and abstar annotator; no held-out sequence id, amino-acid sequence or donor, and nothing from L2677/L6667, among the training members of c100 and c90.

## Compute

Measured on the build: see the record. The staged build's shards and global stages ran as separate flyloft runs; this recipe's own cook is stage A and B above on bcr's `cpu` partition.

## Gotchas

- **L2677 and L6667 are never in the dataset**, in any form: they are reserved for cross-model comparison.
- **Non-human rows are training data only:** every held-out row is human and abstar-annotated.
- **The clustering is split for memory:** the unpaired set (about 2.0B sequences) exceeds a node's memory in one linclust, so each level was clustered in partitions by the V-gene family of the chain (`IGHV1`, `IGKV3`, …). Sequences of different V-gene families are never in one cluster, which changes the clusters relative to a single clustering; the same partitioning applies at all four levels, and the 100% level (one linclust over the whole set was killed for memory) was clustered per partition too. The partitions were the 48 V-gene families found in the build (`IGHV1`–`IGHV16`, `IGKV1`–`IGKV22`, `IGLV1`–`IGLV11` as present), each clustered whole across all shards and people; no split by locus or shard beyond that.
- **Training rows exclude** every row sharing a c100 cluster or a lineage with an eval or test row, and a nucleotide sequence already held by another person is kept once (held-out donors keep their copy). `manifest.parquet` counts both.
- **Annotation quality filter:** `productive`, `vj_in_frame`, no stop codon, `locus` in IGH/IGK/IGL and the region fields non-null; the manifest counts what it removed.
