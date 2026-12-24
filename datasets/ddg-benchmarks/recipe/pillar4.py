"""Pillar 4 builder: Cao 2022 de novo miniproteins, ATLAS TCR-pMHC, VHH nanobodies, and 4-4-20 hapten."""

from __future__ import annotations

import csv
import gzip
import io
import json
import math
import re
import tarfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import gemmi
import numpy as np

from common import (
    AA_1TO3,
    AA_3TO1,
    DEFAULT_TEMP_K,
    NULL_TOKENS,
    R_KCAL_MOL_K,
    ChainPolyInfo,
    CleanedStructure,
    DownloadTracker,
    ResidueKey,
    align_query_to_chain_rids,
    clean_structure_gemmi,
    fix_pdb_text,
    format_mutations,
    parse_float,
    read_xlsx_sheet_indexed,
    validate_mutations,
)

CAO2022_DOI = "10.1038/s41586-022-04654-9"
ATLAS_DOI = "10.1002/prot.25260"
SKEMPI2_DOI = "10.1093/bioinformatics/bty635"
SULEA2019_DOI = "10.1080/19420862.2019.1604917"
NBTHERMO_DOI = "10.1093/bioinformatics/btad091"
ADAMS2017_DOI = "10.7554/eLife.23156"

_CAO_SLUG_MAP: dict[str, str] = {
    "H3_mb": "h3_mb",
    "TrkA_mb": "trka_mb",
    "FGFR2_mb": "fgfr2_mb",
    "EGFRn_mb": "egfrn_mb",
    "EGFRc_mb": "egfrc_mb",
    "PDGFR_mb": "pdgfr_mb",
    "InsulinR_mb": "insulinr_mb",
    "IGF1R_mb": "igf1r_mb",
    "Tie2_mb": "tie2_mb",
    "IL7Rα_mb": "il7ra_mb",
    "CD3δ_mb": "cd3d_mb",
    "TGF-β_mb": "tgfb_mb",
    "VirB8_mb": "virb8_mb",
    "LCB1": "lcb1",
    "LCB3": "lcb3",
}


def _compute_cao_ddg(kd_lb: float, kd_ub: float, kd_wt: float, *, low_conf: bool) -> tuple[float | None, float | None, bool]:
    if not math.isfinite(kd_lb) or kd_lb <= 0.0 or kd_wt <= 0.0:
        return None, None, True
    rt = R_KCAL_MOL_K * DEFAULT_TEMP_K
    finite_ub = math.isfinite(kd_ub) and kd_ub >= kd_lb
    censored = (not finite_ub) or bool(low_conf)
    if finite_ub:
        kd_mid = math.sqrt(kd_lb * kd_ub)
        ddg = rt * math.log(kd_mid / kd_wt)
        ddg_std = 0.5 * rt * math.log(kd_ub / kd_lb) if kd_ub > kd_lb else 0.0
        return float(ddg), float(ddg_std), censored
    return float(rt * math.log(kd_lb / kd_wt)), None, True


def _extract_all_poly_from_cif_gz(cif_gz: Path) -> dict[str, ChainPolyInfo]:
    """Read raw mmCIF.gz polymer chains + CA coords via gemmi for ATLAS chain inference."""
    with gzip.open(cif_gz, "rt", encoding="utf-8", errors="replace") as fh:
        doc = gemmi.cif.read_string(fh.read())
    st = gemmi.make_structure_from_block(doc.sole_block())
    model = st[0]
    out: dict[str, ChainPolyInfo] = {}
    for ch in model:
        letters: list[str] = []
        rids: list[ResidueKey] = []
        coords: list[tuple[float, float, float] | None] = []
        for res in ch:
            rname = res.name.strip().upper()
            if rname == "MSE":
                rname = "MET"
            aa1 = AA_3TO1.get(rname)
            if aa1 is None:
                continue
            if not (res.find_atom("N", "*") and res.find_atom("CA", "*") and res.find_atom("C", "*")):
                continue
            if res.het_flag == "H" and res.name.strip().upper() != "MSE":
                continue
            icode = "" if res.seqid.icode in (" ", "\x00", "") else res.seqid.icode.strip()
            rids.append(ResidueKey(ch.name, int(res.seqid.num), icode))
            letters.append(aa1)
            ca = res.find_atom("CA", "*")
            coords.append((float(ca.pos.x), float(ca.pos.y), float(ca.pos.z)) if ca else None)
        if letters and ch.name not in out:
            out[ch.name] = ChainPolyInfo(ch.name, "".join(letters), tuple(rids), coords)
    return out


def _infer_atlas_chains(
    poly: dict[str, ChainPolyInfo],
    pep_seq_hint: str,
    tcr_mut_chains: set[str],
    mhc_mut_chains: set[str],
) -> tuple[str, tuple[str, ...], tuple[str, ...]] | None:
    pep_cands = []
    for ch, info in poly.items():
        if 7 <= len(info.seq_str) <= 28:
            if info.seq_str == pep_seq_hint:
                pep_cands.append((0, ch, info))
            elif pep_seq_hint and (pep_seq_hint in info.seq_str or info.seq_str in pep_seq_hint):
                pep_cands.append((1, ch, info))
            else:
                pep_cands.append((2 + abs(len(info.seq_str) - len(pep_seq_hint)), ch, info))
    if not pep_cands:
        return None

    def _pts(info: ChainPolyInfo) -> np.ndarray:
        vals = [c for c in info.ca_coords if c is not None]
        return np.asarray(vals, dtype=np.float64) if vals else np.zeros((0, 3), dtype=np.float64)

    def _min_dist(c1: ChainPolyInfo, c2: ChainPolyInfo) -> float:
        p1, p2 = _pts(c1), _pts(c2)
        if len(p1) == 0 or len(p2) == 0:
            return 999.0
        d = np.linalg.norm(p1[:, None, :] - p2[None, :, :], axis=-1)
        return float(np.min(d))

    best_pep = None
    for rank, ch, info in sorted(pep_cands, key=lambda x: (x[0], x[1])):
        tcr_d = min((_min_dist(info, poly[tc]) for tc in tcr_mut_chains if tc in poly), default=0.0)
        key = (rank, 0 if tcr_d < 15.0 else 1, tcr_d, ch)
        if best_pep is None or key < best_pep[0]:
            best_pep = (key, ch, info)
    assert best_pep is not None
    pep_ch, pep_info = best_pep[1], best_pep[2]

    near_pep = [ch for ch, info in poly.items() if ch != pep_ch and _min_dist(pep_info, info) <= 16.0]
    for tc in sorted(tcr_mut_chains):
        if tc in poly and tc != pep_ch and tc not in near_pep:
            near_pep.append(tc)
    for mc in sorted(mhc_mut_chains):
        if mc in poly and mc != pep_ch and mc not in near_pep:
            near_pep.append(mc)

    tcr_set = {tc for tc in tcr_mut_chains if tc in poly}
    if not tcr_set and all(c in poly for c in ("D", "E")):
        tcr_set = {"D", "E"}
    for ch in list(near_pep):
        if ch in tcr_set or ch in mhc_mut_chains or len(poly[ch].seq_str) < 85:
            continue
        if any(_min_dist(poly[ch], poly[tc]) <= 6.5 for tc in tcr_set):
            pts_p, pts_c = _pts(pep_info), _pts(poly[ch])
            dmat = np.linalg.norm(pts_p[:, None, :] - pts_c[None, :, :], axis=-1)
            if int(np.sum(np.min(dmat, axis=1) <= 7.0)) < max(5, len(pts_p) - 2):
                tcr_set.add(ch)
    if not tcr_set:
        return None

    mhc_seed = {mc for mc in mhc_mut_chains if mc in poly and mc not in tcr_set}
    if not mhc_seed:
        non_tcr = [ch for ch in near_pep if ch not in tcr_set and len(poly[ch].seq_str) >= 85]
        if non_tcr:
            mhc_seed.add(min(non_tcr, key=lambda c: _min_dist(pep_info, poly[c])))
    mhc_all = set(mhc_seed)
    for ch, info in poly.items():
        if ch == pep_ch or ch in tcr_set or ch in mhc_all or len(info.seq_str) < 80:
            continue
        if any(_min_dist(info, poly[mc]) <= 6.5 for mc in mhc_seed):
            mhc_all.add(ch)
    anti_set = mhc_all | {pep_ch}
    if not anti_set:
        return None
    return pep_ch, tuple(sorted(tcr_set)), tuple(sorted(anti_set))


def _parse_atlas_single_token(tok: str) -> tuple[str, int, str, str] | None:
    m = re.match(r"^([A-Za-z])(-?\d+)([A-Za-z]?)([A-Za-z])$", tok.strip())
    if not m:
        return None
    return m.group(1).upper(), int(m.group(2)), m.group(3).upper(), m.group(4).upper()


def _struct_row_p4(
    sid: str,
    pdb_id: str,
    para: tuple[str, ...],
    anti: tuple[str, ...],
    cs: CleanedStructure,
    cl_id: str,
    target_type: str,
    is_ab: bool,
    is_hm: bool,
    src_kind: str,
    url: str,
    lic: str,
) -> dict[str, Any]:
    return {
        "structure_id": sid,
        "pdb_id": pdb_id,
        "structure_source": src_kind,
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
        "is_homology_model": is_hm,
        "format": cs.fmt,
        "structure_text": cs.structure_text,
        "source_url": url,
        "license": lic,
    }


def build_pillar4(
    params: dict[str, Any],
    work_dir: Path,
    dl: DownloadTracker,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Build Pillar 4 structures and mutations (Cao2022, ATLAS, VHH, 4-4-20 hapten)."""
    p4_dir = work_dir / "pillar4"
    rcsb_base = params["rcsb_cif_base_url"].rstrip("/")

    print("[Pillar 4] Downloading Cao 2022, ATLAS, VHH, and 4-4-20 hapten assets...", flush=True)
    moesm4_gz = dl.fetch_file(params["cao2022_moesm4_url"], "raw/p4/cao2022_moesm4.tar.gz")
    pdbs_tgz = dl.fetch_file(params["cao2022_pdbs_url"], "raw/p4/scripts_and_main_pdbs.tar.gz")
    atlas_xlsx = dl.fetch_file(params["atlas_xlsx_url"], "raw/p4/ATLAS.xlsx")
    sk_csv = dl.fetch_file(params["skempi_csv_url"], "raw/p1/skempi_v2.csv")
    sulea_text = dl.fetch_text(params["flab_sulea_tm_url"], "raw/p4/sulea2019_sdAb_tm.csv")
    nbthermo_text = dl.fetch_text(params["flab_nbthermo_url"], "raw/p4/tresanco2023_nbthermo.csv")
    adams_tite_text = dl.fetch_text(params["flab_adams_titeseq_url"], "raw/p4/adams2017_titeseq.csv")
    adams_flow_text = dl.fetch_text(params["flab_adams_flow_url"], "raw/p4/adams2017_flow.csv")

    structures: list[dict[str, Any]] = []
    seen_sids: set[str] = set()
    mutations: list[dict[str, Any]] = []
    dropped: dict[str, int] = defaultdict(int)

    def _add_structure(sid: str, row: dict[str, Any]) -> None:
        if sid not in seen_sids:
            seen_sids.add(sid)
            structures.append(row)

    # 1. Cao et al. (2022) 15 de novo miniproteins
    mainline_seqs: dict[str, str] = {}
    rename_map: dict[str, str] = {}
    aff_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    wt_kd_by_pref: dict[str, float] = {}

    with tarfile.open(moesm4_gz, "r:gz") as tf:
        seq_txt = tf.extractfile("supplemental_files/ngs_analysis/ssm_heatmaps/mainline_binders_for_manuscript/mainline.seq").read().decode("utf-8")
        for line in seq_txt.splitlines():
            parts = line.split()
            if len(parts) == 2:
                mainline_seqs[parts[1]] = parts[0]
        ren_txt = tf.extractfile("supplemental_files/ngs_analysis/ssm_heatmaps/mainline_binders_for_manuscript/rename_table.list").read().decode("utf-8")
        for line in ren_txt.splitlines():
            parts = line.split()
            if len(parts) == 2:
                rename_map[parts[0]] = parts[1]
        aff_txt = tf.extractfile("supplemental_files/ngs_analysis/ssm_heatmaps/mainline_binders_for_manuscript/mainline_affinity.sc").read().decode("utf-8")
        lines = aff_txt.splitlines()
        hdr = lines[0].split()
        idx_map = {h: i for i, h in enumerate(hdr)}
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < len(hdr):
                continue
            desc = parts[idx_map["description"]]
            pref = desc.split("__", 1)[0]
            kd_lb = parse_float(parts[idx_map["kd_lb"]])
            kd_ub_raw = parts[idx_map["kd_ub"]].lower()
            kd_ub = float("inf") if kd_ub_raw == "inf" else (parse_float(parts[idx_map["kd_ub"]]) or float("nan"))
            low_conf = parts[idx_map["low_conf"]].lower() in ("true", "1")
            if desc.endswith("__native"):
                if kd_lb is not None and kd_lb > 0.0:
                    wt_kd_by_pref[pref] = math.sqrt(kd_lb * kd_ub) if (math.isfinite(kd_ub) and kd_ub >= kd_lb) else kd_lb
                continue
            toks = desc.split("__")
            if len(toks) != 3 or not toks[1].isdigit() or kd_lb is None:
                continue
            aff_rows[pref].append({"pos": int(toks[1]), "mut_aa": toks[2].strip().upper(), "kd_lb": kd_lb, "kd_ub": kd_ub, "low_conf": low_conf, "target": parts[idx_map["target"]]})

    cao_pdb_dir = p4_dir / "cao2022_pdbs"
    cao_pdb_dir.mkdir(parents=True, exist_ok=True)
    cao_paths: dict[str, Path] = {}
    with tarfile.open(pdbs_tgz, "r:gz") as tf:
        members = tf.getnames()
        for pref, orig_name in rename_map.items():
            slug = _CAO_SLUG_MAP[pref]
            dest = cao_pdb_dir / f"{slug}.pdb"
            if not dest.is_file():
                cands = [n for n in members if "design_models_ssm_natives/" in n and n.endswith(orig_name + ".pdb")]
                if not cands:
                    raise RuntimeError(f"Missing Rosetta PDB for Cao2022 {pref} ({orig_name})")
                raw_pdb = tf.extractfile(cands[0]).read().decode("utf-8", errors="replace")
                dest.write_text(fix_pdb_text(raw_pdb, strip_rosetta=True), encoding="utf-8")
            cao_paths[pref] = dest

    for pref, slug in _CAO_SLUG_MAP.items():
        bench = f"cao2022_{slug}"
        sid = f"p4_{bench}"
        wt_seq = mainline_seqs[pref]
        kd_wt = wt_kd_by_pref[pref]
        cs = clean_structure_gemmi(cao_paths[pref], ("A",), ("B",), out_format="pdb", pdb_id_hint=slug.upper(), strip_rosetta=True)
        chain_a_rids = cs.chains_poly["A"].rids
        if len(chain_a_rids) != len(wt_seq):
            raise RuntimeError(f"Cao2022 {pref}: chain A len {len(chain_a_rids)} != mainline.seq {len(wt_seq)}")
        _add_structure(sid, _struct_row(sid, slug.upper(), ("A",), ("B",), cs, f"CAO2022_{slug.upper()}", "denovo_miniprotein", False, True, "cao2022_rosetta_design", params["cao2022_pdbs_url"], "CC-BY-4.0"))

        seen_ck: set[Any] = set()
        for r in aff_rows[pref]:
            pos, mut1 = r["pos"], r["mut_aa"]
            if pos < 1 or pos > len(wt_seq) or mut1 not in AA_1TO3:
                continue
            wt1 = wt_seq[pos - 1]
            if mut1 == wt1:
                continue
            ddg, ddg_std, censored = _compute_cao_ddg(r["kd_lb"], r["kd_ub"], kd_wt, low_conf=r["low_conf"])
            if ddg is None:
                continue
            rk = chain_a_rids[pos - 1]
            muts = ((rk, wt1, mut1),)
            ok, reason = validate_mutations(muts, cs.residue_map)
            if not ok:
                dropped[f"p4_{bench}_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = (rk, wt1, mut1)
            if ck in seen_ck:
                continue
            seen_ck.add(ck)
            mstr = format_mutations(muts)
            mutations.append(
                {
                    "entry_id": f"{bench}:{mstr}",
                    "structure_id": sid,
                    "pillar": 4,
                    "benchmark": bench,
                    "splits": [bench, "p4_cao2022_denovo"],
                    "mutations": mstr,
                    "arity": 1,
                    "ddg_exp": float(ddg),
                    "ddg_exp_std": ddg_std,
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": "titrated_kd_lb_nM",
                    "raw_metric_value": float(r["kd_lb"]),
                    "ddg_stability_exp": None,
                    "assay_type": "yeast_display_SSM",
                    "is_censored": bool(censored),
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": False,
                    "target_type": "denovo_miniprotein",
                    "source_doi": CAO2022_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps(
                        {
                            "pref": pref,
                            "target": r["target"],
                            "kd_wt_nm": kd_wt,
                            "kd_lb_nm": r["kd_lb"],
                            "kd_ub_nm": None if not math.isfinite(r["kd_ub"]) else r["kd_ub"],
                            "low_conf": r["low_conf"],
                        },
                        sort_keys=True,
                    ),
                }
            )

    # 2. ATLAS TCR-pMHC
    raw_rows = read_xlsx_sheet_indexed(atlas_xlsx, sheet_index=1)
    hdr_a = raw_rows[0]
    inv_a = {name.strip(): idx for idx, name in hdr_a.items()}

    def _get_a(r: dict[int, str], col: str) -> str:
        idx = inv_a.get(col)
        return str(r.get(idx, "")).strip() if idx is not None else ""

    atlas_by_pdb: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in raw_rows[1:]:
        ddg = parse_float(_get_a(row, "Delta_DeltaG_kcal_per_mol"))
        if ddg is None:
            continue
        tmpl, true_p = _get_a(row, "template_PDB").upper(), _get_a(row, "true_PDB").upper()
        pdb_id = tmpl if (len(tmpl) == 4 and tmpl.isalnum()) else (true_p if (len(true_p) == 4 and true_p.isalnum()) else "")
        if not pdb_id:
            continue
        tm, mm, pm = _get_a(row, "TCR_mut"), _get_a(row, "MHC_mut"), _get_a(row, "PEP_mut")
        if all(x.lower() in NULL_TOKENS or x.upper() == "WT" for x in (tm, mm, pm)):
            continue
        atlas_by_pdb[pdb_id].append(
            {
                "tcr_name": _get_a(row, "TCRname"),
                "mhc_name": _get_a(row, "MHCname"),
                "pep_seq": _get_a(row, "PEPseq").upper(),
                "tcr_mut": tm,
                "tcr_pdb_chain": _get_a(row, "TCR_PDB_chain"),
                "mhc_mut": mm,
                "mhc_mut_chain": _get_a(row, "MHC_mut_chain"),
                "pep_mut": pm,
                "ddg_exp": float(ddg),
                "temp_k": parse_float(_get_a(row, "Temperature_K")) or DEFAULT_TEMP_K,
                "pmid": _get_a(row, "PMID"),
            }
        )

    all_p4_rcsb_pdbs = sorted(set(atlas_by_pdb.keys()) | {"4KRL", "4KRO", "4KRP", "4NC0", "1OP9", "1FLR"})
    cif_gz_by_pdb = {pdb: dl.fetch_file(f"{rcsb_base}/{pdb}.cif.gz", f"raw/rcsb/{pdb}.cif.gz") for pdb in all_p4_rcsb_pdbs}

    for pdb_id, recs in sorted(atlas_by_pdb.items()):
        poly_all = _extract_all_poly_from_cif_gz(cif_gz_by_pdb[pdb_id])
        tcr_refs = {c.strip().upper() for r in recs for c in r["tcr_pdb_chain"].split("|") if c.strip() and c.strip().lower() not in NULL_TOKENS}
        mhc_refs = {c.strip().upper() for r in recs for c in r["mhc_mut_chain"].split("|") if c.strip() and c.strip().lower() not in NULL_TOKENS}
        pep_hint = Counter(r["pep_seq"] for r in recs if r["pep_seq"]).most_common(1)[0][0]
        inferred = _infer_atlas_chains(poly_all, pep_hint, tcr_refs, mhc_refs)
        if inferred is None:
            continue
        pep_ch, para_ch, anti_ch = inferred
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], para_ch, anti_ch, out_format="cif", pdb_id_hint=pdb_id)

        ch_upper_map = {ch.upper(): ch for ch in cs.chains_poly}
        res_idx = {
            (ch, f"{rk.resseq}{rk.icode}".upper()): (rk, aa1)
            for ch, poly in cs.chains_poly.items()
            for rk, aa1 in zip(poly.rids, poly.seq_str)
        }
        pep_poly = cs.chains_poly.get(pep_ch)
        if pep_poly is None:
            continue

        grouped: dict[Any, list[dict[str, Any]]] = defaultdict(list)
        for r in recs:
            muts: list[tuple[ResidueKey, str, str]] = []
            ok = True
            for mut_s, ch_s in ((r["tcr_mut"], r["tcr_pdb_chain"]), (r["mhc_mut"], r["mhc_mut_chain"])):
                if not ok:
                    break
                if mut_s.lower() not in NULL_TOKENS and mut_s.upper() != "WT":
                    toks = [t.strip() for t in mut_s.split("|") if t.strip()]
                    chs = [c.strip().upper() for c in ch_s.split("|") if c.strip()]
                    if len(toks) != len(chs):
                        ok = False
                        break
                    for tok, ch_u in zip(toks, chs):
                        parsed = _parse_atlas_single_token(tok)
                        ch = ch_upper_map.get(ch_u)
                        if parsed is None or ch is None:
                            ok = False
                            break
                        wt1, rseq, icode, mut1 = parsed
                        hit = res_idx.get((ch, f"{rseq}{icode}"))
                        if hit is None or hit[1] != wt1 or mut1 not in AA_1TO3:
                            ok = False
                            break
                        muts.append((hit[0], wt1, mut1))
            if ok and r["pep_mut"].lower() not in NULL_TOKENS and r["pep_mut"].upper() != "WT":
                for tok in (t.strip() for t in r["pep_mut"].split("|") if t.strip()):
                    parsed = _parse_atlas_single_token(tok)
                    if parsed is None:
                        ok = False
                        break
                    wt1, pos1, icode, mut1 = parsed
                    if icode or pos1 < 1 or pos1 > len(pep_poly.rids) or mut1 not in AA_1TO3 or pep_poly.seq_str[pos1 - 1] != wt1:
                        ok = False
                        break
                    muts.append((pep_poly.rids[pos1 - 1], wt1, mut1))
            if not ok or not muts:
                continue
            ok_v, reason = validate_mutations(muts, cs.residue_map)
            if not ok_v:
                dropped[f"p4_atlas_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))
            grouped[ck].append({"muts": muts, **r})

        if not grouped:
            continue
        sid = f"p4_atlas_{pdb_id.lower()}"
        tcr_cl = re.sub(r"[^A-Za-z0-9]+", "_", recs[0]["tcr_name"] or pdb_id).strip("_").upper()
        _add_structure(sid, _struct_row(sid, pdb_id, para_ch, anti_ch, cs, f"TCR_{tcr_cl}", "tcr_pmhc", False, False, "rcsb_mmcif_clean_preserve_glycans", f"{rcsb_base}/{pdb_id}.cif.gz", "CC0-1.0"))
        for rows_g in grouped.values():
            muts = rows_g[0]["muts"]
            mstr = format_mutations(muts)
            vals = [float(x["ddg_exp"]) for x in rows_g]
            n = len(vals)
            mean_d = sum(vals) / n
            std_d = math.sqrt(max(0.0, sum((x - mean_d) ** 2 for x in vals) / (n - 1))) if n >= 2 else 0.0
            mutations.append(
                {
                    "entry_id": f"atlas_tcr_pmhc:{pdb_id}:{mstr}",
                    "structure_id": sid,
                    "pillar": 4,
                    "benchmark": "atlas_tcr_pmhc",
                    "splits": ["atlas_tcr_pmhc", f"atlas_arity_{'sp' if len(muts) == 1 else 'mp'}"],
                    "mutations": mstr,
                    "arity": len(muts),
                    "ddg_exp": float(mean_d),
                    "ddg_exp_std": float(std_d),
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": "Delta_DeltaG_kcal_per_mol",
                    "raw_metric_value": float(mean_d),
                    "ddg_stability_exp": None,
                    "assay_type": "SPR_TCR_pMHC",
                    "is_censored": False,
                    "temperature_k": float(rows_g[0]["temp_k"]),
                    "is_antibody": False,
                    "target_type": "tcr_pmhc",
                    "source_doi": ATLAS_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps({"tcr_name": rows_g[0]["tcr_name"], "mhc_name": rows_g[0]["mhc_name"], "pmid": rows_g[0]["pmid"], "n_reps": n}, sort_keys=True),
                }
            )

    # 3. VHH nanobodies (SKEMPI2 anti-EGFR + Sulea A26.8 + NbThermo)
    sk_vhh_rows: dict[str, list[dict[str, str]]] = defaultdict(list)
    with sk_csv.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh, delimiter=";"):
            pdb_u = (row.get("#Pdb") or "").split("_", 1)[0].strip().upper()
            if pdb_u in ("4KRL", "4KRO", "4KRP"):
                sk_vhh_rows[pdb_u].append(row)

    for pdb_id in ("4KRL", "4KRO", "4KRP"):
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], ("B",), ("A",), out_format="cif", pdb_id_hint=pdb_id)
        sid = f"p4_vhh_{pdb_id.lower()}"
        res_idx = {
            (ch, f"{rk.resseq}{rk.icode}".upper()): (rk, aa1)
            for ch, poly in cs.chains_poly.items()
            for rk, aa1 in zip(poly.rids, poly.seq_str)
        }
        grouped_sk: dict[Any, list[dict[str, Any]]] = defaultdict(list)
        for row in sk_vhh_rows[pdb_id]:
            kd_wt = parse_float(row.get("Affinity_wt_parsed"))
            kd_mut = parse_float(row.get("Affinity_mut_parsed"))
            if kd_wt is None or kd_mut is None or kd_wt <= 0.0 or kd_mut <= 0.0:
                continue
            temp_k = parse_float(row.get("Temperature")) or DEFAULT_TEMP_K
            ddg = R_KCAL_MOL_K * temp_k * math.log(kd_mut / kd_wt)
            muts: list[tuple[ResidueKey, str, str]] = []
            ok = True
            for tok in (row.get("Mutation(s)_PDB") or "").split(","):
                m = re.match(r"^([A-Za-z])([A-Za-z])(-?\d+[A-Za-z]?)([A-Za-z])$", tok.strip())
                if not m:
                    ok = False
                    break
                wt1, ch, site, mut1 = m.group(1).upper(), m.group(2), m.group(3).upper(), m.group(4).upper()
                hit = res_idx.get((ch, site))
                if hit is None or hit[1] != wt1 or mut1 not in AA_1TO3:
                    ok = False
                    break
                muts.append((hit[0], wt1, mut1))
            if not ok or not muts:
                continue
            ok_v, reason = validate_mutations(muts, cs.residue_map)
            if not ok_v:
                dropped[f"p4_vhh_skempi_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))
            grouped_sk[ck].append({"muts": muts, "ddg": ddg, "temp_k": temp_k})

        if grouped_sk:
            _add_structure(sid, _struct_row(sid, pdb_id, ("B",), ("A",), cs, f"EGFR_VHH_{pdb_id}", "vhh_nanobody", True, False, "rcsb_mmcif_clean_preserve_glycans", f"{rcsb_base}/{pdb_id}.cif.gz", "CC0-1.0"))
        for rows_g in grouped_sk.values():
            muts = rows_g[0]["muts"]
            mstr = format_mutations(muts)
            vals = [x["ddg"] for x in rows_g]
            n = len(vals)
            mean_d = sum(vals) / n
            std_d = math.sqrt(max(0.0, sum((x - mean_d) ** 2 for x in vals) / (n - 1))) if n >= 2 else 0.0
            mutations.append(
                {
                    "entry_id": f"vhh_skempi_egfr:{pdb_id}:{mstr}",
                    "structure_id": sid,
                    "pillar": 4,
                    "benchmark": "vhh_skempi_egfr",
                    "splits": ["vhh_skempi_egfr", "p4_vhh_nanobody"],
                    "mutations": mstr,
                    "arity": len(muts),
                    "ddg_exp": float(mean_d),
                    "ddg_exp_std": float(std_d),
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": "ddG_binding_kcal_mol",
                    "raw_metric_value": float(mean_d),
                    "ddg_stability_exp": None,
                    "assay_type": "SPR_SKEMPI2",
                    "is_censored": False,
                    "temperature_k": float(rows_g[0]["temp_k"]),
                    "is_antibody": True,
                    "target_type": "vhh_nanobody",
                    "source_doi": SKEMPI2_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps({"target": "EGFR_VHH", "n_reps": n}, sort_keys=True),
                }
            )

    sulea_rows = list(csv.DictReader(io.StringIO(sulea_text)))
    nb_rows = list(csv.DictReader(io.StringIO(nbthermo_text)))
    tm_specs = [
        {"bench": "vhh_sulea_a26_tm", "sid": "p4_vhh_4nc0", "pdb": "4NC0", "para": ("B",), "anti": ("A",), "vch": "B", "rows": [((r.get("heavy") or "").strip().removesuffix("HHHHHH"), parse_float(r.get("Tm"))) for r in sulea_rows], "doi": SULEA2019_DOI, "max_subs": 8, "tm_ref": float(parse_float(sulea_rows[0]["Tm"]) or 74.0)},
        {"bench": "vhh_nbthermo_1op9", "sid": "p4_vhh_1op9", "pdb": "1OP9", "para": ("A",), "anti": ("B",), "vch": "A", "rows": [((r.get("heavy") or "").strip(), parse_float(r.get("Tm measurement"))) for r in nb_rows], "doi": NBTHERMO_DOI, "max_subs": 6, "tm_ref": None},
        {"bench": "vhh_nbthermo_4krl", "sid": "p4_vhh_4krl", "pdb": "4KRL", "para": ("B",), "anti": ("A",), "vch": "B", "rows": [((r.get("heavy") or "").strip(), parse_float(r.get("Tm measurement"))) for r in nb_rows], "doi": NBTHERMO_DOI, "max_subs": 6, "tm_ref": None},
    ]
    for sp in tm_specs:
        pdb_id = sp["pdb"]
        cs = clean_structure_gemmi(cif_gz_by_pdb[pdb_id], sp["para"], sp["anti"], out_format="cif", pdb_id_hint=pdb_id)
        v_poly = cs.chains_poly[sp["vch"]]
        matched: list[tuple[int, float, list[tuple[ResidueKey, str, str]]]] = []
        wt_tms: list[float] = []
        for q_seq, tm_val in sp["rows"]:
            q_seq = q_seq.strip().upper()
            if not q_seq or tm_val is None or not (100 <= len(q_seq) <= 150) or not set(q_seq).issubset(AA_1TO3):
                continue
            try:
                qmap, n_indels, n_subs = align_query_to_chain_rids(q_seq, v_poly, min_coverage=False)
            except Exception:
                continue
            if n_indels > 0 or len(qmap) < min(len(v_poly.seq_str), len(q_seq)) - 8:
                continue
            if n_subs == 0:
                wt_tms.append(float(tm_val))
                continue
            if n_subs > sp["max_subs"]:
                continue
            muts = [(rk, aa_t, q_seq[iq]) for iq, (rk, aa_t) in sorted(qmap.items()) if q_seq[iq] != aa_t and aa_t in AA_1TO3 and q_seq[iq] in AA_1TO3]
            if muts:
                matched.append((n_subs, float(tm_val), muts))
        if not matched:
            continue
        tm_ref = sp["tm_ref"] if sp["tm_ref"] is not None else (sum(wt_tms) / len(wt_tms) if wt_tms else min(matched, key=lambda x: x[0])[1])
        grouped_tm: dict[Any, list[tuple[float, list[tuple[ResidueKey, str, str]]]]] = defaultdict(list)
        for _, tm_val, muts in matched:
            ok_v, reason = validate_mutations(muts, cs.residue_map)
            if not ok_v:
                dropped[f"p4_{sp['bench']}_{reason.split(':', 1)[0]}"] += 1
                continue
            ck = tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))
            grouped_tm[ck].append((tm_val, muts))
        if not grouped_tm:
            continue
        _add_structure(sp["sid"], _struct_row(sp["sid"], pdb_id, sp["para"], sp["anti"], cs, f"VHH_TM_{pdb_id}", "vhh_nanobody", True, False, "rcsb_mmcif_clean_preserve_glycans", f"{rcsb_base}/{pdb_id}.cif.gz", "CC0-1.0"))
        for vals_ms in grouped_tm.values():
            tms = [x[0] for x in vals_ms]
            muts = vals_ms[0][1]
            mstr = format_mutations(muts)
            n = len(tms)
            mean_tm = sum(tms) / n
            std_tm = math.sqrt(max(0.0, sum((x - mean_tm) ** 2 for x in tms) / (n - 1))) if n >= 2 else 0.0
            mutations.append(
                {
                    "entry_id": f"{sp['bench']}:{pdb_id}:{mstr}",
                    "structure_id": sp["sid"],
                    "pillar": 4,
                    "benchmark": sp["bench"],
                    "splits": [sp["bench"], "p4_vhh_thermostability"],
                    "mutations": mstr,
                    "arity": len(muts),
                    "ddg_exp": None,
                    "ddg_exp_std": float(std_tm),
                    "ddg_units": "neg_delta_tm_c",
                    "raw_metric_name": "Tm_Celsius",
                    "raw_metric_value": float(mean_tm),
                    "ddg_stability_exp": float(-(mean_tm - tm_ref)),
                    "assay_type": "DSF_Tm",
                    "is_censored": False,
                    "temperature_k": DEFAULT_TEMP_K,
                    "is_antibody": True,
                    "target_type": "vhh_nanobody",
                    "source_doi": sp["doi"],
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps({"tm_c": mean_tm, "tm_ref_c": tm_ref, "n_reps": n}, sort_keys=True),
                }
            )

    # 4. Adams et al. (2017) 4-4-20 anti-fluorescein hapten (1FLR with FLU moved to chain Z)
    cs_1flr = clean_structure_gemmi(
        cif_gz_by_pdb["1FLR"],
        ("H", "L"),
        ("Z",),
        out_format="cif",
        pdb_id_hint="1FLR",
        keep_ligands=frozenset({"FLU"}),
        move_ligands_to_chain={"FLU": "Z"},
    )
    if not cs_1flr.has_hetatm_ligands:
        raise RuntimeError("1FLR FLU ligand was not preserved during clean_structure_gemmi!")
    _add_structure("p4_hapten_1flr", _struct_row("p4_hapten_1flr", "1FLR", ("H", "L"), ("Z",), cs_1flr, "AB_4420_FLUORESCEIN", "antibody_hapten", True, False, "rcsb_mmcif_clean_preserve_flu_chain_z", f"{rcsb_base}/1FLR.cif.gz", "CC0-1.0"))

    tite_rows = list(csv.DictReader(io.StringIO(adams_tite_text)))
    flow_rows = list(csv.DictReader(io.StringIO(adams_flow_text)))
    h_poly, l_poly = cs_1flr.chains_poly["H"], cs_1flr.chains_poly["L"]
    cons_h = "".join(Counter(r["heavy"][i] for r in tite_rows).most_common(1)[0][0] for i in range(len(tite_rows[0]["heavy"])))
    cons_l = "".join(Counter(r["light"][i] for r in tite_rows).most_common(1)[0][0] for i in range(len(tite_rows[0]["light"])))
    h_map, h_ind, _ = align_query_to_chain_rids(cons_h, h_poly, min_coverage=False)
    l_map, l_ind, _ = align_query_to_chain_rids(cons_l, l_poly, min_coverage=False)
    if h_ind > 3 or l_ind > 0 or len(h_map) < 112 or len(l_map) < 110:
        raise RuntimeError(f"4-4-20 alignment failed: H={len(h_map)} (ind={h_ind}), L={len(l_map)} (ind={l_ind})")

    wt_lns: list[float] = []
    by_seq_tite: dict[tuple[str, str], list[float]] = defaultdict(list)
    for r in tite_rows:
        kd = parse_float(r.get("Kd (Tite-Seq) [M]"))
        if kd is None or kd <= 0.0:
            continue
        hs, ls = r["heavy"].strip(), r["light"].strip()
        if hs == cons_h and ls == cons_l:
            wt_lns.append(math.log(kd))
        else:
            by_seq_tite[(hs, ls)].append(math.log(kd))
    ln_kd_wt = sum(wt_lns) / len(wt_lns)
    rt = R_KCAL_MOL_K * DEFAULT_TEMP_K

    def _seq_to_muts(hs: str, ls: str) -> list[tuple[ResidueKey, str, str]] | None:
        if len(hs) != len(cons_h) or len(ls) != len(cons_l):
            return None
        muts: list[tuple[ResidueKey, str, str]] = []
        for iq, (rk, aa_cif) in sorted(h_map.items()):
            aq = hs[iq]
            if aq != aa_cif:
                if aq not in AA_1TO3 or aa_cif not in AA_1TO3:
                    return None
                muts.append((rk, aa_cif, aq))
        for iq, (rk, aa_cif) in sorted(l_map.items()):
            aq = ls[iq]
            if aq != aa_cif:
                if aq not in AA_1TO3 or aa_cif not in AA_1TO3:
                    return None
                muts.append((rk, aa_cif, aq))
        return muts or None

    seen_tite: set[Any] = set()
    for (hs, ls), lns in sorted(by_seq_tite.items()):
        muts = _seq_to_muts(hs, ls)
        if muts is None:
            continue
        ok_v, reason = validate_mutations(muts, cs_1flr.residue_map)
        if not ok_v:
            dropped[f"p4_titeseq_{reason.split(':', 1)[0]}"] += 1
            continue
        ck = tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))
        if ck in seen_tite:
            continue
        seen_tite.add(ck)
        n = len(lns)
        mean_ln = sum(lns) / n
        std_ln = math.sqrt(max(0.0, sum((x - mean_ln) ** 2 for x in lns) / (n - 1))) if n >= 2 else 0.0
        mean_kd = math.exp(mean_ln)
        mstr = format_mutations(muts)
        mutations.append(
            {
                "entry_id": f"hapten_4420_titeseq:{mstr}",
                "structure_id": "p4_hapten_1flr",
                "pillar": 4,
                "benchmark": "hapten_4420_titeseq",
                "splits": ["hapten_4420_titeseq", f"hapten_arity_{len(muts)}"],
                "mutations": mstr,
                "arity": len(muts),
                "ddg_exp": float(rt * (mean_ln - ln_kd_wt)),
                "ddg_exp_std": float(rt * std_ln),
                "ddg_units": "kcal/mol",
                "raw_metric_name": "Kd_TiteSeq_M",
                "raw_metric_value": float(mean_kd),
                "ddg_stability_exp": None,
                "assay_type": "TiteSeq_4420_Fluorescein",
                "is_censored": bool(mean_kd >= 9.9e-6),
                "temperature_k": DEFAULT_TEMP_K,
                "is_antibody": True,
                "target_type": "antibody_hapten",
                "source_doi": ADAMS2017_DOI,
                "license": "CC-BY-4.0",
                "extra_json": json.dumps({"n_reps": n, "kd_wt_m": math.exp(ln_kd_wt)}, sort_keys=True),
            }
        )

    for idx_f, r in enumerate(flow_rows):
        kd = parse_float(r.get("Kd (flow) [M]"))
        if kd is None or kd <= 0.0:
            continue
        muts = _seq_to_muts(r["heavy"].strip(), r["light"].strip())
        if muts is None:
            continue
        ok_v, reason = validate_mutations(muts, cs_1flr.residue_map)
        if not ok_v:
            dropped[f"p4_flow_{reason.split(':', 1)[0]}"] += 1
            continue
        mstr = format_mutations(muts)
        mutations.append(
            {
                "entry_id": f"hapten_4420_flow:{idx_f:02d}:{mstr}",
                "structure_id": "p4_hapten_1flr",
                "pillar": 4,
                "benchmark": "hapten_4420_flow",
                "splits": ["hapten_4420_flow", "p4_hapten_gold"],
                "mutations": mstr,
                "arity": len(muts),
                "ddg_exp": float(rt * (math.log(kd) - ln_kd_wt)),
                "ddg_exp_std": 0.0,
                "ddg_units": "kcal/mol",
                "raw_metric_name": "Kd_Flow_M",
                "raw_metric_value": float(kd),
                "ddg_stability_exp": None,
                "assay_type": "FlowCytometry_4420_Fluorescein",
                "is_censored": False,
                "temperature_k": DEFAULT_TEMP_K,
                "is_antibody": True,
                "target_type": "antibody_hapten",
                "source_doi": ADAMS2017_DOI,
                "license": "CC-BY-4.0",
                "extra_json": json.dumps({"flow_row": idx_f}, sort_keys=True),
            }
        )

    print(f"[Pillar 4] Done: {len(structures)} structures, {len(mutations)} mutations", flush=True)
    return structures, mutations, dict(dropped)
