"""Pillar 3 builder: MoCHI folding+binding, Starr RBD-ACE2, BindingGYM, AbAgym non-HIV, and FLAb paired Tm+Kd."""

from __future__ import annotations

import ast
import csv
import io
import json
import math
import random
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from common import (
    AA_1TO3,
    DEFAULT_TEMP_K,
    RT_LN10_KCAL,
    SARS2_RBD_SEQ_331_531,
    CleanedStructure,
    DownloadTracker,
    ResidueKey,
    align_pos_map,
    align_query_to_chain_rids,
    clean_structure_gemmi,
    format_mutations,
    parse_float,
    read_xlsx_sheet_rows,
    validate_mutations,
)

FAURE_DOI = "10.1038/s41586-022-04586-4"
WENG_KRAS_DOI = "10.1038/s41586-023-06954-0"
STARR_DOI = "10.1016/j.cell.2020.08.012"
BINDINGGYM_DOI = "10.5281/zenodo.12514160"
ABAGYM_DOI = "10.1101/2024.08.16.608256"


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 == 1 else 0.5 * (s[n // 2 - 1] + s[n // 2])


_AA3_TITLE_TO_1: dict[str, str] = {v.capitalize(): k for k, v in AA_1TO3.items()}
_HGVS_PRO_RE = re.compile(r"p\.([A-Z][a-z]{2})(\d+)([A-Z][a-z]{2})")


def _parse_mavedb_kras_scores(csv_text: str) -> list[dict[str, Any]]:
    """Parse MaveDB KRAS ddG score CSV and recompute BH-FDR confidence flags."""
    parsed: list[dict[str, Any]] = []
    pvals: list[float] = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        score = parse_float(row.get("score"))
        std = parse_float(row.get("std"))
        if score is None or std is None:
            continue
        m = _HGVS_PRO_RE.fullmatch((row.get("hgvs_pro") or "").strip())
        if not m:
            continue
        wt1 = _AA3_TITLE_TO_1.get(m.group(1))
        mt1 = _AA3_TITLE_TO_1.get(m.group(3))
        if wt1 is None or mt1 is None or wt1 == mt1:
            continue
        pos = int(m.group(2))
        p = math.erfc(abs(score / std) / math.sqrt(2.0)) if std > 0 else 1.0
        pvals.append(p)
        parsed.append(
            {
                "Pos_real": str(pos),
                "wt_codon": wt1,
                "mt_codon": mt1,
                "id": f"{wt1}{pos}{mt1}",
                "mean_kcal/mol": str(score),
                "std_kcal/mol": str(std),
                "ddg_conf": False,
            }
        )
    n = len(pvals)
    if n:
        order = sorted(range(n), key=lambda i: pvals[i])
        running = 1.0
        for rank_desc, idx in enumerate(reversed(order)):
            rank = n - rank_desc
            running = min(running, pvals[idx] * n / rank)
            parsed[idx]["ddg_conf"] = running < 0.05
    return parsed


def _struct_row(
    sid: str,
    pdb_id: str,
    para: tuple[str, ...],
    anti: tuple[str, ...],
    cs: CleanedStructure,
    cl_id: str,
    target_type: str,
    is_ab: bool,
    url: str,
) -> dict[str, Any]:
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
        "target_type": target_type,
        "is_antibody": is_ab,
        "is_homology_model": False,
        "format": "cif",
        "structure_text": cs.structure_text,
        "source_url": url,
        "license": "CC0-1.0",
    }


def build_pillar3(
    params: dict[str, Any],
    work_dir: Path,
    dl: DownloadTracker,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Build Pillar 3 structures and mutations (MoCHI, Starr, BindingGYM, AbAgym non-HIV, FLAb paired)."""
    _ = work_dir
    rcsb_base = params["rcsb_cif_base_url"].rstrip("/")
    flab_bind_base = params["flab_binding_base_url"].rstrip("/")
    flab_thermo_base = params["flab_thermo_base_url"].rstrip("/")

    print("[Pillar 3] Downloading RCSB mmCIFs, MoCHI xlsx, Starr, BindingGYM, AbAgym, and FLAb...", flush=True)
    pdbs = [
        "1BE9", "2VWF", "1FCC", "6VJJ", "1HE8", "1LFD", "5O2S", "5O2T",
        "6M0J", "1MLC", "3WD5", "5YOY", "1N8Z",
        "1PQ1", "3KZ0", "4ZFG", "2M5A", "7URV",
        "7R6W", "7MMO", "3ZTN", "7UOV", "4EDW", "1YY9",
    ]
    cif_gz_by_pdb = {pdb: dl.fetch_file(f"{rcsb_base}/{pdb}.cif.gz", f"raw/rcsb/{pdb}.cif.gz") for pdb in pdbs}

    faure_xlsx = dl.fetch_file(params["faure_moesm10_url"], "raw/p3/faure_moesm10.xlsx")
    pdz3_ref = {
        r["id_old"].strip(): r
        for r in csv.DictReader(io.StringIO(dl.fetch_text(params["allostery_pdz3_url"], "raw/p3/pdz3_ddg_cleaned.csv")))
        if r.get("id_old")
    }
    sh3_ref = {
        r["id_ref"].strip(): r
        for r in csv.DictReader(io.StringIO(dl.fetch_text(params["allostery_sh3_url"], "raw/p3/sh3_ddg_cleaned.csv")))
        if r.get("id_ref")
    }
    starr_csv_text = dl.fetch_text(params["bloom_ace2_csv_url"], "raw/p3/starr_rbd_single_mut.csv")
    bgym_zip = dl.fetch_file(params["bindinggym_zip_url"], "raw/p3/bindinggym_input.zip")
    abagym_text = dl.fetch_text(params["abagym_iface_url"], "raw/shared/AbAgym_data_full_interface.csv")

    structures: list[dict[str, Any]] = []
    seen_sids: set[str] = set()
    mutations: list[dict[str, Any]] = []
    dropped: dict[str, int] = defaultdict(int)

    def _add_structure(sid: str, row: dict[str, Any]) -> None:
        if sid not in seen_sids:
            seen_sids.add(sid)
            structures.append(row)

    # 1. Faure 2022 MoCHI TableS7 (PDZ3, SH3, GB1)
    f_rows = read_xlsx_sheet_rows(faure_xlsx, sheet_index=2)
    f_hdr = f_rows[0]
    f_idx = {h: i for i, h in enumerate(f_hdr)}
    wt_starts = [i for i, r in enumerate(f_rows) if len(r) > 1 and r[1] == "-0-"]
    faure_blocks: dict[str, list[dict[str, str]]] = {}
    for k, bname in enumerate(("mochi_gb1_igg", "mochi_psd95_pdz3", "mochi_grb2_sh3")):
        s = wt_starts[k] + 1
        e = wt_starts[k + 1] if k + 1 < len(wt_starts) else len(f_rows)
        recs = []
        for row in f_rows[s:e]:
            if len(row) < len(f_hdr):
                continue
            d = {h: row[i] for h, i in f_idx.items()}
            if d["Pos_ref"] in ("", "NA") or d["id"] == "-0-":
                continue
            recs.append(d)
        faure_blocks[bname] = recs

    faure_specs = [
        {"bench": "mochi_psd95_pdz3", "pdb": "1BE9", "para": ("A",), "anti": ("B",), "tch": "A", "cl": "MOCHI_PDZ3", "base": pdz3_ref, "bcol": "id"},
        {"bench": "mochi_grb2_sh3", "pdb": "2VWF", "para": ("A",), "anti": ("B",), "tch": "A", "cl": "MOCHI_SH3", "base": sh3_ref, "bcol": "id_ref"},
        {"bench": "mochi_gb1_igg", "pdb": "1FCC", "para": ("C",), "anti": ("A",), "tch": "C", "cl": "MOCHI_GB1", "base": {}, "bcol": "id"},
    ]
    for sp in faure_specs:
        pdb_id = sp["pdb"]
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], sp["para"], sp["anti"], out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p3_{pdb_id.lower()}"
        _add_structure(sid, _struct_row(sid, pdb_id, sp["para"], sp["anti"], cs, sp["cl"], "ppi", False, f"{rcsb_base}/{pdb_id}.cif.gz"))

        brecs = faure_blocks[sp["bench"]]
        wt_by_pos = {
            int(r["Pos_real"] if "Pos_real" in r else r["Pos_ref"]): r["id"][0]
            for r in brecs
            if r["id"] and r["id"][0] in AA_1TO3
        }
        pos_map = align_pos_map(wt_by_pos, cs.chains_poly[sp["tch"]])

        seen_ck: set[Any] = set()
        for r in brecs:
            p = int(r["Pos_ref"])
            mid = r["id"].strip()
            wt1, mut1 = mid[0], mid[-1]
            if p not in pos_map or wt1 not in AA_1TO3 or mut1 not in AA_1TO3 or wt1 == mut1:
                continue
            b_ddg = parse_float(r.get("b_ddg_pred"))
            f_ddg = parse_float(r.get("f_ddg_pred"))
            if b_ddg is None and f_ddg is None:
                continue
            rk, pdb_wt = pos_map[p]
            if pdb_wt != wt1:
                continue
            muts = ((rk, wt1, mut1),)
            ok, reason = validate_mutations(muts, cs.residue_map)
            if not ok:
                dropped[f"p3_{sp['bench']}_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = (rk, wt1, mut1)
            if ck in seen_ck:
                continue
            seen_ck.add(ck)
            mstr = format_mutations(muts)
            base_rec = sp["base"].get(r[sp["bcol"]], {}) if sp["base"] else {}
            ha_min = parse_float(r.get("HAmin_ligand"))
            meta = {
                "f_ddg_pred": f_ddg,
                "b_ddg_pred": b_ddg,
                "f_ddg_pred_sd": parse_float(r.get("f_ddg_pred_sd")),
                "b_ddg_pred_sd": parse_float(r.get("b_ddg_pred_sd")),
                "ha_min_ligand_a": ha_min,
                "pos_class": r.get("Pos_class") or base_rec.get("Pos_class") or "",
                "esm1v": parse_float(base_rec.get("ESM1v")),
                "esm1b": parse_float(base_rec.get("ESM1b")),
                "eve": parse_float(base_rec.get("EVE")),
                "am": parse_float(base_rec.get("AM")),
            }
            mutations.append(
                {
                    "entry_id": f"{sp['bench']}:{pdb_id}:{mstr}",
                    "structure_id": sid,
                    "pillar": 3,
                    "benchmark": sp["bench"],
                    "splits": [sp["bench"], "p3_mochi"],
                    "mutations": mstr,
                    "arity": 1,
                    "ddg_exp": float(b_ddg) if b_ddg is not None else None,
                    "ddg_exp_std": parse_float(r.get("b_ddg_pred_sd")) or 0.0,
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": "mochi_b_ddg_pred",
                    "raw_metric_value": float(b_ddg) if b_ddg is not None else None,
                    "ddg_stability_exp": float(f_ddg) if f_ddg is not None else None,
                    "assay_type": "ddPCA_MoCHI",
                    "is_censored": False,
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": False,
                    "target_type": "ppi",
                    "source_doi": FAURE_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps(meta, sort_keys=True),
                }
            )

    # 2. Weng 2024 KRAS MoCHI ddG across 5 partners (MaveDB urn:mavedb:00000115)
    mavedb_base = params["weng_kras_mavedb_base_url"].rstrip("/")
    kras_fold: dict[str, tuple[float, float | None]] = {}
    kras_bind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    wt_kras_by_pos: dict[int, str] = {}

    fold_csv = dl.fetch_text(f"{mavedb_base}/urn:mavedb:00000115-a-7/scores", "raw/p3/kras_mavedb_folding.csv")
    for rec in _parse_mavedb_kras_scores(fold_csv):
        wt_kras_by_pos[int(rec["Pos_real"])] = rec["wt_codon"]
        kras_fold[rec["id"]] = (float(rec["mean_kcal/mol"]), float(rec["std_kcal/mol"]))

    kras_mavedb_urns = [
        ("RAF1", "urn:mavedb:00000115-a-6"),
        ("PIK3CG", "urn:mavedb:00000115-a-4"),
        ("RALGDS", "urn:mavedb:00000115-a-5"),
        ("DARPin K27", "urn:mavedb:00000115-a-2"),
        ("DARPin K55", "urn:mavedb:00000115-a-1"),
    ]
    for assay, urn in kras_mavedb_urns:
        suffix = urn.split("-")[-1]
        bind_csv = dl.fetch_text(f"{mavedb_base}/{urn}/scores", f"raw/p3/kras_mavedb_{suffix}.csv")
        for rec in _parse_mavedb_kras_scores(bind_csv):
            wt_kras_by_pos[int(rec["Pos_real"])] = rec["wt_codon"]
            if rec["ddg_conf"]:
                kras_bind[assay].append(rec)

    kras_partners = [
        ("RAF1", "mochi_kras_raf1", "6VJJ", ("A",), ("B",), "A"),
        ("PIK3CG", "mochi_kras_pik3cg", "1HE8", ("B",), ("A",), "B"),
        ("RALGDS", "mochi_kras_ralgds", "1LFD", ("B",), ("A",), "B"),
        ("DARPin K27", "mochi_kras_darpin_k27", "5O2S", ("A",), ("B",), "A"),
        ("DARPin K55", "mochi_kras_darpin_k55", "5O2T", ("A",), ("B",), "A"),
    ]
    for assay, bench, pdb_id, para, anti, kch in kras_partners:
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], para, anti, out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p3_{pdb_id.lower()}"
        _add_structure(sid, _struct_row(sid, pdb_id, para, anti, cs, "MOCHI_KRAS", "ppi", False, f"{rcsb_base}/{pdb_id}.cif.gz"))
        pos_map = align_pos_map(wt_kras_by_pos, cs.chains_poly[kch])

        seen_ck = set()
        for r in kras_bind[assay]:
            pos = int(r["Pos_real"])
            wt1, mut1, mid = r["wt_codon"].strip(), r["mt_codon"].strip(), r["id"].strip()
            b_ddg = parse_float(r["mean_kcal/mol"])
            if pos not in pos_map or wt1 not in AA_1TO3 or mut1 not in AA_1TO3 or b_ddg is None:
                continue
            rk, _ = pos_map[pos]
            muts = ((rk, wt1, mut1),)
            ok, reason = validate_mutations(muts, cs.residue_map)
            if not ok:
                dropped[f"p3_{bench}_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = (rk, wt1, mut1)
            if ck in seen_ck:
                continue
            seen_ck.add(ck)
            mstr = format_mutations(muts)
            f_pair = kras_fold.get(mid)
            f_ddg = f_pair[0] if f_pair else None
            mutations.append(
                {
                    "entry_id": f"{bench}:{pdb_id}:{mstr}",
                    "structure_id": sid,
                    "pillar": 3,
                    "benchmark": bench,
                    "splits": [bench, "p3_mochi", "p3_mochi_kras"],
                    "mutations": mstr,
                    "arity": 1,
                    "ddg_exp": float(b_ddg),
                    "ddg_exp_std": parse_float(r.get("std_kcal/mol")) or 0.0,
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": f"mochi_kras_{assay}_ddg",
                    "raw_metric_value": float(b_ddg),
                    "ddg_stability_exp": float(f_ddg) if f_ddg is not None else None,
                    "assay_type": "ddPCA_MoCHI",
                    "is_censored": False,
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": False,
                    "target_type": "ppi",
                    "source_doi": WENG_KRAS_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps(
                        {
                            "b_ddg_pred": float(b_ddg),
                            "f_ddg_pred": f_ddg,
                            "b_ddg_pred_sd": parse_float(r.get("std_kcal/mol")),
                            "f_ddg_pred_sd": f_pair[1] if f_pair else None,
                        },
                        sort_keys=True,
                    ),
                }
            )

    # 3. Starr et al. (2020) SARS-CoV-2 RBD-ACE2 (6M0J)
    cs_6m0j = clean_structure_gemmi(cif_gz_by_pdb["6M0J"], ("E",), ("A",), out_format="cif", pdb_id_hint="6M0J")
    _add_structure("p3_6m0j", _struct_row("p3_6m0j", "6M0J", ("E",), ("A",), cs_6m0j, "SARS2_ACE2", "ppi", False, f"{rcsb_base}/6M0J.cif.gz"))
    rbd_map = align_pos_map({331 + i: aa for i, aa in enumerate(SARS2_RBD_SEQ_331_531)}, cs_6m0j.chains_poly["E"])
    seen_starr: set[Any] = set()
    for r in csv.DictReader(io.StringIO(starr_csv_text)):
        site_s = r.get("site_SARS2") or ""
        if not site_s.isdigit():
            continue
        pos = int(site_s)
        wt1 = (r.get("wildtype") or "").strip().upper()
        mut1 = (r.get("mutant") or "").strip().upper()
        bind_v = parse_float(r.get("bind_avg"))
        expr_v = parse_float(r.get("expr_avg"))
        if pos not in rbd_map or wt1 not in AA_1TO3 or mut1 not in AA_1TO3 or wt1 == mut1 or bind_v is None:
            continue
        rk, pdb_wt = rbd_map[pos]
        if pdb_wt != wt1:
            continue
        muts = ((rk, wt1, mut1),)
        ok, reason = validate_mutations(muts, cs_6m0j.residue_map)
        if not ok:
            dropped[f"p3_starr_{reason.split(':', 1)[0]}"] += 1
            continue
        ck = (rk, wt1, mut1)
        if ck in seen_starr:
            continue
        seen_starr.add(ck)
        mstr = format_mutations(muts)
        mutations.append(
            {
                "entry_id": f"starr_rbd_ace2:6M0J:{mstr}",
                "structure_id": "p3_6m0j",
                "pillar": 3,
                "benchmark": "starr_rbd_ace2",
                "splits": ["starr_rbd_ace2", "p3_dms_fold_bind"],
                "mutations": mstr,
                "arity": 1,
                "ddg_exp": float(-bind_v),
                "ddg_exp_std": 0.0,
                "ddg_units": "neg_delta_log10_Kd",
                "raw_metric_name": "bind_avg",
                "raw_metric_value": float(bind_v),
                "ddg_stability_exp": float(-expr_v) if expr_v is not None else None,
                "assay_type": "Tite-Seq_SSM",
                "is_censored": False,
                "temperature_k": DEFAULT_TEMP_K,
                "is_antibody": False,
                "target_type": "ppi",
                "source_doi": STARR_DOI,
                "license": "CC-BY-4.0",
                "extra_json": json.dumps({"bind_avg": bind_v, "expr_avg": expr_v}, sort_keys=True),
            }
        )

    # 4. BindingGYM 5 DMS panels (all valid entries retained; 700-variant subset tagged in splits for CD19)
    bgym_panels = [
        {"bench": "bgym_bh3_bclxl", "csv": "BH3_Bcl-xL_normed_1PQ1.csv", "pdb": "1PQ1", "para": ("B",), "anti": ("A",), "cl": "BH3_BCLXL", "tt": "ppi", "ab": False, "sub_n": None},
        {"bench": "bgym_bh3_mcl1", "csv": "BH3_Mcl-1_normed_3KZ0.csv", "pdb": "3KZ0", "para": ("C",), "anti": ("A",), "cl": "BH3_MCL1", "tt": "ppi", "ab": False, "sub_n": None},
        {"bench": "bgym_5a12_ang2", "csv": "5A12_Ang2_fitness_4ZFG.csv", "pdb": "4ZFG", "para": ("H", "L"), "anti": ("A",), "cl": "ANG2_5A12", "tt": "antibody_ag", "ab": True, "sub_n": None},
        {"bench": "bgym_zdomain_zpa963", "csv": "Z-domain_ZpA963_HL2_fitness_2M5A.csv", "pdb": "2M5A", "para": ("A",), "anti": ("B",), "cl": "ZDOM_ZPA963", "tt": "ppi", "ab": False, "sub_n": None},
        {"bench": "bgym_cd19_fmc63", "csv": "CD19_FMC63_Fitness_7URV.csv", "pdb": "7URV", "para": ("D",), "anti": ("C",), "cl": "CD19_FMC63", "tt": "antibody_ag", "ab": True, "sub_n": 700},
    ]
    with zipfile.ZipFile(bgym_zip) as z:
        for bp in bgym_panels:
            pdb_id = bp["pdb"]
            cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], bp["para"], bp["anti"], out_format="cif", pdb_id_hint=pdb_id)
            sid = f"p3_{pdb_id.lower()}"
            _add_structure(sid, _struct_row(sid, pdb_id, bp["para"], bp["anti"], cs, bp["cl"], bp["tt"], bp["ab"], f"{rcsb_base}/{pdb_id}.cif.gz"))
            rows = list(csv.DictReader(io.StringIO(z.read("input/Binding_substitutions_DMS/" + bp["csv"]).decode("utf-8-sig"))))
            if not rows:
                continue
            wt_seqs = ast.literal_eval(rows[0]["wildtype_sequence"])
            ch_maps: dict[str, tuple[str, dict[int, tuple[ResidueKey, str]]]] = {}
            for ch, wseq in wt_seqs.items():
                if ch in cs.chains_poly:
                    m, _, _ = align_query_to_chain_rids(wseq.replace("X", "A"), cs.chains_poly[ch])
                    ch_maps[ch] = (wseq, m)

            panel_rows: list[dict[str, Any]] = []
            seen_ck = set()
            for r in rows:
                sc = parse_float(r.get("DMS_score"))
                if sc is None:
                    continue
                mut_dict = ast.literal_eval(r["mutant"])
                muts: list[tuple[ResidueKey, str, str]] = []
                bad = False
                for ch, mut_spec in mut_dict.items():
                    if not mut_spec or ch not in ch_maps:
                        continue
                    wseq, idx_map = ch_maps[ch]
                    for tok in mut_spec.split(":"):
                        tok = tok.strip()
                        if len(tok) < 3:
                            continue
                        wt1, mut1 = tok[0], tok[-1]
                        pos_0 = int(tok[1:-1]) - 1
                        if pos_0 not in idx_map or wt1 not in AA_1TO3 or mut1 not in AA_1TO3 or wseq[pos_0] != wt1:
                            bad = True
                            break
                        muts.append((idx_map[pos_0][0], wt1, mut1))
                    if bad:
                        break
                if bad or not muts:
                    continue
                ok, reason = validate_mutations(muts, cs.residue_map)
                if not ok:
                    dropped[f"p3_{bp['bench']}_{reason.split(':', 1)[0]}"] += 1
                    continue
                ck = tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))
                if ck in seen_ck:
                    continue
                seen_ck.add(ck)
                mstr = format_mutations(muts)
                panel_rows.append(
                    {
                        "entry_id": f"{bp['bench']}:{pdb_id}:{mstr}",
                        "structure_id": sid,
                        "pillar": 3,
                        "benchmark": bp["bench"],
                        "splits": [bp["bench"], "p3_bindinggym"],
                        "mutations": mstr,
                        "arity": len(muts),
                        "ddg_exp": float(-sc),
                        "ddg_exp_std": 0.0,
                        "ddg_units": "neg_dms_fitness",
                        "raw_metric_name": "BindingGYM_DMS_score",
                        "raw_metric_value": float(sc),
                        "ddg_stability_exp": None,
                        "assay_type": "BindingGYM_DMS",
                        "is_censored": False,
                        "temperature_k": DEFAULT_TEMP_K,
                        "is_antibody": bp["ab"],
                        "target_type": bp["tt"],
                        "source_doi": BINDINGGYM_DOI,
                        "license": "MIT",
                        "extra_json": json.dumps({"bgym_dms_score": float(sc)}, sort_keys=True),
                    }
                )
            if bp["sub_n"] is not None and len(panel_rows) > bp["sub_n"]:
                rng = random.Random(2025)
                singles = [x for x in panel_rows if x["arity"] == 1]
                multis = [x for x in panel_rows if x["arity"] > 1]
                rng.shuffle(multis)
                chosen_eids = {x["entry_id"] for x in (singles + multis)[: bp["sub_n"]]}
                for x in panel_rows:
                    if x["entry_id"] in chosen_eids:
                        x["splits"].append("bgym_cd19_subsample_700")
            mutations.extend(panel_rows)

    # 5. AbAgym non-HIV (6 panels)
    ag_by_dms: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in csv.DictReader(io.StringIO(abagym_text)):
        ag_by_dms[r["DMS_name"].strip()].append(r)

    ag_specs = [
        {"bench": "abagym_s309", "dms": "COVID-19_2021d_S309", "pdb": "7R6W", "para": ("H", "L"), "anti": ("R",), "cmap": {"A": "R"}, "cl": "SARS2_S309"},
        {"bench": "abagym_ly1404", "dms": "COVID-19_2022_LY-CoV1404", "pdb": "7MMO", "para": ("A", "B"), "anti": ("C",), "cmap": {"A": "C"}, "cl": "SARS2_LY1404"},
        {"bench": "abagym_fi6v", "dms": "Influenza_2018_FI6V", "pdb": "3ZTN", "para": ("H", "L"), "anti": ("A", "B"), "cmap": {}, "cl": "FLU_FI6V"},
        {"bench": "abagym_lassa_121f", "dms": "Lassa_2024_121F", "pdb": "7UOV", "para": ("H", "L"), "anti": ("A", "a"), "cmap": {}, "cl": "LASSA_121F"},
        {"bench": "abagym_tanezumab", "dms": "NGF_2018_tanezumab", "pdb": "4EDW", "para": ("H", "L"), "anti": ("V",), "cmap": {"A": "V", "B": "V"}, "cl": "NGF_TANEZUMAB"},
        {"bench": "abagym_cetuximab", "dms": "EGFR_2013_Cetuximab", "pdb": "1YY9", "para": ("D", "C"), "anti": ("A",), "cmap": {"H": "D", "L": "C"}, "cl": "EGFR_CETUXIMAB"},
    ]
    for ap in ag_specs:
        pdb_id = ap["pdb"]
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], ap["para"], ap["anti"], out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p3_{pdb_id.lower()}"
        _add_structure(sid, _struct_row(sid, pdb_id, ap["para"], ap["anti"], cs, ap["cl"], "antibody_ag", True, f"{rcsb_base}/{pdb_id}.cif.gz"))
        res_idx = {
            (ch, f"{rk.resseq}{rk.icode}".upper()): (rk, aa1)
            for ch, poly in cs.chains_poly.items()
            for rk, aa1 in zip(poly.rids, poly.seq_str)
        }
        cmap = ap["cmap"]
        seen_ck = set()
        for r in ag_by_dms.get(ap["dms"], []):
            sc = parse_float(r.get("DMS_score"))
            wt1, mut1 = r["wildtype"].strip().upper(), r["mutation"].strip().upper()
            if sc is None or wt1 not in AA_1TO3 or mut1 not in AA_1TO3 or wt1 == mut1:
                continue
            rch = cmap.get(r["chain"].strip(), r["chain"].strip())
            hit = res_idx.get((rch, r["site"].strip().upper()))
            if hit is None or hit[1] != wt1:
                continue
            muts = ((hit[0], wt1, mut1),)
            ok, reason = validate_mutations(muts, cs.residue_map)
            if not ok:
                dropped[f"p3_{ap['bench']}_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = (hit[0], wt1, mut1)
            if ck in seen_ck:
                continue
            seen_ck.add(ck)
            mstr = format_mutations(muts)
            mutations.append(
                {
                    "entry_id": f"{ap['bench']}:{pdb_id}:{mstr}",
                    "structure_id": sid,
                    "pillar": 3,
                    "benchmark": ap["bench"],
                    "splits": [ap["bench"], "p3_abagym_nonhiv"],
                    "mutations": mstr,
                    "arity": 1,
                    "ddg_exp": float(sc),
                    "ddg_exp_std": 0.0,
                    "ddg_units": "escape_score",
                    "raw_metric_name": "AbAgym_DMS_score",
                    "raw_metric_value": float(sc),
                    "ddg_stability_exp": None,
                    "assay_type": "AbAgym_escape_DMS",
                    "is_censored": False,
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": True,
                    "target_type": "antibody_ag",
                    "source_doi": ABAGYM_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps(
                        {
                            "abagym_mut_name": r["mut_name"],
                            "closest_dist_a": parse_float(r.get("closest_interface_atom_distance")),
                        },
                        sort_keys=True,
                    ),
                }
            )

    # 6. FLAb paired thermostability + binding panels
    flab_specs = [
        {"bench": "flab_hutchinson_d44", "pdb": "1MLC", "para": ("B", "A"), "anti": ("E",), "cl": "HEWL_D44_1", "kd": f"{flab_bind_base}/hutchinson2023enhancement_top200kd_igg.csv", "kcol": "-log10(KD M IgG)", "tm": f"{flab_thermo_base}/hutchinson2023enhancement_top200tm1_igg.csv", "tcol": "Tm1 (C) Thermostability (IgG)", "doi": "10.1080/19420862.2024.2362775"},
        {"bench": "flab_rosace_adalimumab", "pdb": "3WD5", "para": ("H", "L"), "anti": ("A",), "cl": "TNF_ADALIMUMAB", "kd": f"{flab_bind_base}/rosace2023automated_kd_adalimumab.csv", "kcol": "-log10( KD (M) )", "tm": f"{flab_thermo_base}/rosace2023automated_tm1_adalimumab.csv", "tcol": "Tm (C) rep1", "doi": "10.1038/s41467-023-37668-6"},
        {"bench": "flab_rosace_golimumab", "pdb": "5YOY", "para": ("G", "D"), "anti": ("A", "B", "C"), "cl": "TNF_GOLIMUMAB", "kd": f"{flab_bind_base}/rosace2023automated_kd_golimumab.csv", "kcol": "-log10(KD (M) )", "tm": f"{flab_thermo_base}/rosace2023automated_tm1_golimumab.csv", "tcol": "Tm (C) rep1", "doi": "10.1038/s41467-023-37668-6"},
        {"bench": "flab_shane_tz_dsf", "pdb": "1N8Z", "para": ("B", "A"), "anti": ("C",), "cl": "HER2_TRASTUZUMAB", "kd": f"{flab_bind_base}/shanehsazzadeh2023unlocking_kd_hher2_fab.csv", "kcol": "-log(KD (M) )", "tm": f"{flab_thermo_base}/shanehsazzadeh2023unlocking_DSF1.csv", "tcol": "DSF - IP #1 (oC)", "doi": "10.1101/2023.01.08.523187"},
    ]
    for sp in flab_specs:
        pdb_id = sp["pdb"]
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], sp["para"], sp["anti"], out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p3_{pdb_id.lower()}"
        _add_structure(sid, _struct_row(sid, pdb_id, sp["para"], sp["anti"], cs, sp["cl"], "antibody_ag", True, f"{rcsb_base}/{pdb_id}.cif.gz"))
        h_poly, l_poly = cs.chains_poly[sp["para"][0]], cs.chains_poly[sp["para"][1]]
        kd_rows = list(csv.DictReader(io.StringIO(dl.fetch_text(sp["kd"], f"raw/p3/{sp['bench']}_kd.csv"))))
        tm_rows = list(csv.DictReader(io.StringIO(dl.fetch_text(sp["tm"], f"raw/p3/{sp['bench']}_tm.csv"))))
        tm_by_seq = {
            (tr["heavy"].strip(), tr["light"].strip()): tv
            for tr in tm_rows
            if (tv := parse_float(tr.get(sp["tcol"]))) is not None
        }
        wt_h_len, wt_l_len = len(kd_rows[0]["heavy"].strip()), len(kd_rows[0]["light"].strip())
        h_map, _, _ = align_query_to_chain_rids(h_poly.seq_str, h_poly)
        l_map, _, _ = align_query_to_chain_rids(l_poly.seq_str, l_poly)

        pkds = [pv for r in kd_rows if (pv := parse_float(r.get(sp["kcol"]))) is not None]
        tms = [tm_by_seq[(r["heavy"].strip(), r["light"].strip())] for r in kd_rows if (r["heavy"].strip(), r["light"].strip()) in tm_by_seq]
        wt_pkd = _median(pkds)
        wt_tm = _median(tms) if tms else None
        for r in kd_rows:
            hs, ls = r["heavy"].strip(), r["light"].strip()
            if hs == h_poly.seq_str[: len(hs)] and ls == l_poly.seq_str[: len(ls)]:
                pv = parse_float(r.get(sp["kcol"]))
                if pv is not None:
                    wt_pkd = pv
                if (hs, ls) in tm_by_seq:
                    wt_tm = tm_by_seq[(hs, ls)]
                break

        seen_ck = set()
        for r in kd_rows:
            hs, ls = r["heavy"].strip(), r["light"].strip()
            if len(hs) > len(h_poly.seq_str) or len(ls) > len(l_poly.seq_str) or len(hs) != wt_h_len or len(ls) != wt_l_len:
                continue
            pv = parse_float(r.get(sp["kcol"]))
            if pv is None:
                continue
            muts: list[tuple[ResidueKey, str, str]] = []
            bad = False
            for idx, (wc, mc) in enumerate(zip(h_poly.seq_str[: len(hs)], hs)):
                if wc != mc:
                    if wc not in AA_1TO3 or mc not in AA_1TO3 or idx not in h_map:
                        bad = True
                        break
                    muts.append((h_map[idx][0], h_map[idx][1], mc))
            if not bad:
                for idx, (wc, mc) in enumerate(zip(l_poly.seq_str[: len(ls)], ls)):
                    if wc != mc:
                        if wc not in AA_1TO3 or mc not in AA_1TO3 or idx not in l_map:
                            bad = True
                            break
                        muts.append((l_map[idx][0], l_map[idx][1], mc))
            if bad or not muts:
                continue
            ok, reason = validate_mutations(muts, cs.residue_map)
            if not ok:
                dropped[f"p3_{sp['bench']}_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))
            if ck in seen_ck:
                continue
            seen_ck.add(ck)
            mstr = format_mutations(muts)
            tm_val = tm_by_seq.get((hs, ls))
            neg_dtm = (wt_tm - tm_val) if (wt_tm is not None and tm_val is not None) else None
            mutations.append(
                {
                    "entry_id": f"{sp['bench']}:{pdb_id}:{mstr}",
                    "structure_id": sid,
                    "pillar": 3,
                    "benchmark": sp["bench"],
                    "splits": [sp["bench"], "p3_flab_paired"],
                    "mutations": mstr,
                    "arity": len(muts),
                    "ddg_exp": float(RT_LN10_KCAL * (wt_pkd - pv)),
                    "ddg_exp_std": 0.0,
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": sp["kcol"],
                    "raw_metric_value": float(pv),
                    "ddg_stability_exp": float(neg_dtm) if neg_dtm is not None else None,
                    "assay_type": "FLAb_Kd_Tm",
                    "is_censored": False,
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": True,
                    "target_type": "antibody_ag",
                    "source_doi": sp["doi"],
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps({"pKd": pv, "Tm_C": tm_val, "wt_pKd": wt_pkd, "wt_Tm_C": wt_tm}, sort_keys=True),
                }
            )

    print(f"[Pillar 3] Done: {len(structures)} structures, {len(mutations)} mutations", flush=True)
    return structures, mutations, dict(dropped)
