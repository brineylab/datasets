"""Pillar 1 builder: SKEMPI v2.0, AB-Bind M1101, ZEMu, and SKEMPI paired-crystal antisymmetry."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import tarfile
from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from common import (
    AA_1TO3,
    AA_3TO1,
    DEFAULT_TEMP_K,
    NULL_TOKENS,
    R_KCAL_MOL_K,
    CleanedStructure,
    DownloadTracker,
    ResidueKey,
    align_query_to_chain_rids,
    clean_structure_gemmi,
    fix_pdb_text,
    format_mutations,
    parse_float,
    validate_mutations,
)

SKEMPI2_DOI = "10.1093/bioinformatics/bty635"
ABBIND_DOI = "10.1002/pro.2829"
ZEMU_DOI = "10.1021/acs.jctc.7b00988"

_SKEMPI_MUT_RE = re.compile(r"^([A-Za-z])([A-Za-z0-9])(-?\d+)([A-Za-z]?)([A-Za-z])$")
_COLON_MUT_RE = re.compile(r"^([A-Za-z])(-?\d+)([A-Za-z]?)([A-Za-z])$")
_LEADING_FLOAT_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")
_AB_KEYWORD_RE = re.compile(r"\b(?:antibody|antibodies|fab|fv|scfv|vhh|nanobody|igg|mab|heavy|light)\b", re.IGNORECASE)
_CAT_HOLDOUT_TAGS = frozenset({"pr/pi", "ab/ag", "tcr/pmhc", "protease-inhibitor", "antibody-antigen"})
_INTERFACE_LOCATIONS = frozenset({"COR", "SUP", "RIM"})
_MAX_ANTISYM_ARITY = 4
_MAX_ANTISYM_OVERHANG = 10


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._min_id: dict[str, str] = {}

    def add(self, node: str) -> str:
        n = node.upper()
        if n not in self._parent:
            self._parent[n] = n
            self._min_id[n] = n
        return n

    def find(self, node: str) -> str:
        n = self.add(node)
        root = n
        while self._parent[root] != root:
            root = self._parent[root]
        curr = n
        while curr != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self._min_id[ra] > self._min_id[rb]:
            ra, rb = rb, ra
        self._parent[rb] = ra

    def component_min(self, node: str) -> str:
        return self._min_id[self.find(node)]


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.strip().lower())


def _get_col(row: dict[str, str], *candidates: str) -> str:
    for cand in candidates:
        if cand in row:
            return (row[cand] or "").strip()
    norm_map = {_norm_key(k): v for k, v in row.items()}
    for cand in candidates:
        key = _norm_key(cand)
        if key in norm_map:
            return (norm_map[key] or "").strip()
    return ""


def _up_icode(mut_str: str) -> str:
    out: list[str] = []
    for raw_tok in mut_str.split(","):
        tok = raw_tok.strip()
        if not tok:
            continue
        if ":" in tok:
            ch, body = tok.split(":", 1)
            m = _COLON_MUT_RE.match(body.strip())
            out.append(f"{ch.strip()}:{m.group(1)}{m.group(2)}{m.group(3).upper()}{m.group(4)}" if m else tok)
        else:
            m = _SKEMPI_MUT_RE.match(tok)
            out.append(f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4).upper()}{m.group(5)}" if m else tok)
    return ",".join(out)


def _parse_mut_set(raw: str) -> tuple[tuple[ResidueKey, str, str], ...] | None:
    if not raw or raw.strip().lower() in NULL_TOKENS:
        return None
    muts: list[tuple[ResidueKey, str, str]] = []
    seen: set[ResidueKey] = set()
    for part in raw.strip().split(","):
        tok = part.strip()
        if not tok:
            return None
        if ":" in tok:
            ch, body = tok.split(":", 1)
            m = _COLON_MUT_RE.fullmatch(body.strip())
            if not m:
                return None
            wt1, rnum, icode, mut1 = m.group(1).upper(), int(m.group(2)), m.group(3).upper(), m.group(4).upper()
            chain = ch.strip()
        else:
            m = _SKEMPI_MUT_RE.fullmatch(tok)
            if not m:
                return None
            wt1, chain, rnum, icode, mut1 = (
                m.group(1).upper(),
                m.group(2),
                int(m.group(3)),
                m.group(4).upper(),
                m.group(5).upper(),
            )
        if wt1 not in AA_1TO3 or mut1 not in AA_1TO3:
            return None
        rk = ResidueKey(chain=chain, resseq=rnum, icode=icode)
        if rk in seen:
            return None
        seen.add(rk)
        muts.append((rk, wt1, mut1))
    return tuple(muts) if muts else None


def _canon_key(muts: Sequence[tuple[ResidueKey, str, str]]) -> tuple[tuple[str, int, str, str, str], ...]:
    return tuple(sorted((rk.chain, rk.resseq, rk.icode, w, m) for rk, w, m in muts))


def _partner_partition(para: Sequence[str], anti: Sequence[str]) -> frozenset[frozenset[str]]:
    return frozenset((frozenset(para), frozenset(anti)))


def _parse_chain_group(raw: str) -> tuple[str, ...]:
    s = raw.strip()
    if not s:
        return ()
    if "," in s or ";" in s:
        return tuple(p.strip() for p in re.split(r"[,;]+", s) if p.strip())
    return tuple(ch for ch in s if not ch.isspace())


def _parse_num_censor(raw_str: str, parsed_str: str = "") -> tuple[float, str | None] | None:
    raw = raw_str.strip()
    parsed = parsed_str.strip()
    cand = raw if (raw and raw.lower() not in NULL_TOKENS) else parsed
    if not cand or cand.lower() in NULL_TOKENS:
        return None
    censor: str | None = None
    if cand.startswith(">="):
        censor, num_s = "gt", cand[2:].strip()
    elif cand.startswith(">"):
        censor, num_s = "gt", cand[1:].strip()
    elif cand.startswith("<="):
        censor, num_s = "lt", cand[2:].strip()
    elif cand.startswith("<"):
        censor, num_s = "lt", cand[1:].strip()
    else:
        num_s = cand.lstrip("~=").strip()
    if (not num_s or num_s.lower() in NULL_TOKENS) and parsed:
        num_s = parsed.lstrip("<>=~ ").strip()
    val = parse_float(num_s)
    if val is None and parsed and parsed != num_s:
        val = parse_float(parsed.lstrip("<>=~ ").strip())
    if val is None:
        return None
    return val, censor


def _parse_temp_k(raw: str, *, celsius_hint: bool = False) -> float:
    cleaned = raw.strip()
    if cleaned.lower() in NULL_TOKENS:
        return DEFAULT_TEMP_K
    m = _LEADING_FLOAT_RE.match(cleaned)
    if m is None:
        return DEFAULT_TEMP_K
    val = float(m.group(1))
    if not math.isfinite(val) or val <= 0.0 and not celsius_hint:
        return DEFAULT_TEMP_K
    if celsius_hint and val < 150.0:
        val = val + 273.15
    return val if (math.isfinite(val) and val > 0.0) else DEFAULT_TEMP_K


def _extract_holdout_pdbs(raw: str) -> tuple[str, ...]:
    if not raw.strip():
        return ()
    out: list[str] = []
    for tok in re.split(r"[,;\s|]+", raw.strip()):
        c = tok.strip()
        if not c or c.lower() in NULL_TOKENS or c.lower() in _CAT_HOLDOUT_TAGS:
            continue
        if c.lower().startswith("hm_"):
            pdb = c.rsplit("_", 2)[0] if c.count("_") >= 2 else c
        elif "_" in c:
            pdb = c.split("_", 1)[0]
        else:
            pdb = c
        if pdb:
            out.append(pdb.upper())
    return tuple(dict.fromkeys(out))


def _orient_partners(p1_desc: str, p2_desc: str, p1: tuple[str, ...], p2: tuple[str, ...], is_ab: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not is_ab:
        return p1, p2
    p1_ab = bool(_AB_KEYWORD_RE.search(p1_desc))
    p2_ab = bool(_AB_KEYWORD_RE.search(p2_desc))
    if p2_ab and not p1_ab:
        return p2, p1
    if p1_ab and not p2_ab:
        return p1, p2
    hl = {"H", "L"}
    if any(c in hl for c in p2) and not any(c in hl for c in p1):
        return p2, p1
    return p1, p2


def _read_delimited_rows(text: str) -> list[dict[str, str]]:
    cleaned_text = re.sub(r"^(?:[ \t]*\r?\n)+", "", text.lstrip("\ufeff"))
    if not cleaned_text.strip():
        return []
    hdr = cleaned_text.split("\n", 1)[0]
    delim = ";" if ";" in hdr else ("\t" if "\t" in hdr and "," not in hdr else ",")
    out: list[dict[str, str]] = []
    for row in csv.DictReader(io.StringIO(cleaned_text, newline=""), delimiter=delim):
        rec = {k.strip(): ("" if v is None else v.strip()) for k, v in row.items() if k is not None and k.strip()}
        if any(rec.values()):
            out.append(rec)
    return out


def _normalize_zemu_muts(raw: str) -> str:
    parts: list[str] = []
    for tok in re.split(r"[;,]+", raw.strip()):
        c = tok.strip()
        if not c:
            continue
        if ":" in c:
            parts.append(_up_icode(c))
        else:
            ws = c.split()
            parts.append(_up_icode(f"{ws[0]}:{ws[1]}") if len(ws) == 2 else _up_icode("".join(ws)))
    return ",".join(dict.fromkeys(parts))


def _mine_antisymmetry(
    skempi_units: Sequence[dict[str, Any]],
    cleaned_by_sid: dict[str, CleanedStructure],
) -> list[dict[str, Any]]:
    by_cluster: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for u in skempi_units:
        by_cluster[u["cluster_id"]].append(u)

    discovered: list[dict[str, Any]] = []
    seen_undirected: set[frozenset[tuple[str, Any]]] = set()

    for _cid, cl_units in sorted(by_cluster.items()):
        if len(cl_units) < 2:
            continue
        for u_a in cl_units:
            pdb_a = u_a["pdb_id"].upper()
            cs_a = cleaned_by_sid[u_a["structure_id"]]
            para_a, anti_a = tuple(u_a["paratope_chains"]), tuple(u_a["antigen_chains"])

            for e_a in u_a["entries"]:
                muts_a = e_a["_muts"]
                if not (1 <= len(muts_a) <= _MAX_ANTISYM_ARITY):
                    continue
                muts_by_chain_a: dict[str, dict[ResidueKey, tuple[str, str]]] = defaultdict(dict)
                for rk, wt1, mut1 in muts_a:
                    muts_by_chain_a[rk.chain][rk] = (wt1, mut1)

                for u_b in cl_units:
                    pdb_b = u_b["pdb_id"].upper()
                    if pdb_b == pdb_a or u_b["structure_id"] == u_a["structure_id"]:
                        continue
                    cs_b = cleaned_by_sid[u_b["structure_id"]]

                    orientations = [
                        (para_a, tuple(u_b["paratope_chains"]), anti_a, tuple(u_b["antigen_chains"])),
                        (para_a, tuple(u_b["antigen_chains"]), anti_a, tuple(u_b["paratope_chains"])),
                    ]
                    matched_map: dict[ResidueKey, ResidueKey] | None = None
                    for a_g1, b_g1, a_g2, b_g2 in orientations:
                        if len(a_g1) != len(b_g1) or len(a_g2) != len(b_g2):
                            continue
                        group_map: dict[ResidueKey, ResidueKey] = {}
                        used_b: set[str] = set()
                        ok_all = True
                        for ch_a in (*a_g1, *a_g2):
                            if ch_a not in cs_a.chains_poly:
                                ok_all = False
                                break
                            poly_a = cs_a.chains_poly[ch_a]
                            expected = muts_by_chain_a.get(ch_a, {})
                            cand_bs = b_g1 if ch_a in a_g1 else b_g2
                            ch_match: dict[ResidueKey, ResidueKey] | None = None
                            for ch_b in cand_bs:
                                if ch_b in used_b or ch_b not in cs_b.chains_poly:
                                    continue
                                poly_b = cs_b.chains_poly[ch_b]
                                if not poly_a.seq_str or not poly_b.seq_str:
                                    continue
                                if len(poly_a.seq_str) == len(poly_b.seq_str):
                                    diffs = [i for i, (ca, cb) in enumerate(zip(poly_a.seq_str, poly_b.seq_str)) if ca != cb]
                                    pair_by_a = {i: i for i in range(len(poly_a.seq_str))}
                                else:
                                    try:
                                        qmap, n_indels, _ = align_query_to_chain_rids(
                                            poly_a.seq_str, poly_b, strict_match=False, min_coverage=False
                                        )
                                    except Exception:
                                        continue
                                    if n_indels > 0 or len(poly_a.seq_str) - len(qmap) > _MAX_ANTISYM_OVERHANG or len(poly_b.seq_str) - len(qmap) > _MAX_ANTISYM_OVERHANG:
                                        continue
                                    b_idx_by_rk = {rk: idx for idx, rk in enumerate(poly_b.rids)}
                                    pair_by_a = {ia: b_idx_by_rk[rk_b] for ia, (rk_b, _) in qmap.items()}
                                    diffs = [ia for ia, ib in pair_by_a.items() if poly_a.seq_str[ia] != poly_b.seq_str[ib]]
                                diff_rks = {poly_a.rids[ia] for ia in diffs}
                                if diff_rks != set(expected.keys()):
                                    continue
                                a_idx_by_rk = {rk: idx for idx, rk in enumerate(poly_a.rids)}
                                res_map: dict[ResidueKey, ResidueKey] = {}
                                valid_sub = True
                                for rk_a, (wt1, mut1) in expected.items():
                                    ia = a_idx_by_rk.get(rk_a)
                                    if ia is None or ia not in pair_by_a:
                                        valid_sub = False
                                        break
                                    ib = pair_by_a[ia]
                                    if poly_a.seq_str[ia] != wt1 or poly_b.seq_str[ib] != mut1:
                                        valid_sub = False
                                        break
                                    res_map[rk_a] = poly_b.rids[ib]
                                if valid_sub:
                                    used_b.add(ch_b)
                                    ch_match = res_map
                                    break
                            if ch_match is None:
                                ok_all = False
                                break
                            group_map.update(ch_match)
                        if ok_all and len(group_map) == len(muts_a):
                            matched_map = group_map
                            break

                    if matched_map is None:
                        continue
                    rev_muts = tuple((matched_map[rk], mut1, wt1) for rk, wt1, mut1 in muts_a)
                    ok_rev, _ = validate_mutations(rev_muts, cs_b.residue_map)
                    if not ok_rev:
                        continue
                    rev_ck = _canon_key(rev_muts)
                    undirected = frozenset({(pdb_a, _canon_key(muts_a)), (pdb_b, rev_ck)})
                    if undirected in seen_undirected:
                        continue
                    seen_undirected.add(undirected)
                    discovered.append(
                        {
                            "pair_id": f"{e_a['entry_id']}__REV_ON__{u_b['structure_id']}",
                            "rev_sid": u_b["structure_id"],
                            "rev_pdb": pdb_b,
                            "rev_muts": rev_muts,
                            "rev_ck": rev_ck,
                            "rev_mut_str": format_mutations(rev_muts),
                            "ddg_rev": -float(e_a["ddg_exp"]),
                            "fwd_entry_id": e_a["entry_id"],
                            "fwd_pdb": pdb_a,
                            "temp_k": float(e_a["temp_k"]),
                            "is_ab": bool(u_b["is_antibody"]),
                        }
                    )
    return discovered


def build_pillar1(
    params: dict[str, Any],
    work_dir: Path,
    dl: DownloadTracker,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Build Pillar 1 structures and mutations (SKEMPI v2.0, AB-Bind M1101, ZEMu, SKEMPI antisym)."""
    p1_dir = work_dir / "pillar1"
    sk_pdbs_dir = p1_dir / "pdbs_skempi"
    ab_pdbs_dir = p1_dir / "pdbs_abbind"
    zm_pdbs_dir = p1_dir / "pdbs_zemu"

    print("[Pillar 1] Downloading SKEMPI v2, AB-Bind M1101, and ZEMu assets...", flush=True)
    sk_csv_text = dl.fetch_text(params["skempi_csv_url"], "raw/p1/skempi_v2.csv")
    ab_csv_text = dl.fetch_text(params["ab_bind_csv_url"], "raw/p1/ab_bind.csv")
    zm_table_text = dl.fetch_text(params["zemu_table_url"], "raw/p1/table_zemu_filtered.csv")
    zm_chains_text = dl.fetch_text(params["zemu_chains_url"], "raw/p1/zemu_chains_to_move.csv")
    sk_tgz = dl.fetch_file(params["skempi_pdbs_url"], "raw/p1/SKEMPI2_PDBs.tgz")

    sk_pdbs_dir.mkdir(parents=True, exist_ok=True)
    if len(list(sk_pdbs_dir.glob("*.pdb"))) < 300:
        with tarfile.open(sk_tgz, "r:gz") as tf:
            for mem in tf.getmembers():
                if mem.isfile() and mem.name.lower().endswith(".pdb"):
                    ex = tf.extractfile(mem)
                    if ex is not None:
                        stem = Path(mem.name).stem.upper()
                        txt = fix_pdb_text(ex.read().decode("utf-8", errors="replace"))
                        (sk_pdbs_dir / f"{stem}.pdb").write_text(txt, encoding="utf-8")

    # Parse SKEMPI v2 rows
    dropped_counts: dict[str, int] = defaultdict(int)
    uf = _UnionFind()
    sk_parsed: list[dict[str, Any]] = []
    sk_meta_by_pdb: dict[str, dict[str, Any]] = {}
    sk_meta_by_key: dict[tuple[str, Any], dict[str, Any]] = {}

    for row in _read_delimited_rows(sk_csv_text):
        pdb_field = _get_col(row, "#Pdb", "#PDB", "Pdb", "PDB")
        if not pdb_field or pdb_field.count("_") < 2:
            continue
        pdb_id, p1_raw, p2_raw = pdb_field.rsplit("_", 2)
        pdb_u = pdb_id.strip().upper()
        p1_ch, p2_ch = _parse_chain_group(p1_raw), _parse_chain_group(p2_raw)
        if not p1_ch or not p2_ch:
            continue

        mut_cleaned = _up_icode(_get_col(row, "Mutation(s)_cleaned"))
        mut_pdb = _up_icode(_get_col(row, "Mutation(s)_PDB"))
        mut_raw = mut_cleaned if (mut_cleaned and mut_cleaned.lower() not in NULL_TOKENS) else mut_pdb
        muts = _parse_mut_set(mut_raw)
        if muts is None:
            dropped_counts["p1_skempi_csv_unparseable"] += 1
            continue
        if mut_pdb and mut_pdb.lower() not in NULL_TOKENS and _parse_mut_set(mut_pdb) is None:
            dropped_counts["p1_skempi_csv_unparseable"] += 1
            continue

        holdout_type = _get_col(row, "Hold_out_type")
        is_ab = "AB/AG" in holdout_type.upper() or "AB-AG" in holdout_type.upper()
        p1_desc = _get_col(row, "Protein 1", "Protein1")
        p2_desc = _get_col(row, "Protein 2", "Protein2")
        para, anti = _orient_partners(p1_desc, p2_desc, p1_ch, p2_ch, is_ab)

        holdouts = _extract_holdout_pdbs(_get_col(row, "Hold_out_proteins", "hold_out_proteins"))
        uf.add(pdb_u)
        for h in holdouts:
            uf.union(pdb_u, h)

        m_meta = sk_meta_by_pdb.setdefault(pdb_u, {"ht": "", "hp": set(), "p1": "", "p2": ""})
        if holdout_type and holdout_type.lower() not in NULL_TOKENS and not m_meta["ht"]:
            m_meta["ht"] = holdout_type
        m_meta["hp"].update(holdouts)
        if p1_desc and p1_desc.lower() not in NULL_TOKENS and not m_meta["p1"]:
            m_meta["p1"] = p1_desc
        if p2_desc and p2_desc.lower() not in NULL_TOKENS and not m_meta["p2"]:
            m_meta["p2"] = p2_desc

        temp_k = _parse_temp_k(_get_col(row, "Temperature"))
        kd_mut = _parse_num_censor(_get_col(row, "Affinity_mut (M)"), _get_col(row, "Affinity_mut_parsed"))
        kd_wt = _parse_num_censor(_get_col(row, "Affinity_wt (M)"), _get_col(row, "Affinity_wt_parsed"))
        if kd_mut is None or kd_wt is None or kd_mut[0] <= 0.0 or kd_wt[0] <= 0.0:
            continue
        if kd_mut[1] is not None or kd_wt[1] is not None:
            # Skip censored SKEMPI entries per Pillar 1 literature parity protocol.
            continue

        ddg = R_KCAL_MOL_K * temp_k * math.log(kd_mut[0] / kd_wt[0])
        ck = _canon_key(muts)
        locs = {t.strip().upper() for t in re.split(r"[,;/\s]+", _get_col(row, "iMutation_Location(s)")) if t.strip()}
        kmeta = sk_meta_by_key.setdefault((pdb_u, ck), {"locs": set(), "ht": holdout_type, "methods": set()})
        kmeta["locs"].update(locs)
        method = _get_col(row, "Method")
        if method and method.lower() not in NULL_TOKENS:
            kmeta["methods"].add(method)

        sk_parsed.append(
            {
                "pdb_u": pdb_u,
                "para": para,
                "anti": anti,
                "muts": muts,
                "ck": ck,
                "ddg": ddg,
                "temp_k": temp_k,
                "is_ab": is_ab,
                "raw_kd_mut": kd_mut[0],
                "raw_kd_wt": kd_wt[0],
            }
        )

    # Parse AB-Bind rows
    ab_parsed: list[dict[str, Any]] = []
    ab_pdbs_needed: set[str] = set()
    for row in _read_delimited_rows(ab_csv_text):
        pdb_id = _get_col(row, "#PDB", "#Pdb", "PDB", "pdb_id")
        mut_raw = _get_col(row, "Mutation", "Mutations", "Mutation(s)")
        ddg_raw = _get_col(row, "ddG(kcal/mol)", "ddG (kcal/mol)", "ddG", "DDG")
        if not pdb_id or pdb_id.lower() in NULL_TOKENS or not mut_raw or mut_raw.lower() in NULL_TOKENS:
            continue
        ddg_pair = _parse_num_censor(ddg_raw)
        if ddg_pair is None or ddg_pair[1] is not None:
            continue
        mut_norm = _up_icode(re.sub(r"\s+", "", mut_raw))
        muts = _parse_mut_set(mut_norm)
        if muts is None:
            dropped_counts["p1_abbind_csv_unparseable"] += 1
            continue
        pr = _get_col(row, "Partners(A_B)", "Partners(A/B)", "Partners")
        if "/" in pr:
            l_s, r_s = pr.split("/", 1)
        elif "_" in pr:
            l_s, r_s = pr.split("_", 1)
        else:
            continue
        p1_ch, p2_ch = _parse_chain_group(l_s), _parse_chain_group(r_s)
        if not p1_ch or not p2_ch:
            continue
        p1_desc = _get_col(row, "Protein-1", "Protein 1", "Protein1")
        p2_desc = _get_col(row, "Protein-2", "Protein 2", "Protein2")
        para, anti = _orient_partners(p1_desc, p2_desc, p1_ch, p2_ch, True)
        temp_k = _parse_temp_k(_get_col(row, "Assay Temp (Celcius)", "Assay Temp (Celsius)", "Temperature", "Temp"), celsius_hint=True)
        pdb_u = pdb_id.upper()
        is_hm = pdb_id.lower().startswith("hm_")
        ab_pdbs_needed.add(pdb_id)
        uf.add(pdb_u)
        ab_parsed.append(
            {
                "pdb_raw": pdb_id,
                "pdb_u": pdb_u,
                "para": para,
                "anti": anti,
                "muts": muts,
                "ck": _canon_key(muts),
                "ddg": ddg_pair[0],
                "temp_k": temp_k,
                "is_ab": True,
                "is_hm": is_hm,
            }
        )

    # Download AB-Bind PDBs (GitHub primary, RCSB fallback for crystal PDBs)
    ab_base = params["ab_bind_pdb_base_url"].rstrip("/")
    rcsb_pdb_base = params["rcsb_pdb_base_url"].rstrip("/")
    ab_pdb_paths: dict[str, Path] = {}
    for raw_id in sorted(ab_pdbs_needed):
        pdb_u = raw_id.upper()
        dest = ab_pdbs_dir / f"{pdb_u}.pdb"
        if not dest.is_file():
            cands = [f"{ab_base}/{raw_id}.pdb"]
            if not raw_id.lower().startswith("hm_"):
                cands.extend([f"{ab_base}/{pdb_u}.pdb", f"{rcsb_pdb_base}/{pdb_u}.pdb"])
            else:
                cands.append(f"{ab_base}/HM_{raw_id.split('_', 1)[1].upper()}.pdb")
            last_err: Exception | None = None
            for idx_u, u in enumerate(cands):
                try:
                    p_dl = dl.fetch_file(u, f"raw/p1/abbind/{pdb_u}.pdb")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(fix_pdb_text(p_dl.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    if idx_u + 1 < len(cands) and (dl.cache_dir / f"raw/p1/abbind/{pdb_u}.pdb").exists():
                        (dl.cache_dir / f"raw/p1/abbind/{pdb_u}.pdb").unlink(missing_ok=True)
            if last_err is not None:
                raise RuntimeError(f"Failed AB-Bind PDB {raw_id}: {last_err}") from last_err
        ab_pdb_paths[pdb_u] = dest

    # Parse ZEMu rows + download any missing PDBs from RCSB
    zm_chains_by_id: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    zm_chains_by_pm: dict[tuple[str, str], tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for row in _read_delimited_rows(zm_chains_text):
        ds_id = _get_col(row, "DataSetID", "dataset_id")
        pdb_u = _get_col(row, "PDBFileID", "PDB", "#Pdb").upper()
        muts_s = _normalize_zemu_muts(_get_col(row, "Mutations", "Mutation"))
        lc = _parse_chain_group(_get_col(row, "LChains", "Partner1"))
        rc = _parse_chain_group(_get_col(row, "RChains", "Partner2"))
        if not lc or not rc:
            continue
        if ds_id:
            zm_chains_by_id[ds_id] = (lc, rc)
        if pdb_u and muts_s:
            zm_chains_by_pm[(pdb_u, muts_s)] = (lc, rc)

    zm_parsed: list[dict[str, Any]] = []
    zm_pdbs_needed: set[str] = set()
    for row in _read_delimited_rows(zm_table_text):
        ds_id = _get_col(row, "DataSetID", "dataset_id")
        pdb_u = _get_col(row, "PDBFileID", "PDB", "#Pdb").upper()
        mut_norm = _normalize_zemu_muts(_get_col(row, "Mutations", "Mutation"))
        ddg_pair = _parse_num_censor(_get_col(row, "ExperimentalDDG", "ddG (kcal/mol)", "ddG"))
        if not pdb_u or not mut_norm or ddg_pair is None or ddg_pair[1] is not None:
            continue
        pair = zm_chains_by_id.get(ds_id) or zm_chains_by_pm.get((pdb_u, mut_norm))
        muts = _parse_mut_set(mut_norm)
        if pair is None or muts is None:
            continue
        p1_ch, p2_ch = pair
        meta = sk_meta_by_pdb.get(pdb_u, {})
        ht = str(meta.get("ht") or "")
        is_ab = "AB/AG" in ht.upper() or "AB-AG" in ht.upper()
        para, anti = _orient_partners(str(meta.get("p1") or ""), str(meta.get("p2") or ""), p1_ch, p2_ch, is_ab)
        zm_pdbs_needed.add(pdb_u)
        uf.add(pdb_u)
        zm_parsed.append(
            {
                "pdb_u": pdb_u,
                "para": para,
                "anti": anti,
                "muts": muts,
                "ck": _canon_key(muts),
                "ddg": ddg_pair[0],
                "temp_k": DEFAULT_TEMP_K,
                "is_ab": is_ab,
            }
        )

    zm_pdb_paths: dict[str, Path] = {}
    for pdb_u in sorted(zm_pdbs_needed):
        dest = zm_pdbs_dir / f"{pdb_u}.pdb"
        if not dest.is_file():
            p_dl = dl.fetch_file(f"{rcsb_pdb_base}/{pdb_u}.pdb", f"raw/p1/zemu/{pdb_u}.pdb")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(fix_pdb_text(p_dl.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
        zm_pdb_paths[pdb_u] = dest

    # Group replicates per panel
    def _group_replicates(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        grp: dict[tuple[str, tuple[str, ...], tuple[str, ...], Any], list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            grp[(r["pdb_u"], r["para"], r["anti"], r["ck"])].append(r)
        out_rows: list[dict[str, Any]] = []
        for g in grp.values():
            ddgs = [x["ddg"] for x in g]
            n = len(ddgs)
            mean_d = sum(ddgs) / n
            std_d = math.sqrt(max(0.0, sum((x - mean_d) ** 2 for x in ddgs) / (n - 1))) if n >= 2 else 0.0
            rep = dict(g[0])
            rep["ddg_mean"] = mean_d
            rep["ddg_std"] = std_d
            rep["temp_mean"] = sum(x["temp_k"] for x in g) / n
            rep["n_reps"] = n
            rep["is_ab"] = any(x["is_ab"] for x in g)
            out_rows.append(rep)
        return out_rows

    sk_entries = _group_replicates(sk_parsed)
    ab_entries_all = _group_replicates(ab_parsed)
    zm_entries_all = _group_replicates(zm_parsed)

    sk_dedup_keys = {(e["pdb_u"], e["ck"]) for e in sk_entries}
    ab_entries = [
        e for e in ab_entries_all
        if e.get("is_hm") or (e["pdb_u"], e["ck"]) not in sk_dedup_keys
    ]
    zemu_exact_keys = {(e["pdb_u"], _partner_partition(e["para"], e["anti"]), e["ck"]) for e in zm_entries_all}

    structures: list[dict[str, Any]] = []
    mutations: list[dict[str, Any]] = []
    cleaned_by_sid: dict[str, CleanedStructure] = {}
    skempi_units_for_antisym: list[dict[str, Any]] = []
    skempi_matched_zemu: set[tuple[str, Any, Any]] = set()

    def _stage_group(
        panel: str,
        entries: Sequence[dict[str, Any]],
        pdb_lookup: dict[str, Path],
        source_tag: str,
        source_url_fn: Any,
        lic_str: str,
        doi_str: str,
    ) -> None:
        by_complex: dict[tuple[str, tuple[str, ...], tuple[str, ...]], list[dict[str, Any]]] = defaultdict(list)
        for e in entries:
            by_complex[(e["pdb_u"], e["para"], e["anti"])].append(e)

        for (pdb_u, para, anti), elist in sorted(by_complex.items()):
            part = _partner_partition(para, anti)
            if panel == "zemu":
                elist = [e for e in elist if (pdb_u, part, e["ck"]) not in skempi_matched_zemu]
                if not elist:
                    continue

            pdb_path = pdb_lookup.get(pdb_u)
            if pdb_path is None or not pdb_path.is_file():
                dropped_counts[f"p1_{panel}_missing_pdb"] += len(elist)
                continue

            suffix_id = f"{pdb_u.lower()}_{''.join(para)}_{''.join(anti)}".lower()
            sid = f"p1_{panel}_{suffix_id}"
            try:
                cs = clean_structure_gemmi(
                    pdb_path,
                    para,
                    anti,
                    out_format="pdb",
                    pdb_id_hint=pdb_u,
                    collapse_glued_nmr=(panel == "skempi_v2" and pdb_u == "1KBH"),
                )
            except Exception:
                dropped_counts[f"p1_{panel}_bad_structure"] += len(elist)
                continue

            valid_muts: list[dict[str, Any]] = []
            for e in elist:
                ok, reason = validate_mutations(e["muts"], cs.residue_map)
                if not ok:
                    dropped_counts[f"p1_{panel}_{reason.split(':', 1)[0]}"] += 1
                    continue
                valid_muts.append(e)

            if not valid_muts:
                continue

            cl_id = f"cluster_{uf.component_min(pdb_u)}"
            is_ab = any(e["is_ab"] for e in valid_muts)
            is_hm = any(bool(e.get("is_hm")) for e in valid_muts)
            structures.append(
                {
                    "structure_id": sid,
                    "pdb_id": pdb_u,
                    "structure_source": source_tag,
                    "paratope_chains": list(para),
                    "antigen_chains": list(anti),
                    "n_chains": cs.n_chains,
                    "n_residues": cs.n_residues,
                    "n_glycan_residues": cs.n_glycan_residues,
                    "has_glycans": cs.has_glycans,
                    "has_hetatm_ligands": cs.has_hetatm_ligands,
                    "cluster_id": cl_id,
                    "target_type": "antibody_ag" if is_ab else "ppi",
                    "is_antibody": is_ab,
                    "is_homology_model": is_hm,
                    "format": "pdb",
                    "structure_text": cs.structure_text,
                    "source_url": source_url_fn(valid_muts[0]),
                    "license": lic_str,
                }
            )
            cleaned_by_sid[sid] = cs

            unit_entries_antisym: list[dict[str, Any]] = []
            for e in valid_muts:
                muts = e["muts"]
                mut_str = format_mutations(muts)
                arity = len(muts)
                ck = e["ck"]
                splits: list[str] = []
                extra: dict[str, Any] = {"n_replicates": e["n_reps"], "cluster_id": cl_id}

                if panel == "skempi_v2":
                    splits.append("skempi_all")
                    splits.append("skempi_s4169" if arity == 1 else "skempi_m1707")
                    km = sk_meta_by_key.get((pdb_u, ck), {})
                    locs = sorted(km.get("locs") or ())
                    if arity == 1 and any(loc in _INTERFACE_LOCATIONS for loc in locs):
                        splits.append("skempi_v2_sp_interface")
                    if e["is_ab"]:
                        splits.append("skempi_ab_ag")
                    if (pdb_u, part, ck) in zemu_exact_keys:
                        splits.append("zemu")
                        skempi_matched_zemu.add((pdb_u, part, ck))
                    extra["mutation_locations"] = locs
                    extra["methods"] = sorted(km.get("methods") or ())
                    eid = f"skempi_v2:{pdb_u}:{''.join(para)}_{''.join(anti)}:{mut_str}"
                elif panel == "ab_bind":
                    splits.append("ab_bind_all")
                    if arity == 1:
                        splits.append("ab_bind_s645")
                    if e.get("is_hm"):
                        splits.append("ab_bind_homology")
                    elif arity == 1:
                        splits.append("ab_bind_crystal_single")
                    else:
                        splits.append("ab_bind_crystal_multi")
                    eid = f"ab_bind:{pdb_u}:{''.join(para)}_{''.join(anti)}:{mut_str}"
                else:
                    splits.append("zemu")
                    eid = f"zemu:{pdb_u}:{''.join(para)}_{''.join(anti)}:{mut_str}"

                row_dict = {
                    "entry_id": eid,
                    "structure_id": sid,
                    "pillar": 1,
                    "benchmark": panel if panel != "skempi_v2" else "skempi_v2",
                    "splits": splits,
                    "mutations": mut_str,
                    "arity": arity,
                    "ddg_exp": float(e["ddg_mean"]),
                    "ddg_exp_std": float(e["ddg_std"]),
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": "ddG_binding_kcal_mol",
                    "raw_metric_value": float(e["ddg_mean"]),
                    "ddg_stability_exp": None,
                    "assay_type": "SKEMPI2_Kd" if panel == "skempi_v2" else ("AB_Bind_ddG" if panel == "ab_bind" else "ZEMu_ddG"),
                    "is_censored": False,
                    "temperature_k": float(e["temp_mean"]),
                    "is_antibody": bool(e["is_ab"]),
                    "target_type": "antibody_ag" if e["is_ab"] else "ppi",
                    "source_doi": doi_str,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps(extra, sort_keys=True),
                }
                mutations.append(row_dict)
                if panel == "skempi_v2":
                    unit_entries_antisym.append(
                        {
                            "entry_id": eid,
                            "_muts": muts,
                            "ddg_exp": float(e["ddg_mean"]),
                            "temp_k": float(e["temp_mean"]),
                        }
                    )

            if panel == "skempi_v2" and unit_entries_antisym:
                skempi_units_for_antisym.append(
                    {
                        "structure_id": sid,
                        "pdb_id": pdb_u,
                        "cluster_id": cl_id,
                        "paratope_chains": list(para),
                        "antigen_chains": list(anti),
                        "is_antibody": is_ab,
                        "entries": unit_entries_antisym,
                    }
                )

    sk_pdb_lookup = {p.stem.upper(): p for p in sk_pdbs_dir.glob("*.pdb")}
    _stage_group("skempi_v2", sk_entries, sk_pdb_lookup, "skempi_v2_pdb_tgz", lambda _e: params["skempi_pdbs_url"], "CC-BY-4.0", SKEMPI2_DOI)
    _stage_group(
        "ab_bind",
        ab_entries,
        ab_pdb_paths,
        "ab_bind_pdb",
        lambda e: f"{ab_base}/{e['pdb_raw']}.pdb" if e.get("is_hm") else f"{rcsb_pdb_base}/{e['pdb_u']}.pdb",
        "CC-BY-4.0",
        ABBIND_DOI,
    )
    _stage_group(
        "zemu",
        zm_entries_all,
        zm_pdb_paths,
        "rcsb_pdb",
        lambda e: f"{rcsb_pdb_base}/{e['pdb_u']}.pdb",
        "CC0-1.0",
        ZEMU_DOI,
    )

    # Paired-crystal thermodynamic antisymmetry (skempi_antisym)
    print("[Pillar 1] Mining paired-crystal antisymmetry pairs...", flush=True)
    mut_by_sid_ck: dict[tuple[str, Any], dict[str, Any]] = {}
    mut_by_eid: dict[str, dict[str, Any]] = {}
    for m in mutations:
        if m["benchmark"] == "skempi_v2":
            mut_by_eid[m["entry_id"]] = m
            parsed = _parse_mut_set(m["mutations"])
            if parsed:
                mut_by_sid_ck[(m["structure_id"], _canon_key(parsed))] = m

    antisym_pairs = _mine_antisymmetry(skempi_units_for_antisym, cleaned_by_sid)
    seen_synth_eids: set[str] = {m["entry_id"] for m in mutations}
    for pair in antisym_pairs:
        existing = mut_by_sid_ck.get((pair["rev_sid"], pair["rev_ck"]))
        if existing is not None:
            if "skempi_antisym" not in existing["splits"]:
                existing["splits"].append("skempi_antisym")
            ex = json.loads(existing["extra_json"])
            ex.setdefault("antisym_pair_ids", []).append(pair["pair_id"])
            existing["extra_json"] = json.dumps(ex, sort_keys=True)
        else:
            rev_eid = f"skempi_antisym:{pair['rev_pdb']}:{pair['rev_sid']}:{pair['rev_mut_str']}"
            if rev_eid in seen_synth_eids:
                continue
            seen_synth_eids.add(rev_eid)
            mutations.append(
                {
                    "entry_id": rev_eid,
                    "structure_id": pair["rev_sid"],
                    "pillar": 1,
                    "benchmark": "skempi_antisym",
                    "splits": ["skempi_antisym"],
                    "mutations": pair["rev_mut_str"],
                    "arity": len(pair["rev_muts"]),
                    "ddg_exp": float(pair["ddg_rev"]),
                    "ddg_exp_std": 0.0,
                    "ddg_units": "kcal/mol",
                    "raw_metric_name": "antisym_paired_crystal_ddG",
                    "raw_metric_value": float(pair["ddg_rev"]),
                    "ddg_stability_exp": None,
                    "assay_type": "SKEMPI2_antisym_paired_crystal",
                    "is_censored": False,
                    "temperature_k": pair["temp_k"],
                    "is_antibody": pair["is_ab"],
                    "target_type": "antibody_ag" if pair["is_ab"] else "ppi",
                    "source_doi": SKEMPI2_DOI,
                    "license": "CC-BY-4.0",
                    "extra_json": json.dumps(
                        {
                            "pair_id": pair["pair_id"],
                            "fwd_entry_id": pair["fwd_entry_id"],
                            "fwd_pdb_id": pair["fwd_pdb"],
                            "is_antisym_synthetic": True,
                        },
                        sort_keys=True,
                    ),
                }
            )
        fwd = mut_by_eid.get(pair["fwd_entry_id"])
        if fwd is not None:
            if "skempi_antisym" not in fwd["splits"]:
                fwd["splits"].append("skempi_antisym")
            ex_f = json.loads(fwd["extra_json"])
            ex_f.setdefault("antisym_pair_ids", []).append(pair["pair_id"])
            fwd["extra_json"] = json.dumps(ex_f, sort_keys=True)

    print(f"[Pillar 1] Done: {len(structures)} structures, {len(mutations)} mutations", flush=True)
    return structures, mutations, dict(dropped_counts)
