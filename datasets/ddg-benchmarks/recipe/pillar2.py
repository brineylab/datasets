"""Pillar 2 builder: antibody affinity maturation (CR9114/CR6261), FLAb DMS, and HIV-1 bnAbs."""

from __future__ import annotations

import csv
import io
import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from common import (
    AA_1TO3,
    DEFAULT_TEMP_K,
    RT_LN10_KCAL,
    CleanedStructure,
    DownloadTracker,
    ResidueKey,
    align_query_to_chain_rids,
    clean_structure_gemmi,
    format_mutations,
    parse_float,
    validate_mutations,
)

CR9114_DOI = "10.7554/eLife.71393"
KOENIG_G6_DOI = "10.1073/pnas.1613231114"
WARSZAWSKI_D44_DOI = "10.1371/journal.pcbi.1007207"
SHANE_TZ_DOI = "10.1101/2023.01.08.523187"
ABAGYM_DOI = "10.1101/2024.08.16.608256"

CR9114_SITES: tuple[tuple[int, str, str, str], ...] = (
    (0, "H:29", "F", "S"), (1, "H:30", "S", "N"), (2, "H:31", "S", "N"), (3, "H:52", "I", "S"),
    (4, "H:56", "T", "S"), (5, "H:57", "A", "T"), (6, "H:58", "N", "A"), (7, "H:70", "T", "S"),
    (8, "H:73", "K", "I"), (9, "H:74", "S", "F"), (10, "H:75", "T", "S"), (11, "H:76", "S", "N"),
    (12, "H:82A", "S", "N"), (13, "H:83", "R", "T"), (14, "H:91", "Y", "F"), (15, "H:100B", "Y", "S"),
)

CR6261_SITES: tuple[tuple[int, str, str, str], ...] = (
    (0, "H:28", "T", "P"), (1, "H:30", "S", "R"), (2, "H:57", "A", "T"), (3, "H:58", "N", "K"),
    (4, "H:61", "Q", "P"), (5, "H:73", "K", "D"), (6, "H:74", "S", "F"), (7, "H:75", "T", "A"),
    (8, "H:76", "S", "G"), (9, "H:78", "A", "V"), (10, "H:100", "L", "V"),
)

HIV_ABAGYM_PANELS: tuple[dict[str, Any], ...] = (
    {
        "benchmark": "abagym_hiv_vrc01",
        "dms_name": "HIV_2016_VRC01",
        "pdb_id": "5IES",
        "paratope": ("H", "L"),
        "antigen": ("C",),
        "cluster_id": "HIV_VRC01",
        "assay_type": "DMS_escape_enrichment",
    },
    {
        "benchmark": "abagym_hiv_10_1074",
        "dms_name": "HIV_2019a_3BN-1074",
        "pdb_id": "5T3Z",
        "paratope": ("H", "L"),
        "antigen": ("G", "B"),
        "cluster_id": "HIV_10_1074",
        "assay_type": "DMS_mutdiffsel_escape",
    },
    {
        "benchmark": "abagym_hiv_pgt121",
        "dms_name": "HIV_2019a_PGT121",
        "pdb_id": "7UOJ",
        "paratope": ("h", "l"),
        "antigen": ("G", "B"),
        "cluster_id": "HIV_PGT121",
        "assay_type": "DMS_mutdiffsel_escape",
    },
    {
        "benchmark": "abagym_hiv_pg9",
        "dms_name": "HIV_2019a_PG9",
        "pdb_id": "3U4E",
        "paratope": ("H", "L"),
        "antigen": ("G",),
        "cluster_id": "HIV_PG9",
        "assay_type": "DMS_mutdiffsel_escape",
    },
)


def _parse_rk(chain: str, tok: str) -> ResidueKey:
    m = re.match(r"^(-?\d+)([A-Za-z]?)$", tok.strip())
    if not m:
        raise ValueError(f"Invalid residue token {tok!r} on chain {chain!r}")
    return ResidueKey(chain, int(m.group(1)), m.group(2).upper())


def _select_cr9114_panel(rows_by_gt: dict[str, dict[str, str]], *, seed: int = 2025, target_total: int = 1200) -> set[str]:
    selected: set[str] = set()
    L = 16
    for i in range(L):
        b = ["1"] * L
        b[i] = "0"
        selected.add("".join(b))
        for j in range(i + 1, L):
            b2 = ["1"] * L
            b2[i] = b2[j] = "0"
            selected.add("".join(b2))
    selected.add("0" * L)
    for i in range(L):
        b = ["0"] * L
        b[i] = "1"
        selected.add("".join(b))
        for j in range(i + 1, L):
            b2 = ["0"] * L
            b2[i] = b2[j] = "1"
            selected.add("".join(b2))
    rng = random.Random(seed)
    for _ in range(20):
        order = list(range(L))
        rng.shuffle(order)
        b = ["0"] * L
        for pos in order[:-1]:
            b[pos] = "1"
            selected.add("".join(b))
    by_hw: dict[int, list[str]] = defaultdict(list)
    for gt in sorted(rows_by_gt):
        if gt == "1" * L or gt in selected:
            continue
        hw = gt.count("1")
        if 3 <= hw <= 13:
            by_hw[hw].append(gt)
    rem = max(0, target_total - len(selected))
    per_hw = max(1, math.ceil(rem / max(1, len(by_hw))))
    for hw in sorted(by_hw):
        pool = by_hw[hw]
        rng.shuffle(pool)
        selected.update(pool[:per_hw])
    return {g for g in selected if g in rows_by_gt and g != "1" * L}


def _struct_row(sid: str, pdb_id: str, para: Sequence[str], anti: Sequence[str], cs: CleanedStructure, cl_id: str, url: str) -> dict[str, Any]:
    return {
        "structure_id": sid,
        "pdb_id": pdb_id,
        "structure_source": "rcsb_mmcif_clean_preserve_glycans",
        "paratope_chains": list(para),
        "antigen_chains": list(anti),
        "n_chains": cs.n_chains,
        "n_residues": cs.n_residues,
        "n_glycan_residues": cs.n_glycan_residues,
        "has_glycans": cs.has_glycans,
        "has_hetatm_ligands": cs.has_hetatm_ligands,
        "cluster_id": cl_id,
        "target_type": "antibody_ag",
        "is_antibody": True,
        "is_homology_model": False,
        "format": "cif",
        "structure_text": cs.structure_text,
        "source_url": url,
        "license": "CC0-1.0",
    }


def build_pillar2(
    params: dict[str, Any],
    work_dir: Path,
    dl: DownloadTracker,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Build Pillar 2 structures and mutations (CR9114, CR6261, FLAb VH/VL, AbAgym HIV bnAbs)."""
    _ = work_dir
    rcsb_base = params["rcsb_cif_base_url"].rstrip("/")
    flab_base = params["flab_binding_base_url"].rstrip("/")

    print("[Pillar 2] Downloading RCSB mmCIFs, eLife landscapes, FLAb, and AbAgym...", flush=True)
    pdbs = ["4FQI", "4FQY", "3GBN", "2FJG", "1MLC", "1N8Z", "5IES", "5T3Z", "7UOJ", "3U4E"]
    cif_gz_by_pdb = {pdb: dl.fetch_file(f"{rcsb_base}/{pdb}.cif.gz", f"raw/rcsb/{pdb}.cif.gz") for pdb in pdbs}

    cr9114_text = dl.fetch_text(params["cr9114_elife_url"], "raw/p2/elife_cr9114.csv")
    cr6261_text = dl.fetch_text(params["cr6261_elife_url"], "raw/p2/elife_cr6261.csv")
    abagym_text = dl.fetch_text(params["abagym_iface_url"], "raw/shared/AbAgym_data_full_interface.csv")

    structures: list[dict[str, Any]] = []
    mutations: list[dict[str, Any]] = []
    dropped: dict[str, int] = defaultdict(int)

    # 1. CR9114 & CR6261 evolutionary landscapes
    cr9114_by_gt = {r["genotype"].strip(): r for r in csv.DictReader(io.StringIO(cr9114_text))}
    wt91 = cr9114_by_gt["1" * 16]
    wt91_h1, wt91_h3 = float(wt91["h1_mean"]), float(wt91["h3_mean"])
    sel_91 = _select_cr9114_panel(cr9114_by_gt)

    cr6261_by_gt = {r["genotype"].strip(): r for r in csv.DictReader(io.StringIO(cr6261_text))}
    wt61 = cr6261_by_gt["1" * 11]
    wt61_h1, wt61_h9 = float(wt61["h1_mean"]), float(wt61["h9_mean"])

    def _site_muts(gt: str, sites: Sequence[tuple[int, str, str, str]]) -> tuple[tuple[ResidueKey, str, str], ...]:
        out: list[tuple[ResidueKey, str, str]] = []
        for bit_idx, rid_s, g1, m1 in sites:
            if gt[bit_idx] == "0":
                ch, tok = rid_s.split(":", 1)
                out.append((_parse_rk(ch, tok), m1, g1))
        return tuple(out)

    for pdb_id, bench, ag_col, wt_val, cen_thresh, ag_tag in [
        ("4FQI", "cr9114_h1", "h1_mean", wt91_h1, 7.0, "H1"),
        ("4FQY", "cr9114_h3", "h3_mean", wt91_h3, 6.0, "H3"),
    ]:
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], ("H", "L"), ("A", "B"), out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p2_{pdb_id.lower()}"
        # Validate all 16 reversion sites once against crystal coordinates
        ok_all, reason_all = validate_mutations(_site_muts("0" * 16, CR9114_SITES), cs.residue_map)
        if not ok_all:
            raise RuntimeError(f"CR9114 site validation failed on {pdb_id}: {reason_all}")
        structures.append(_struct_row(sid, pdb_id, ("H", "L"), ("A", "B"), cs, "FLU_CR9114", f"{rcsb_base}/{pdb_id}.cif.gz"))
        for gt in sorted(cr9114_by_gt):
            r = cr9114_by_gt[gt]
            raw_val = parse_float(r.get(ag_col))
            if raw_val is None:
                continue
            ddg_exp = RT_LN10_KCAL * (wt_val - raw_val)
            sem_val = parse_float(r.get(f"{ag_tag.lower()}_sem")) or 0.0
            hw_germ = gt.count("0")
            mut_str = "WT" if gt == "1" * 16 else format_mutations(_site_muts(gt, CR9114_SITES))
            splits = [bench, "p2_cr9114", "p2_epistasis", "p2_scored_panel" if gt in sel_91 else "p2_full_landscape"]
            mutations.append(
                {
                    "entry_id": f"{bench}:{gt}",
                    "structure_id": sid,
                    "pillar": 2,
                    "benchmark": bench,
                    "splits": splits,
                    "mutations": mut_str,
                    "arity": hw_germ,
                    "ddg_exp": float(ddg_exp),
                    "ddg_exp_std": float(RT_LN10_KCAL * sem_val),
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": f"{ag_col}_neg_log10_Kd",
                    "raw_metric_value": float(raw_val),
                    "ddg_stability_exp": None,
                    "assay_type": "Tite-Seq",
                    "is_censored": bool(raw_val <= cen_thresh),
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": True,
                    "target_type": "antibody_ag",
                    "source_doi": CR9114_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps({"genotype": gt, "hamming_from_germline": gt.count("1")}, sort_keys=True),
                }
            )

    cs61 = clean_structure_gemmi(cif_gz_by_pdb["3GBN"], ("H", "L"), ("A", "B"), out_format="cif", pdb_id_hint="3GBN")
    ok61, r61 = validate_mutations(_site_muts("0" * 11, CR6261_SITES), cs61.residue_map)
    if not ok61:
        raise RuntimeError(f"CR6261 site validation failed on 3GBN: {r61}")
    structures.append(_struct_row("p2_3gbn", "3GBN", ("H", "L"), ("A", "B"), cs61, "FLU_CR6261", f"{rcsb_base}/3GBN.cif.gz"))
    for gt in sorted(cr6261_by_gt):
        r = cr6261_by_gt[gt]
        h1_val = parse_float(r.get("h1_mean"))
        h9_val = parse_float(r.get("h9_mean"))
        if h1_val is None:
            continue
        ddg_h1 = RT_LN10_KCAL * (wt61_h1 - h1_val)
        ddg_h9 = RT_LN10_KCAL * (wt61_h9 - h9_val) if h9_val is not None else None
        sem_h1 = parse_float(r.get("h1_sem")) or 0.0
        hw_germ = gt.count("0")
        mut_str = "WT" if gt == "1" * 11 else format_mutations(_site_muts(gt, CR6261_SITES))
        mutations.append(
            {
                "entry_id": f"cr6261_h1_h9:{gt}",
                "structure_id": "p2_3gbn",
                "pillar": 2,
                "benchmark": "cr6261_h1",
                "splits": ["cr6261_h1", "p2_cr6261", "p2_epistasis", "p2_scored_panel" if gt != "1" * 11 else "p2_wt_ref"],
                "mutations": mut_str,
                "arity": hw_germ,
                "ddg_exp": float(ddg_h1),
                "ddg_exp_std": float(RT_LN10_KCAL * sem_h1),
                "ddg_units": "kcal/mol",
                "raw_metric_name": "h1_mean_neg_log10_Kd",
                "raw_metric_value": float(h1_val),
                "ddg_stability_exp": None,
                "assay_type": "Tite-Seq",
                "is_censored": bool(h1_val <= 7.0),
                "temperature_k": DEFAULT_TEMP_K,
                "is_antibody": True,
                "target_type": "antibody_ag",
                "source_doi": CR9114_DOI,
                "license": "CC-BY-4.0",
                "extra_json": json.dumps(
                    {
                        "genotype": gt,
                        "hamming_from_germline": gt.count("1"),
                        "h9_mean": h9_val,
                        "ddg_exp_h9": ddg_h9,
                        "is_censored_h9": (h9_val <= 7.0) if h9_val is not None else None,
                    },
                    sort_keys=True,
                ),
            }
        )

    # 2. FLAb VH/VL affinity DMS panels (Koenig G6, Warszawski D44.1, Shanehsazzadeh Trastuzumab)
    flab_specs = [
        {
            "benchmark": "koenig_g6_vegf",
            "pdb_id": "2FJG",
            "para": ("H", "L"),
            "anti": ("V", "W"),
            "cl": "VEGF_G6_31",
            "csvs": [(f"{flab_base}/koenig2017mutational_kd_g6.csv", "raw/p2/koenig_g6.csv", "-log( KD (M) )", None)],
            "assay": "Phage_DMS_pKd",
            "doi": KOENIG_G6_DOI,
        },
        {
            "benchmark": "warszawski_d44_lysozyme",
            "pdb_id": "1MLC",
            "para": ("B", "A"),
            "anti": ("E",),
            "cl": "HEWL_D44_1",
            "csvs": [(f"{flab_base}/warszawski2019_d44_Kd.csv", "raw/p2/warszawski_d44.csv", "-log10 (KD (M) )", None)],
            "assay": "Yeast_DMS_SPR_pKd",
            "doi": WARSZAWSKI_D44_DOI,
        },
        {
            "benchmark": "shanehsazzadeh_tz_her2",
            "pdb_id": "1N8Z",
            "para": ("B", "A"),
            "anti": ("C",),
            "cl": "HER2_TRASTUZUMAB",
            "csvs": [
                (f"{flab_base}/shanehsazzadeh2023unlocking_zerokd_trastuzumab.csv", "raw/p2/tz_zero.csv", "-log(KD (M))", 9.03),
                (f"{flab_base}/shanehsazzadeh2023unlocking_kd_hher2_fab.csv", "raw/p2/tz_fab.csv", "-log(KD (M) )", 8.860120914),
            ],
            "assay": "SPR_Fab_pKd",
            "doi": SHANE_TZ_DOI,
        },
    ]

    for fs in flab_specs:
        pdb_id = fs["pdb_id"]
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], fs["para"], fs["anti"], out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p2_{pdb_id.lower()}"
        structures.append(_struct_row(sid, pdb_id, fs["para"], fs["anti"], cs, fs["cl"], f"{rcsb_base}/{pdb_id}.cif.gz"))
        h_poly, l_poly = cs.chains_poly[fs["para"][0]], cs.chains_poly[fs["para"][1]]

        raw_batches: list[tuple[list[dict[str, str]], str, float | None]] = []
        th_len: int | None = None
        tl_len: int | None = None
        for url, rel_cache, val_col, exp_wt in fs["csvs"]:
            rows = list(csv.DictReader(io.StringIO(dl.fetch_text(url, rel_cache))))
            raw_batches.append((rows, val_col, exp_wt))
            if th_len is None:
                exact = next((r for r in rows if r["heavy"].strip() in h_poly.seq_str and r["light"].strip() in l_poly.seq_str), None)
                if exact is not None:
                    th_len, tl_len = len(exact["heavy"].strip()), len(exact["light"].strip())
                else:
                    th_len = Counter(len(r["heavy"].strip()) for r in rows).most_common(1)[0][0]
                    tl_len = Counter(len(r["light"].strip()) for r in rows).most_common(1)[0][0]

        assert th_len is not None and tl_len is not None
        fixed_pkds = [
            v for rows, vcol, _ in raw_batches for r in rows
            if len(r["heavy"].strip()) == th_len and len(r["light"].strip()) == tl_len
            and (v := parse_float(r.get(vcol))) is not None
        ]
        fixed_pkds.sort()
        fallback_wt = fixed_pkds[len(fixed_pkds) // 2] if fixed_pkds else 0.0

        h_crys_v = h_poly.seq_str[:th_len]
        l_crys_v = l_poly.seq_str[:tl_len]
        h_map, _, _ = align_query_to_chain_rids(h_crys_v, h_poly)
        l_map, _, _ = align_query_to_chain_rids(l_crys_v, l_poly)

        grouped: dict[Any, list[dict[str, Any]]] = defaultdict(list)
        for rows, vcol, exp_wt in raw_batches:
            wt_pkd = exp_wt if exp_wt is not None else fallback_wt
            if exp_wt is None:
                for r in rows:
                    if r["heavy"].strip() == h_crys_v and r["light"].strip() == l_crys_v:
                        vw = parse_float(r.get(vcol))
                        if vw is not None:
                            wt_pkd = vw
                            break
            for r in rows:
                hs, ls = r["heavy"].strip(), r["light"].strip()
                if len(hs) != th_len or len(ls) != tl_len:
                    continue
                pkd = parse_float(r.get(vcol))
                if pkd is None:
                    continue
                muts: list[tuple[ResidueKey, str, str]] = []
                bad = False
                for idx, (wc, mc) in enumerate(zip(h_crys_v, hs)):
                    if wc != mc:
                        if wc not in AA_1TO3 or mc not in AA_1TO3 or idx not in h_map:
                            bad = True
                            break
                        muts.append((h_map[idx][0], h_map[idx][1], mc))
                if not bad:
                    for idx, (wc, mc) in enumerate(zip(l_crys_v, ls)):
                        if wc != mc:
                            if wc not in AA_1TO3 or mc not in AA_1TO3 or idx not in l_map:
                                bad = True
                                break
                            muts.append((l_map[idx][0], l_map[idx][1], mc))
                if bad or not muts:
                    continue
                ok, reason = validate_mutations(muts, cs.residue_map)
                if not ok:
                    dropped[f"p2_{fs['benchmark']}_{reason.split(':', 1)[0]}"] += 1
                    continue
                ck = tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))
                grouped[ck].append({"muts": muts, "ddg": RT_LN10_KCAL * (wt_pkd - pkd), "pkd": pkd, "wt_pkd": wt_pkd})

        for recs in sorted(grouped.values(), key=lambda g: format_mutations(g[0]["muts"])):
            muts = recs[0]["muts"]
            mstr = format_mutations(muts)
            ddgs = [x["ddg"] for x in recs]
            n = len(ddgs)
            mean_d = sum(ddgs) / n
            std_d = math.sqrt(max(0.0, sum((x - mean_d) ** 2 for x in ddgs) / (n - 1))) if n >= 2 else 0.0
            raw_pkd_mean = sum(x["pkd"] for x in recs) / n
            mutations.append(
                {
                    "entry_id": f"{fs['benchmark']}:{pdb_id}:{mstr}",
                    "structure_id": sid,
                    "pillar": 2,
                    "benchmark": fs["benchmark"],
                    "splits": [fs["benchmark"], "p2_ab_dms"],
                    "mutations": mstr,
                    "arity": len(muts),
                    "ddg_exp": float(mean_d),
                    "ddg_exp_std": float(std_d),
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": "neg_log10_Kd_M",
                    "raw_metric_value": float(raw_pkd_mean),
                    "ddg_stability_exp": None,
                    "assay_type": fs["assay"],
                    "is_censored": False,
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": True,
                    "target_type": "antibody_ag",
                    "source_doi": fs["doi"],
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps({"n_replicates": n, "wt_pKd_ref": float(recs[0]["wt_pkd"])}, sort_keys=True),
                }
            )

    # 3. AbAgym HIV-1 glycan-shielded bnAb panels
    ab_by_dms: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in csv.DictReader(io.StringIO(abagym_text)):
        ab_by_dms[r["DMS_name"].strip()].append(r)

    for panel in HIV_ABAGYM_PANELS:
        pdb_id = panel["pdb_id"]
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], panel["paratope"], panel["antigen"], out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p2_{pdb_id.lower()}"
        structures.append(_struct_row(sid, pdb_id, panel["paratope"], panel["antigen"], cs, panel["cluster_id"], f"{rcsb_base}/{pdb_id}.cif.gz"))

        anti_tok_map: dict[str, tuple[ResidueKey, str]] = {}
        for ach in panel["antigen"]:
            poly = cs.chains_poly.get(ach)
            if poly is None:
                continue
            for rk, aa1 in zip(poly.rids, poly.seq_str):
                tok = f"{rk.resseq}{rk.icode}".upper()
                if tok not in anti_tok_map:
                    anti_tok_map[tok] = (rk, aa1)

        seen_keys: set[Any] = set()
        for r in ab_by_dms.get(panel["dms_name"], []):
            tok = r["site"].strip().upper()
            wt1 = r["wildtype"].strip().upper()
            mut1 = r["mutation"].strip().upper()
            sc = parse_float(r.get("DMS_score"))
            if sc is None or wt1 not in AA_1TO3 or mut1 not in AA_1TO3 or wt1 == mut1:
                continue
            hit = anti_tok_map.get(tok)
            if hit is None or hit[1] != wt1:
                dropped[f"p2_{panel['benchmark']}_site_mismatch"] += 1
                continue
            rk = hit[0]
            muts = ((rk, wt1, mut1),)
            ok, reason = validate_mutations(muts, cs.residue_map)
            if not ok:
                dropped[f"p2_{panel['benchmark']}_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = (rk, wt1, mut1)
            if ck in seen_keys:
                continue
            seen_keys.add(ck)
            mstr = format_mutations(muts)
            mutations.append(
                {
                    "entry_id": f"{panel['benchmark']}:{mstr}",
                    "structure_id": sid,
                    "pillar": 2,
                    "benchmark": panel["benchmark"],
                    "splits": [panel["benchmark"], "p2_hiv_bnab_glycan"],
                    "mutations": mstr,
                    "arity": 1,
                    "ddg_exp": float(sc),
                    "ddg_exp_std": 0.0,
                    "ddg_units": "escape_score",
                    "raw_metric_name": panel["assay_type"],
                    "raw_metric_value": float(sc),
                    "ddg_stability_exp": None,
                    "assay_type": panel["assay_type"],
                    "is_censored": False,
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": True,
                    "target_type": "antibody_ag",
                    "source_doi": ABAGYM_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps(
                        {
                            "abagym_mut_name": r["mut_name"],
                            "closest_interface_atom_dist_a": parse_float(r.get("closest_interface_atom_distance")),
                            "rank_norm_score": parse_float(r.get("Rank_quartile_normalized_DMS_score")),
                        },
                        sort_keys=True,
                    ),
                }
            )

    print(f"[Pillar 2] Done: {len(structures)} structures, {len(mutations)} mutations", flush=True)
    return structures, mutations, dict(dropped)
