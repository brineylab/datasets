"""Shared thermodynamics, download, structure cleaning, alignment, and Parquet helpers for ddg-benchmarks."""

from __future__ import annotations

import gzip
import hashlib
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gemmi
import pyarrow as pa
import pyarrow.parquet as pq
from Bio.Align import PairwiseAligner, substitution_matrices

SCHEMA_VERSION = "1.0"
R_KCAL_MOL_K = 1.98720425864083e-3
DEFAULT_TEMP_K = 298.15
RT_LN10_KCAL = R_KCAL_MOL_K * DEFAULT_TEMP_K * math.log(10.0)

NULL_TOKENS: frozenset[str] = frozenset({"", "na", "n/a", "none", "null", "nan", "-", "\\n"})

AA_1TO3: dict[str, str] = {
    "A": "ALA",
    "C": "CYS",
    "D": "ASP",
    "E": "GLU",
    "F": "PHE",
    "G": "GLY",
    "H": "HIS",
    "I": "ILE",
    "K": "LYS",
    "L": "LEU",
    "M": "MET",
    "N": "ASN",
    "P": "PRO",
    "Q": "GLN",
    "R": "ARG",
    "S": "SER",
    "T": "THR",
    "V": "VAL",
    "W": "TRP",
    "Y": "TYR",
}
AA_3TO1: dict[str, str] = {v: k for k, v in AA_1TO3.items()}

WATER_NAMES: frozenset[str] = frozenset({"HOH", "WAT", "DOD", "H2O"})

GLYCAM_SUGARS: frozenset[str] = frozenset(
    {
        "NAG", "NDG", "NGA", "A2G", "BMA", "MAN", "GAL", "GLA",
        "BGC", "GLC", "FUC", "FUL", "XYP", "XYS", "SIA", "SLB",
    }
)

# Crystallization buffers, precipitants, and cryoprotectants stripped at cleaning time.
CRYSTAL_ARTIFACTS: frozenset[str] = frozenset(
    {
        "SO4", "PO4", "HPO", "GOL", "EDO", "PEG", "PGE", "PG4", "1PE", "P6G",
        "P33", "PE4", "ACT", "ACY", "FMT", "DMS", "MPD", "MRD", "TRS", "MES",
        "EPE", "CIT", "FLC", "BME", "DTT", "DTU", "TAR", "TLA", "CAC", "BTB",
        "BU3", "IPA", "MLI", "CO3", "NO3", "SCN", "AZI", "EMC", "UNX", "UNL",
    }
)

# Non-physiological heavy-atom SAD/MAD phasing derivatives stripped at cleaning time.
PHASING_IONS: frozenset[str] = frozenset(
    {
        "YB", "YB2", "GD", "GD3", "EU", "EU3", "SM", "LU", "HO", "TB", "DY",
        "ER", "PR", "PT", "AU", "IR", "IR3", "HG2", "OS", "RE", "TA", "U",
        "TL", "PB", "AS", "CS", "RB", "SR", "BA", "LI",
    }
)

_MODIFIED_CYS_RESNAMES: frozenset[str] = frozenset({"CME", "CSO", "OCS", "CSD"})

SARS2_RBD_SEQ_331_531 = (
    "NITNLCPFGEVFNATRFASVYAWNRKRISNCVADYSVLYNSASFSTFKCYGVSPTKLNDLCFTNVYADSFVIRGDEVRQ"
    "IAPGQTGKIADYNYKLPDDFTGCVIAWNSNNLDSKVGGNYNYLYRLFRKSNLKPFERDISTEIYQAGSTPCNGVEGFNC"
    "YFPLQSYGFQPTNGVGYQPYRVVVLSFELLHAPATVCGPKKSTNLVKNKCVNF"
)

STRUCTURES_SCHEMA = pa.schema(
    [
        ("structure_id", pa.string()),
        ("pdb_id", pa.string()),
        ("structure_source", pa.string()),
        ("paratope_chains", pa.list_(pa.string())),
        ("antigen_chains", pa.list_(pa.string())),
        ("n_chains", pa.int64()),
        ("n_residues", pa.int64()),
        ("n_glycan_residues", pa.int64()),
        ("has_glycans", pa.bool_()),
        ("has_hetatm_ligands", pa.bool_()),
        ("cluster_id", pa.string()),
        ("target_type", pa.string()),
        ("is_antibody", pa.bool_()),
        ("is_homology_model", pa.bool_()),
        ("format", pa.string()),
        ("structure_text", pa.string()),
        ("source_url", pa.string()),
        ("license", pa.string()),
    ]
)

MUTATIONS_SCHEMA = pa.schema(
    [
        ("entry_id", pa.string()),
        ("structure_id", pa.string()),
        ("pillar", pa.int64()),
        ("benchmark", pa.string()),
        ("splits", pa.list_(pa.string())),
        ("mutations", pa.string()),
        ("arity", pa.int64()),
        ("ddg_exp", pa.float64()),
        ("ddg_exp_std", pa.float64()),
        ("ddg_units", pa.string()),
        ("raw_metric_name", pa.string()),
        ("raw_metric_value", pa.float64()),
        ("ddg_stability_exp", pa.float64()),
        ("assay_type", pa.string()),
        ("is_censored", pa.bool_()),
        ("temperature_k", pa.float64()),
        ("is_antibody", pa.bool_()),
        ("target_type", pa.string()),
        ("source_doi", pa.string()),
        ("license", pa.string()),
        ("extra_json", pa.string()),
    ]
)


def parse_float(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if s.lower() in NULL_TOKENS:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def atomic_write_bytes(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def atomic_write_text(path: Path, text: str) -> Path:
    return atomic_write_bytes(path, text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class DownloadTracker:
    """Download and cache upstream files with SHA-256 provenance tracking."""

    def __init__(self, cache_dir: Path, timeout_s: float = 240.0, retries: int = 4) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout_s = float(timeout_s)
        self.retries = int(retries)
        self.digests: dict[str, dict[str, Any]] = {}

    def fetch_file(self, url: str, rel_dest: str, *, user_agent: str = "Mozilla/5.0 (compatible; brineylab-datasets/1.0)") -> Path:
        dest = self.cache_dir / rel_dest
        if not dest.is_file() or dest.stat().st_size == 0:
            last_err: Exception | None = None
            for attempt in range(self.retries):
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
                    with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                        data = resp.read()
                    atomic_write_bytes(dest, data)
                    last_err = None
                    break
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    last_err = exc
                    if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                        break
                    if attempt + 1 < self.retries:
                        delay = (
                            min(30.0, 4.0 * (attempt + 1))
                            if isinstance(exc, urllib.error.HTTPError) and exc.code in (429, 503)
                            else min(20.0, 2.0 * (attempt + 1))
                        )
                        time.sleep(delay)
            if last_err is not None:
                raise RuntimeError(f"Failed to download {url!r}: {last_err}") from last_err
        self.digests[rel_dest] = {
            "url": url,
            "bytes": dest.stat().st_size,
            "sha256": sha256_file(dest),
        }
        return dest

    def fetch_text(self, url: str, rel_dest: str, *, encoding: str = "utf-8-sig") -> str:
        p = self.fetch_file(url, rel_dest)
        return p.read_text(encoding=encoding, errors="replace")


def read_xlsx_sheet_rows(xlsx_path: Path, sheet_index: int = 2) -> list[list[str]]:
    """Parse dense OOXML worksheet rows via pure stdlib XML/Zip."""
    with zipfile.ZipFile(xlsx_path) as z:
        ss: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root:
                ss.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("t")))
        ws = ET.fromstring(z.read(f"xl/worksheets/sheet{sheet_index}.xml"))
        rows: list[list[str]] = []
        for row in ws.iter():
            if not row.tag.endswith("}row"):
                continue
            vals: list[str] = []
            for c in row:
                if not c.tag.endswith("}c"):
                    continue
                t = c.attrib.get("t")
                v_el = next((ch for ch in c if ch.tag.endswith("}v")), None)
                if v_el is None or v_el.text is None:
                    is_el = next((ch for ch in c if ch.tag.endswith("}is")), None)
                    vals.append("".join(x.text or "" for x in is_el.iter() if x.tag.endswith("t")) if is_el is not None else "")
                elif t == "s":
                    vals.append(ss[int(v_el.text)])
                else:
                    vals.append(v_el.text)
            if vals:
                rows.append(vals)
        return rows


def _col_ref_to_idx(cell_ref: str) -> int:
    m = re.match(r"([A-Za-z]+)", cell_ref.strip())
    if not m:
        raise ValueError(f"Invalid Excel cell ref: {cell_ref!r}")
    val = 0
    for ch in m.group(1).upper():
        val = val * 26 + (ord(ch) - ord("A") + 1)
    return val - 1


def read_xlsx_sheet_indexed(xlsx_path: Path, sheet_index: int = 1) -> list[dict[int, str]]:
    """Parse sparse OOXML worksheet rows preserving exact column indices via cell `r` attributes."""
    with zipfile.ZipFile(xlsx_path) as zf:
        ss: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                ss.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("t")))
        ws = ET.fromstring(zf.read(f"xl/worksheets/sheet{sheet_index}.xml"))
        rows: list[dict[int, str]] = []
        for row in ws.iter():
            if not row.tag.endswith("}row"):
                continue
            row_map: dict[int, str] = {}
            seq_idx = 0
            for c in row:
                if not c.tag.endswith("}c"):
                    continue
                ref = c.attrib.get("r")
                idx = _col_ref_to_idx(ref) if ref else seq_idx
                seq_idx = idx + 1
                t = c.attrib.get("t")
                v_el = next((ch for ch in c if ch.tag.endswith("}v")), None)
                if v_el is None or v_el.text is None:
                    is_el = next((ch for ch in c if ch.tag.endswith("}is")), None)
                    row_map[idx] = "".join(x.text or "" for x in is_el.iter() if x.tag.endswith("t")) if is_el is not None else ""
                elif t == "s":
                    row_map[idx] = ss[int(v_el.text)]
                else:
                    row_map[idx] = v_el.text
            if row_map:
                rows.append(row_map)
        return rows


@dataclass(frozen=True)
class ResidueKey:
    chain: str
    resseq: int
    icode: str

    def format_prefix(self) -> str:
        return f"{self.chain}:{self.resseq}{self.icode}"


@dataclass(frozen=True)
class ChainPolyInfo:
    chain_id: str
    seq_str: str
    rids: tuple[ResidueKey, ...]
    ca_coords: list[tuple[float, float, float] | None]


@dataclass(frozen=True)
class CleanedStructure:
    structure_text: str
    fmt: str  # "cif" | "pdb"
    n_chains: int
    n_residues: int
    n_glycan_residues: int
    has_glycans: bool
    has_hetatm_ligands: bool
    residue_map: dict[ResidueKey, str]
    chains_poly: dict[str, ChainPolyInfo]


def sanitize_glued_nmr_pdb_text(raw_text: str, *, expected_copies: int = 20) -> str:
    """Collapse concatenated multi-model NMR PDBs without MODEL cards (e.g. SKEMPI 1KBH.pdb)."""
    lines = raw_text.splitlines()
    if any(line.startswith("MODEL ") for line in lines):
        return raw_text

    by_chain: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for line in lines:
        if line.startswith("ATOM") and line[12:16].strip() == "CA" and line[16] in (" ", "A"):
            try:
                resseq = int(line[22:26])
            except ValueError:
                return raw_text
            by_chain[line[21]].append((resseq, AA_3TO1.get(line[17:20].strip().upper(), "X")))

    if not by_chain:
        return raw_text

    cutoff_by_chain: dict[str, int] = {}
    for chain_id, rows in by_chain.items():
        n = len(rows)
        if n < expected_copies * 15 or n % expected_copies != 0:
            return raw_text
        unit_len = n // expected_copies
        seq_str = "".join(aa for _, aa in rows)
        if seq_str != seq_str[:unit_len] * expected_copies:
            return raw_text
        cutoff_by_chain[chain_id] = rows[-unit_len][0]

    filtered: list[str] = []
    last_kept_atom_chain: str | None = None
    for line in lines:
        if line.startswith(("ATOM", "HETATM", "ANISOU")):
            chain_id = line[21]
            try:
                resseq = int(line[22:26])
            except ValueError:
                resseq = -10**9
            cutoff = cutoff_by_chain.get(chain_id)
            if cutoff is not None and resseq < cutoff:
                continue
            filtered.append(line)
            if line.startswith(("ATOM", "HETATM")):
                last_kept_atom_chain = chain_id
        elif line.startswith("TER"):
            if last_kept_atom_chain is not None:
                filtered.append("TER")
                last_kept_atom_chain = None
        elif line.startswith("END"):
            continue
        else:
            filtered.append(line)
    filtered.append("END")
    return "\n".join(filtered) + "\n"


def fix_pdb_text(raw_text: str, *, strip_rosetta: bool = False) -> str:
    """Normalize truncated ATOM/HETATM records and strip optional Rosetta energy trailers."""
    out: list[str] = []
    for line in raw_text.splitlines():
        if strip_rosetta and line.startswith("#BEGIN_POSE_ENERGIES_TABLE"):
            break
        if strip_rosetta and not line.startswith(("ATOM  ", "HETATM", "TER", "END", "ANISOU", "HEADER", "TITLE", "REMARK", "MODEL", "ENDMDL")):
            continue
        if line.startswith(("ATOM  ", "HETATM")) and len(line) < 66:
            base = line[:54].ljust(54)
            atom_name = line[12:16].strip()
            elem_chars = "".join(ch for ch in atom_name if ch.isalpha())
            elem = (elem_chars[:1] or "C").upper()
            out.append(f"{base}  1.00  0.00          {elem:>2s}")
        else:
            out.append(line)
    if out and not out[-1].startswith("END"):
        out.append("END")
    return "\n".join(out) + "\n"


def _read_gemmi_structure(
    path: Path,
    *,
    collapse_glued_nmr: bool = False,
    strip_rosetta: bool = False,
) -> gemmi.Structure:
    name_l = path.name.lower()
    if name_l.endswith(".cif.gz"):
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            doc = gemmi.cif.read_string(fh.read())
        return gemmi.make_structure_from_block(doc.sole_block())
    if name_l.endswith(".cif") or name_l.endswith(".mmcif"):
        doc = gemmi.cif.read_file(str(path))
        return gemmi.make_structure_from_block(doc.sole_block())
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    if collapse_glued_nmr:
        raw_text = sanitize_glued_nmr_pdb_text(raw_text)
    raw_text = fix_pdb_text(raw_text, strip_rosetta=strip_rosetta)
    return gemmi.read_pdb_string(raw_text)


def _dedup_altloc_residue(res: gemmi.Residue) -> None:
    """Keep one primary conformer per atom name (preferring ' ', 'A', or highest occupancy) and clear altloc."""
    by_name: dict[str, list[gemmi.Atom]] = defaultdict(list)
    for atom in res:
        by_name[atom.name.strip()].append(atom)

    kept_atoms: list[gemmi.Atom] = []
    for _aname, cands in by_name.items():
        if len(cands) == 1:
            best = cands[0]
        else:
            best = max(
                cands,
                key=lambda a: (
                    float(a.occ),
                    1 if a.altloc in ("\x00", " ", "A") else 0,
                    -ord(a.altloc[0]) if a.altloc else 0,
                ),
            )
        best_clone = best.clone()
        best_clone.altloc = "\x00"
        kept_atoms.append(best_clone)

    while len(res) > 0:
        del res[len(res) - 1]
    for a in kept_atoms:
        res.add_atom(a)


def _normalize_modified_residue(res: gemmi.Residue) -> None:
    rname = res.name.strip().upper()
    if rname == "MSE":
        res.name = "MET"
        res.het_flag = "A"
        for a in res:
            if a.name.strip() == "SE":
                a.name = "SD"
                a.element = gemmi.Element("S")
    elif rname in _MODIFIED_CYS_RESNAMES and res.find_atom("N", "*") and res.find_atom("CA", "*") and res.find_atom("C", "*"):
        keep = {"N", "CA", "C", "O", "OXT", "CB", "SG"}
        res.name = "CYS"
        res.het_flag = "A"
        for idx in range(len(res) - 1, -1, -1):
            if res[idx].name.strip() not in keep:
                del res[idx]


def clean_structure_gemmi(
    path: Path,
    paratope_chains: Sequence[str],
    antigen_chains: Sequence[str],
    *,
    out_format: str = "cif",
    pdb_id_hint: str = "",
    keep_ligands: frozenset[str] = frozenset(),
    move_ligands_to_chain: dict[str, str] | None = None,
    collapse_glued_nmr: bool = False,
    strip_rosetta: bool = False,
) -> CleanedStructure:
    """Clean structure via gemmi keeping full complex chains, resolving altlocs, preserving glycans & ligands."""
    st = _read_gemmi_structure(
        path,
        collapse_glued_nmr=collapse_glued_nmr,
        strip_rosetta=strip_rosetta,
    )
    if len(st) == 0:
        raise ValueError(f"Structure {path} contains no models")
    for m_idx in range(len(st) - 1, 0, -1):
        del st[m_idx]

    model = st[0]
    if pdb_id_hint:
        st.name = pdb_id_hint

    # Move designated small-molecule ligands (e.g. FLU -> chain Z on 1FLR) before filtering chains.
    if move_ligands_to_chain:
        moved_by_target: dict[str, list[gemmi.Residue]] = defaultdict(list)
        for ch in model:
            for r_idx in range(len(ch) - 1, -1, -1):
                res = ch[r_idx]
                rname = res.name.strip().upper()
                if rname in move_ligands_to_chain:
                    tgt_ch = move_ligands_to_chain[rname]
                    if ch.name != tgt_ch:
                        moved_by_target[tgt_ch].append(res.clone())
                        del ch[r_idx]
        for tgt_ch, cloned_list in moved_by_target.items():
            if model.find_chain(tgt_ch) is None:
                model.add_chain(gemmi.Chain(tgt_ch))
            ch_obj = model.find_chain(tgt_ch)
            assert ch_obj is not None
            for cres in cloned_list:
                ch_obj.add_residue(cres)

    kept_set = set(paratope_chains) | set(antigen_chains)
    chain_has_aa: dict[str, bool] = defaultdict(bool)
    chain_has_sugar: dict[str, bool] = defaultdict(bool)
    for ch in model:
        for res in ch:
            rname = res.name.strip().upper()
            if rname in GLYCAM_SUGARS:
                chain_has_sugar[ch.name] = True
            elif rname in AA_3TO1 and res.find_atom("N", "*") and res.find_atom("CA", "*") and res.find_atom("C", "*"):
                chain_has_aa[ch.name] = True
    sugar_only = {c for c, has_s in chain_has_sugar.items() if has_s and not chain_has_aa[c]}
    linked_sugars: set[str] = set()
    frontier = set(kept_set)
    while frontier:
        nxt: set[str] = set()
        for conn in st.connections:
            c1, c2 = conn.partner1.chain_name, conn.partner2.chain_name
            if c1 in frontier and c2 in sugar_only and c2 not in linked_sugars:
                linked_sugars.add(c2)
                nxt.add(c2)
            if c2 in frontier and c1 in sugar_only and c1 not in linked_sugars:
                linked_sugars.add(c1)
                nxt.add(c1)
        frontier = nxt
    keep_chains = kept_set | linked_sugars
    excluded = (WATER_NAMES | CRYSTAL_ARTIFACTS | PHASING_IONS) - set(keep_ligands)

    for c_idx in range(len(model) - 1, -1, -1):
        ch = model[c_idx]
        if ch.name not in keep_chains:
            del model[c_idx]
            continue
        for r_idx in range(len(ch) - 1, -1, -1):
            res = ch[r_idx]
            rname = res.name.strip().upper()
            if res.het_flag == "H" and rname in excluded:
                del ch[r_idx]
                continue
            _normalize_modified_residue(res)
            _dedup_altloc_residue(res)
            if len(res) == 0:
                del ch[r_idx]
        if len(ch) == 0:
            del model[c_idx]

    missing_chains = [c for c in [*paratope_chains, *antigen_chains] if model.find_chain(c) is None]
    if missing_chains:
        raise ValueError(f"{path}: kept chains missing {missing_chains} (present: {[c.name for c in model]})")

    for idx_c in range(len(st.connections) - 1, -1, -1):
        conn = st.connections[idx_c]
        if conn.partner1.chain_name not in keep_chains or conn.partner2.chain_name not in keep_chains:
            del st.connections[idx_c]

    st.setup_entities()
    st.assign_label_seq_id()

    if out_format == "pdb":
        structure_text = st.make_pdb_string()
    elif out_format == "cif":
        structure_text = st.make_mmcif_document().as_string()
    else:
        raise ValueError(f"Unsupported format: {out_format!r}")

    residue_map: dict[ResidueKey, str] = {}
    chains_poly: dict[str, ChainPolyInfo] = {}
    n_residues = 0
    n_glycans = 0
    has_hetatm_ligands = False

    for ch in model:
        letters: list[str] = []
        rids: list[ResidueKey] = []
        ca_coords: list[tuple[float, float, float] | None] = []
        for res in ch:
            n_residues += 1
            rname = res.name.strip().upper()
            icode = "" if res.seqid.icode in (" ", "\x00", "") else res.seqid.icode.strip()
            rnum = int(res.seqid.num)
            aa1 = AA_3TO1.get(rname)
            has_bb = bool(res.find_atom("N", "*") and res.find_atom("CA", "*") and res.find_atom("C", "*"))
            if aa1 is not None and has_bb and (res.het_flag != "H" or rname == "MSE"):
                rk = ResidueKey(ch.name, rnum, icode)
                residue_map[rk] = aa1
                letters.append(aa1)
                rids.append(rk)
                ca = res.find_atom("CA", "*")
                ca_coords.append((float(ca.pos.x), float(ca.pos.y), float(ca.pos.z)) if ca else None)
            elif rname in GLYCAM_SUGARS:
                n_glycans += 1
                has_hetatm_ligands = True
            elif res.het_flag == "H":
                has_hetatm_ligands = True
        if letters:
            chains_poly[ch.name] = ChainPolyInfo(
                chain_id=ch.name,
                seq_str="".join(letters),
                rids=tuple(rids),
                ca_coords=ca_coords,
            )

    return CleanedStructure(
        structure_text=structure_text,
        fmt=out_format,
        n_chains=len(model),
        n_residues=n_residues,
        n_glycan_residues=n_glycans,
        has_glycans=n_glycans > 0,
        has_hetatm_ligands=has_hetatm_ligands,
        residue_map=residue_map,
        chains_poly=chains_poly,
    )


def _global_aligner() -> PairwiseAligner:
    aligner = PairwiseAligner()
    aligner.mode = "global"
    aligner.substitution_matrix = substitution_matrices.load("BLOSUM62")
    aligner.open_gap_score = -10.0
    aligner.extend_gap_score = -1.0
    aligner.end_gap_score = 0.0
    return aligner


def _clean_for_blosum(seq_str: str) -> str:
    allowed = set("ARNDCQEGHILKMFPSTWYVBZX")
    return "".join(ch if ch in allowed else "X" for ch in seq_str)


def align_query_to_chain_rids(
    query_seq: str,
    target_poly: ChainPolyInfo,
    *,
    strict_match: bool = False,
    min_coverage: bool = True,
) -> tuple[dict[int, tuple[ResidueKey, str]], int, int]:
    """Globally align query_seq to target_poly.seq_str; return (q_idx -> (ResidueKey, target_aa1), n_indels, n_subs)."""
    target_seq = target_poly.seq_str
    target_rids = target_poly.rids
    if not query_seq or not target_seq:
        return {}, 0, 0

    aligner = _global_aligner()
    aln = aligner.align(_clean_for_blosum(query_seq), _clean_for_blosum(target_seq))[0]
    q_blocks, t_blocks = aln.aligned

    aligned_pairs: list[tuple[int, int]] = []
    for (qs, qe), (ts, te) in zip(q_blocks, t_blocks):
        for off in range(qe - qs):
            aligned_pairs.append((int(qs + off), int(ts + off)))

    if min_coverage and len(aligned_pairs) < min(len(query_seq), len(target_seq)) - 8:
        raise RuntimeError(
            f"Poor alignment coverage on chain {target_poly.chain_id}: {len(aligned_pairs)}/{len(query_seq)} vs len={len(target_seq)}"
        )

    # Count internal indels between first and last aligned block
    n_indels = 0
    for idx in range(len(q_blocks) - 1):
        q_gap = int(q_blocks[idx + 1][0] - q_blocks[idx][1])
        t_gap = int(t_blocks[idx + 1][0] - t_blocks[idx][1])
        if q_gap > 0 or t_gap > 0:
            n_indels += max(q_gap, t_gap)

    mapping: dict[int, tuple[ResidueKey, str]] = {}
    n_subs = 0
    for iq, it in aligned_pairs:
        aa_t = target_seq[it]
        if strict_match and query_seq[iq] != aa_t:
            continue
        mapping[iq] = (target_rids[it], aa_t)
        if query_seq[iq] != aa_t:
            n_subs += 1
    return mapping, n_indels, n_subs


def align_pos_map(
    wt_by_pos: dict[int, str],
    target_poly: ChainPolyInfo,
) -> dict[int, tuple[ResidueKey, str]]:
    """Map 1-based DMS sequence indices onto target chain ResidueKeys via global alignment."""
    if not wt_by_pos:
        return {}
    min_p, max_p = min(wt_by_pos), max(wt_by_pos)
    q_seq = "".join(wt_by_pos.get(p, "X") for p in range(min_p, max_p + 1))
    mapping, _, _ = align_query_to_chain_rids(q_seq, target_poly, strict_match=True, min_coverage=False)
    return {min_p + iq: pair for iq, pair in mapping.items()}


def format_mutations(muts: Sequence[tuple[ResidueKey, str, str]]) -> str:
    """Format canonical sorted mutation string 'CHAIN:WT<resseq><icode>MUT,...'."""
    ordered = sorted(
        muts,
        key=lambda item: (item[0].chain, item[0].resseq, item[0].icode, item[1], item[2]),
    )
    return ",".join(f"{rk.chain}:{wt1}{rk.resseq}{rk.icode}{mut1}" for rk, wt1, mut1 in ordered)


def validate_mutations(
    muts: Sequence[tuple[ResidueKey, str, str]],
    residue_map: dict[ResidueKey, str],
) -> tuple[bool, str]:
    """Validate every mutation against cleaned structure coordinates (keeps disulfide CYS)."""
    if not muts:
        return False, "empty_mutations"
    seen_rids: set[ResidueKey] = set()
    for rk, wt1, mut1 in muts:
        wt_u = wt1.upper()
        mut_u = mut1.upper()
        if wt_u not in AA_1TO3 or mut_u not in AA_1TO3 or wt_u == mut_u:
            return False, f"invalid_aa:{wt1}->{mut1}"
        if rk in seen_rids:
            return False, f"duplicate_site:{rk.format_prefix()}"
        seen_rids.add(rk)
        pdb_aa = residue_map.get(rk)
        if pdb_aa is None:
            return False, f"missing_residue:{rk.format_prefix()}"
        if pdb_aa != wt_u:
            return False, f"wt_mismatch:{rk.format_prefix()}:pdb={pdb_aa}!=csv={wt_u}"
    return True, ""


def write_parquet_atomic(rows: Sequence[dict[str, Any]], schema: pa.Schema, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(list(rows), schema=schema)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", suffix=".tmp", dir=str(out_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        pq.write_table(table, tmp_path, compression="zstd")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return out_path
