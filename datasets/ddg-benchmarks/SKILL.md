---
name: ddg-benchmarks
description: "Unified structural protein–protein, antibody–antigen, VHH, TCR–pMHC, de novo miniprotein, and hapten mutation ΔΔG benchmark suite across four evaluation pillars with cleaned full-complex structures."
metadata:
  version: 1.0.0
  tools: datascience@1.2.0
  license: cc-by-4.0
  count: 188684
  unit: mutations
---
# ddg-benchmarks

Hub: `brineylab/ddg-benchmarks`, tag `v1.0.0`.

## Files

- `structures.parquet`: one row per benchmark complex (`503` structures across PDB and mmCIF formats, ~`46 MiB`), sorted by `structure_id`:
  - `structure_id` (`string`, primary key): pillar-prefixed unique complex identifier (e.g., `p1_skempi_v2_1brs_a_d`, `p2_4fqi`, `p3_6vjj`, `p4_cao2022_lcb1`, `p4_hapten_1flr`).
  - `pdb_id` (`string`): 4-character RCSB PDB ID, `HM_*` homology identifier, or miniprotein slug.
  - `structure_source` (`string`): provenance source tag (`skempi_v2_pdb_tgz`, `ab_bind_pdb`, `rcsb_pdb`, `rcsb_mmcif_clean_preserve_glycans`, `cao2022_rosetta_design`, `rcsb_mmcif_clean_preserve_flu_chain_z`).
  - `paratope_chains`, `antigen_chains` (`list<string>`): exact case-sensitive author chain IDs partitioning the two binding partners.
  - `n_chains`, `n_residues`, `n_glycan_residues` (`int64`), `has_glycans`, `has_hetatm_ligands` (`bool`): complex composition after cleaning.
  - `cluster_id` (`string`): homology or antigen cluster identifier for stratified CV and leakage-free splitting.
  - `target_type` (`string`): one of `antibody_ag`, `ppi`, `vhh_nanobody`, `tcr_pmhc`, `denovo_miniprotein`, `antibody_hapten`.
  - `is_antibody`, `is_homology_model` (`bool`): booleans indicating immunoglobulin/nanobody binders and modeled templates.
  - `format` (`string`): `"cif"` or `"pdb"`.
  - `structure_text` (`string`): self-contained cleaned coordinates (model 0, full `paratope_chains + antigen_chains`, deduplicated altlocs, `MSE` normalized to `MET`, crystal waters/buffers removed while preserving N-linked glycans and biological ligands such as fluorescein `FLU`, `GDP`/`GTP`/`Mg`).
  - `source_url`, `license` (`string`): upstream coordinate URL and coordinate license (`CC0-1.0` or `CC-BY-4.0`).

- `mutations.parquet`: one row per experimental mutation or genotype (`188,684` entries across 4 pillars and `59` sub-benchmarks, ~`4.7 MiB`), sorted by `(pillar, benchmark, structure_id, entry_id)`:
  - `entry_id` (`string`, primary key): unique entry identifier.
  - `structure_id` (`string`, foreign key -> `structures.parquet`).
  - `pillar` (`int64`): `1` (literature parity), `2` (antibody affinity maturation, epistasis & HIV bnAbs), `3` (MoCHI folding-vs-binding & large-scale DMS), or `4` (non-Ab/de novo/TCR/VHH/hapten).
  - `benchmark` (`string`): sub-benchmark name (e.g. `skempi_v2`, `ab_bind`, `zemu`, `skempi_antisym`, `cr9114_h1`, `mochi_kras_raf1`, `cao2022_lcb1`, `atlas_tcr_pmhc`, `hapten_4420_titeseq`).
  - `splits` (`list<string>`): split/subset tags (e.g. `skempi_s4169`, `skempi_m1707`, `skempi_v2_sp_interface`, `skempi_ab_ag`, `p2_scored_panel`, `bgym_cd19_subsample_700`).
  - `mutations` (`string`): canonical sorted comma-separated `CHAIN:WT<resseq><icode>MUT` (or `"WT"` when `arity == 0`), validated directly against `structures.parquet` coordinates.
  - `arity` (`int64`): number of amino-acid substitutions (`0` for WT reference rows).
  - `ddg_exp`, `ddg_exp_std` (`float64`): primary binding free-energy change or DMS proxy (more negative = stronger binding; null on stability-only panels) and replicate/interval standard deviation.
  - `ddg_units`, `raw_metric_name`, `raw_metric_value` (`string` / `float64`): original assay metric and units (`kcal/mol`, `escape_score`, `neg_dms_fitness`, `neg_delta_log10_Kd`, `neg_delta_tm_c`).
  - `ddg_stability_exp` (`float64`): paired folding ΔΔG, expression score proxy, or `−ΔTm` where measured, else null.
  - `assay_type`, `is_censored`, `temperature_k`, `is_antibody`, `target_type`, `source_doi`, `license`, `extra_json`.

- `_snapshot.parquet`: single-row provenance table holding JSON `manifest` with upstream download URLs, byte sizes, SHA-256 checksums, dropped-row tallies, and build counts.

## Reading it

```python
from pathlib import Path
import polars as pl
from huggingface_hub import snapshot_download

root = Path(snapshot_download("brineylab/ddg-benchmarks", repo_type="dataset", revision="v1.0.0"))
structures = pl.read_parquet(root / "structures.parquet")
mutations = pl.scan_parquet(root / "mutations.parquet")

skempi_sp = (
    mutations.filter((pl.col("pillar") == 1) & pl.col("splits").list.contains("skempi_s4169"))
    .select("entry_id", "structure_id", "mutations", "ddg_exp", "target_type")
    .collect()
)
```

## Recipe

`recipe/build <out>` runs in `datascience@1.2.0` from URLs pinned in `recipe/params.toml` (all fetched at build time with SHA-256 recording; `v1.0.0` upstream pull `2026-12-24`; intermediate pillar checkpoints are staged under `<out>/.work/` so interrupted builds resume cleanly):

1. **Pillar 1 (Literature Parity):** SKEMPI v2.0 (`skempi_v2.csv` + `SKEMPI2_PDBs.tgz`, Jankauskaite et al., DOI `10.1093/bioinformatics/bty635`, CC-BY-4.0), AB-Bind M1101 (Sirin et al., DOI `10.1002/pro.2829`, CC-BY-4.0), ZEMu (Barlow et al., DOI `10.1021/acs.jctc.7b00988`), and mined paired-crystal thermodynamic anti-symmetry pairs (`skempi_antisym`). Uncensored replicates are averaged at $R T \ln(K_{d,\text{mut}} / K_{d,\text{wt}})$ with $R = 1.98720425864083 \times 10^{-3}\text{ kcal/(mol}\cdot\text{K)}$; glued multi-copy `1KBH.pdb` is collapsed to its terminal NMR model.
2. **Pillar 2 (Antibody Affinity Maturation & HIV bnAbs):** Phillips et al. eLife 2021 combinatorial reversion landscapes (`cr9114_h1` on `4FQI`, `cr9114_h3` on `4FQY`, `cr6261_h1` on `3GBN`, DOI `10.7554/eLife.71393`, CC-BY-4.0), FLAb VH/VL panels (`koenig_g6_vegf` DOI `10.1073/pnas.1613231114`, `warszawski_d44_lysozyme` DOI `10.1371/journal.pcbi.1007207`, `shanehsazzadeh_tz_her2` DOI `10.1101/2023.01.08.523187`), and AbAgym glycan-shielded HIV-1 bnAbs (`5IES`, `5T3Z`, `7UOJ`, `3U4E`, DOI `10.1101/2024.08.16.608256`, CC-BY-4.0).
3. **Pillar 3 (MoCHI Folding-vs-Binding & Large-Scale DMS):** Faure et al. Nature 2022 (`1BE9`, `2VWF`, `1FCC`, `41586_2022_4586_MOESM10_ESM.xlsx` via `lehner-lab/allostery_pathogenicity`, DOI `10.1038/s41586-022-04586-4`) + `allostery_pathogenicity` baselines, Weng et al. Nature 2024 KRAS 5-partner (`6VJJ`, `1HE8`, `1LFD`, `5O2S`, `5O2T`, MaveDB `urn:mavedb:00000115` sets `a-1,2,4,5,6,7` with two-sided z-test BH-FDR `< 0.05`, DOI `10.1038/s41586-023-06954-0`), Starr et al. Cell 2020 SARS-CoV-2 RBD–ACE2 (`6M0J`, DOI `10.1016/j.cell.2020.08.012`), BindingGYM 5 panels (Zenodo `12514160`, MIT, including all valid `bgym_cd19_fmc63` mutations with a 700-variant subset tagged in `splits`), AbAgym non-HIV 6 panels, and FLAb paired $K_d + T_m$ panels.
4. **Pillar 4 (De Novo, TCR–pMHC, VHH & Hapten):** Cao et al. Nature 2022 15 de novo miniproteins (DOI `10.1038/s41586-022-04654-9`, CC-BY-4.0), ATLAS TCR–pMHC (`ATLAS.xlsx`, Borrman et al., DOI `10.1002/prot.25260`, CC-BY-4.0), SKEMPI2 + Sulea 2019 (`10.1080/19420862.2019.1604917`) + NbThermo (`10.1093/bioinformatics/btad091`) VHH panels, and Adams et al. eLife 2017 anti-fluorescein 4-4-20 (`1FLR`, DOI `10.7554/eLife.23156`, preserving fluorescein `FLU` onto chain `Z`).

Structures are cleaned uniformly with `gemmi` keeping the full `paratope_chains + antigen_chains` complex (no domain cropping), tracing `_struct_conn` covalently linked branched N-linked glycan chains across separate mmCIF chains, and retaining disulfide-bonded cysteines so structure-free, inverse-folding, and physics models see identical wild-type targets. `recipe/test <out>` verifies exact Arrow schemas, unique PK/FK constraints, per-pillar count floors, canonical mutation syntax, finite labels, glycan/`FLU` preservation, `_snapshot.parquet` consistency, and coordinate-level WT verification via `gemmi` on >= 100 stratified mutations.

## Compute

CPU-only in `datascience@1.2.0` (`8` CPUs, `32 GiB` memory, `--time 02:00:00` on `bcr`; `320s` measured wall time on `cpu-beadie-0`, `51 MiB` Parquet output).

## Gotchas

- `ddg_units` distinguishes true binding ΔΔG (`kcal/mol`) from DMS fitness/escape proxies (`escape_score`, `neg_dms_fitness`, `neg_delta_log10_Kd`) and thermal-shift rows (`neg_delta_tm_c` where `ddg_exp` is null and `ddg_stability_exp` is populated); always group correlations within each `benchmark`.
- `cr9114_h1`, `cr9114_h3`, and `cr6261_h1` include an `arity = 0`, `mutations = "WT"` reference row alongside mutant genotypes.
- Chain identifiers are strictly case-sensitive (e.g. `7UOJ` uses `h,l` vs `G,B`; `7UOV` uses `H,L` vs `A,a`; `1FLR` isolates `FLU` onto chain `Z`).
- Disulfide-bonded cysteines are kept intact; force-field tools that disallow disulfide `CYX` mutations should filter on disulfide connectivity at runtime.
