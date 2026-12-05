"""Save the 2nd step results in the LabVIEW format (BNAL@<sample>/B@@...tdms) and batch-run.

Usage:
    python second_step_io.py <A@@ file or folder> --sequence UGUUGUACUUUUUUUUUUGUUC --name hsa-miR-3613-5p
    python second_step_io.py <A@@ file or folder> --settings-from <B@@ file>   (reuse its BC Table)

Options: --right-read-min (5), --noise-max (3), -o OUTDIR (default: <A@@ folder>/BNAL@<name>),
         --csv, --from-raw (path is raw data: run the 1st step first)
"""
import argparse
import os
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from nptdms import ChannelObject, GroupObject, RootObject, TdmsFile, TdmsWriter

import first_step_io
from first_step_io import StringChannel
from first_step import long_path
from second_step import DEFAULT_CONDITION, condition_from_bc_table, first_step_data, second_step

BNAL_VERSION = "20180801 2nd Step Analysis (Python)"

# column -> decimals LabVIEW writes (None: integer or string as is)
_LEVELS = {"G_AL": 4, "A_AL": 4, "C_AL": 4, "U_AL": 4, "BL Level [pA]": 4,
           "Region MAX [pA]": 4, "Region MIN [pA]": 4, "S/N ratio": 4,
           "Signal Intensity [pA]": 4, "BLX Level [pA]": 4, "Mx Intensity level [pA]": 4}
_SIGNAL = {"Signal Length [ms]": 1, "Signal Start [s]": 4, "Signal End [s]": 4,
           "Probability [a]": 4, "Q value [x]": 2, "BL_AL": 4, **_LEVELS}
DECIMALS = {
    "BS Table": _SIGNAL,
    "LSP Table": _SIGNAL,
    "LCP Table": {"Relative Averaged Data": 6, "Relative Assigned Level": 6, "STD [a]": 4,
                  "CP Length [ms]": 2, "Q value [x]": 4, "Probability [a]": 4,
                  "CP S [ms]": 4, "CP E [ms]": 4, "G_probability": 6, "A_probability": 6,
                  "C_probability": 6, "U_probability": 6, "B_probability": 6, "B_AL": 4, **_LEVELS},
    "LTP Table": {"Time [s]": 4, "Raw data [pA]": 8, "Relative data [a]": 8,
                  "Relative Assigned [a]": 8, "Probability [a]": 4, "Q value [x]": 4,
                  "G_probability": 6, "A_probability": 6, "C_probability": 6,
                  "U_probability": 6, "B_probability": 6, "B_AL": 4, **_LEVELS},
    # B rows (flanking baseline) are written with fewer decimals
    "LAP Table": {"Relative Averaged Data": 4, "Relative Averaged Level": 3,
                  "Base Time length [ms]": ("B", 2, 4), "Base Time [s]": ("B", 4, 6),
                  "Signal Intensity [pA]": 4},
    "LL Table": {},
    "BR Table": {"Coverage [%]": 3, "Long Read Rate [kbp/day]": 1,
                 "Long Right Read Rate [kbp/day]": 1, "5’→3' direction [%]": 3,
                 "Av Read # [a]": 3, "Av Right Read # [a]": 3,
                 "Assembly Ratio 1 [%]": 3, "Assembly Ratio 2 [%]": 3, "RR Ratio [%]": 3},
}


# number of data channels LabVIEW writes for a table without rows (Table Tag still lists every column)
EMPTY_DATA_COLUMNS = {"BS Table": 14, "LSP Table": 1, "LCP Table": 0, "LTP Table": 0, "LAP Table": 0}


def fmt(v, dec):
    """LabVIEW number to string (dec None: integer; strings unchanged)."""
    if isinstance(v, str):
        return v
    v = float(v)
    if np.isnan(v):
        return "NaN"
    if np.isinf(v):
        return "Inf" if v > 0 else "-Inf"
    return f"{v:.0f}" if dec is None else f"{v:.{dec}f}"


def _decimals(name, col):
    dec = DECIMALS.get(name, {}).get(col)
    if dec is None and col.endswith("_AL"):
        dec = 4  # assigned level of any base in the Base Table
    elif dec is None and col.endswith("_probability"):
        dec = 6
    return dec


_SPECIAL = {"nan": "NaN", "inf": "Inf", "-inf": "-Inf"}


def format_column(name, df, col):
    """One column -> [str] with the LabVIEW decimals."""
    dec = _decimals(name, col)
    if isinstance(dec, tuple):  # per row decimals depending on the base
        return [fmt(v, dec[1] if b == dec[0] else dec[2]) for v, b in zip(df[col], df["Assigned Base"])]
    values = df[col]
    if values.dtype.kind in "biuf":  # numbers only: fmt for the whole column at once (same text)
        spec = ".0f" if dec is None else f".{dec}f"
        text = [format(v, spec) for v in values.to_numpy(dtype=np.float64).tolist()]
        return [_SPECIAL.get(t, t) for t in text]
    return [fmt(v, dec) for v in values]


def format_table(name, df):
    """DataFrame -> {column: [str]} with the LabVIEW decimals."""
    return {col: format_column(name, df, col) for col in df.columns}


FORMAT_CACHE_VERSIONS = 4  # different base sets give different columns; keep a few per column


def encoded_table(name, df, cache):
    """format_table as UTF-8 bytes, reusing a column formatted before for the same A@@ when its values are equal
    (most of the BS Table does not depend on the target). `cache`: {(table, column): [(values, base, bytes)]}."""
    out = {}
    for col in df.columns:
        values = df[col]
        base = df["Assigned Base"] if isinstance(_decimals(name, col), tuple) else None
        versions = cache.setdefault((name, col), [])
        for old, old_base, encoded in versions:
            if old.equals(values) and (base is None or old_base.equals(base)):
                break
        else:
            encoded = [v.encode("utf-8") for v in format_column(name, df, col)]
            versions.insert(0, (values.copy(), None if base is None else base.copy(), encoded))
            del versions[FORMAT_CACHE_VERSIONS:]
        out[col] = encoded
    return out


def bc_table(c):
    row = {"Sample name": c["sample_name"], "Sample Sequence": c["sample_sequence"],
           "STD Type": "Region", "Right Read MIN [n]": str(c["right_read_min"]),
           "noise MAX [n]": str(c["noise_max"]), "Filter P [n]": str(c["filter_p"])}
    row.update({f"{b}_Relative G": f"{v:.3f}" for b, v in c["bases"].items()})
    stds = c.get("base_stds") or {}
    row.update({f"{b}_STD": f"{stds.get(b, 2.0):.3f}" for b in c["bases"]})
    return {k: [v] for k, v in row.items()}


def output_path(a_path, c, out_dir, an_time):
    """BNAL@<sample name>/B@@<yyyy_mmdd_HHMM>_<A@@ name without its time stamp>."""
    a_name = Path(a_path).name
    parts = a_name[3:].split("_", 4)  # A@@yyyy_mmdd_HHMM_SS_<rest>
    rest = parts[4] if len(parts) == 5 else a_name
    folder = Path(out_dir) if out_dir else Path(a_path).parent / f"BNAL@{c['sample_name']}"
    return folder / f"B@@{an_time.strftime('%Y_%m%d_%H%M')}_{rest}"


def first_tables(a):
    """The 1st step tables of an A@@ as UTF-8 bytes, copied unchanged into every B@@."""
    return {g: {ch.name: [str(v).encode("utf-8") for v in ch[:]] for ch in a[g].channels()}
            for g in ("AC Table", "S Table", "R Table", "B Table", "AR Table")}


def write_b_file(path, a, results, c, anal_seconds, *, source=None):
    """`source`: the BnalInput of `a`, whose caches are reused for the next targets of the same A@@."""
    if source is None:
        first, cache = first_tables(a), {}
    else:
        if source.first is None:
            source.first = first_tables(a)
        first, cache = source.first, source.format_cache
    h, rem = divmod(int(round(anal_seconds)), 3600)
    tables = {
        "BC Table": bc_table(c),
        **{n: encoded_table(n, results[n], cache) for n in
           ("LSP Table", "LCP Table", "LTP Table", "BS Table", "LAP Table", "LL Table", "BR Table")},
    }
    tables["BR Table"].update({
        "BNAL analysis time [xx:xx:xx]": [f"{h:02d}:{rem // 60:02d}:{rem % 60:02d}"],
        "BNAL Programe version": [BNAL_VERSION],
        "BNAL update Date": [""],
    })
    tag_order = ["S Table", "R Table", "B Table", "AR Table", "AC Table", "BC Table", "LSP Table",
                 "LCP Table", "LTP Table", "BS Table", "LAP Table", "LL Table", "BR Table"]
    all_tables = {**first, **tables}
    objs = [RootObject({**dict(a.properties), **first_step_io.operator_properties("BNAL "),
                        "BNAL Condition Set": c.get("condition_set", ""),
                        # Nucleotide / Peptide chosen for the run, so viewers colour bases or amino acids
                        **({"BNAL List Kind": c["list_kind"]} if c.get("list_kind") else {})}),
            GroupObject("Data"),
            ChannelObject("Data", "Ch1", np.array([], dtype=np.float64)), GroupObject("Table Tag")]
    # column names of the copied 1st step tables come from the A@@ Table Tag (a table without rows has no channels)
    a_tags = {c.name: list(c[:]) for c in a["Table Tag"].channels()} if "Table Tag" in a else {}
    objs += [StringChannel("Table Tag", n, all_tables[n] or a_tags.get(n, [])) for n in tag_order]
    for n in ["AC Table", "S Table", "R Table", "B Table", "AR Table", "BC Table", "LSP Table",
              "LCP Table", "LTP Table", "BS Table", "LAP Table", "LL Table", "BR Table"]:
        objs.append(GroupObject(n))
        items = list(all_tables[n].items())
        if n in EMPTY_DATA_COLUMNS and not any(len(v) for _, v in items):
            items = items[:EMPTY_DATA_COLUMNS[n]]  # LabVIEW writes only these channels of a table without rows
        for k, (col, values) in enumerate(items):
            objs.append(StringChannel(n, col, values, properties={"NI_ArrayColumn": k}))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with TdmsWriter(long_path(path)) as w:
        w.write_segment(objs)


class BnalInput:
    """One loaded ANAL input, reusable for multiple targets."""

    def __init__(self, path):
        self.path = Path(path)
        self.tdms = TdmsFile.read(long_path(self.path))
        self.raw, self.tables = first_step_data(self.tdms)
        self.level_cache = {}
        self.burst_cache = {}  # target independent 2nd step results (second_step burst_cache)
        self.first = None  # 1st step tables as bytes (first_tables), made on the first write
        self.format_cache = {}  # formatted columns reused between targets (encoded_table)


def process_file(a_path, cond, out_dir=None, csv=False, progress=None, *, source=None, timings=None):
    an_time = datetime.now()
    t0 = time.perf_counter()
    c = dict(DEFAULT_CONDITION, **cond)
    if source is None:
        source = BnalInput(a_path)
    calc_start = time.perf_counter()
    try:
        results = second_step(source.raw, source.tables, c, file_name=source.path.name, progress=progress,
                              level_cache=source.level_cache, burst_cache=source.burst_cache)
    finally:
        if timings is not None:
            timings["calculate"] += time.perf_counter() - calc_start
    out = output_path(a_path, c, out_dir, an_time)
    # write under a temporary name so an interrupted run never leaves a half-written B@@ .tdms
    part = out.with_name(out.name + ".part")
    save_start = time.perf_counter()
    try:
        try:
            write_b_file(part, source.tdms, results, c, time.perf_counter() - t0, source=source)
        except BaseException:
            if os.path.exists(long_path(part)):
                os.remove(long_path(part))
            raise
        os.replace(long_path(part), long_path(out))
    finally:
        if timings is not None:
            timings["save"] += time.perf_counter() - save_start
    if csv:
        for name in ("BS Table", "LSP Table", "LCP Table", "LTP Table", "LAP Table", "LL Table", "BR Table"):
            pd.DataFrame(format_table(name, results[name])).to_csv(
                long_path(out.with_name(f"{out.stem}_{name.replace(' ', '_')}.csv")),
                index=False, encoding="utf-8-sig")
    return out, results


_WORKER_SOURCE = None  # the A@@ loaded last in this worker process, reused for the next targets of the same file


WORKER_MEMORY_GB = 0.4  # one BNAL process with a loaded A@@ and its burst cache (about 300 MB) and some margin
RESERVED_MEMORY_GB = 4.0  # left for Windows, the GUI and other programs
MAX_DEFAULT_WORKERS = 20


def total_memory_gb():
    """Physical memory of this PC [GB] (None when it cannot be read)."""
    try:
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = Status()
        status.dwLength = ctypes.sizeof(Status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullTotalPhys / 2 ** 30
    except (AttributeError, OSError):
        pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2 ** 30
    except (AttributeError, ValueError, OSError):
        return None


def max_workers():
    """Most processes the BNAL page offers: the logical CPUs (each process also waits on the server writes)."""
    return max(1, os.cpu_count() or 2)


def default_workers(cpus=None, memory_gb=None):
    """Default processes for parallel BNAL: limited by the CPUs (logical CPUs minus 4, room for the GUI) and by the
    memory ((memory - 4 GB) / 0.4 GB), at most 20 and at least 1 (2 when the PC has 4 or more CPUs).
    The processes spend part of the time waiting for the server, so more than half the CPUs pays off."""
    cpus = max_workers() if cpus is None else cpus
    memory_gb = total_memory_gb() if memory_gb is None else memory_gb
    n = min(MAX_DEFAULT_WORKERS, cpus - 4)
    if memory_gb:
        n = min(n, int((memory_gb - RESERVED_MEMORY_GB) / WORKER_MEMORY_GB))
    return max(2 if cpus >= 4 else 1, min(n, cpus))


def worker_count(chosen=None):
    """Processes for parallel BNAL. `chosen`: the number set on the page (kept between 1 and max_workers)."""
    if chosen:
        return max(1, min(int(chosen), max_workers()))
    return default_workers()


def exit_with_parent():
    """Pool initializer: end this worker as soon as the program that started it is gone (closed or crashed), so
    workers left behind do not keep holding memory (each keeps an A@@ loaded) and starve later runs."""
    import multiprocessing
    import threading
    parent = multiprocessing.parent_process()
    if parent is None:
        return

    def watch():
        parent.join()
        os._exit(1)
    threading.Thread(target=watch, daemon=True, name="exit-with-parent").start()


def process_in_worker(a_path, cond, out_dir):
    """One A@@ x target in a pool process (picklable in and out): (B@@ path, long signals, MAX Right Read, timings)."""
    global _WORKER_SOURCE
    timings = dict(read=0.0, calculate=0.0, save=0.0)
    if _WORKER_SOURCE is None or _WORKER_SOURCE.path != Path(a_path):
        _WORKER_SOURCE = None
        start = time.perf_counter()
        _WORKER_SOURCE = BnalInput(a_path)
        timings["read"] += time.perf_counter() - start
    out, res = process_file(a_path, cond, out_dir, False, source=_WORKER_SOURCE, timings=timings)
    br = res["BR Table"].iloc[0]
    return str(out), int(br["Long Signal Number # [n]"]), int(br["MAX Right Read # [n]"]), timings


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("path", help="A@@ file (1st step result) or a folder of them")
    ap.add_argument("--sequence", help="Sample Sequence")
    ap.add_argument("--name", default="", help="Sample name")
    ap.add_argument("--settings-from", help="take the settings from the BC Table of this B@@ file")
    ap.add_argument("--right-read-min", type=int)
    ap.add_argument("--noise-max", type=int)
    ap.add_argument("-o", "--out-dir")
    ap.add_argument("--csv", action="store_true", help="also write each table as CSV")
    ap.add_argument("--from-raw", action="store_true",
                    help="path is raw data: run the 1st step first (A@@ next to the raw file)")
    args = ap.parse_args()

    cond = {}
    if args.settings_from:
        bc = TdmsFile.read(long_path(args.settings_from))["BC Table"]
        cond = condition_from_bc_table(pd.DataFrame({ch.name: ch[:] for ch in bc.channels()}))
    if args.sequence:
        cond.update(sample_sequence=args.sequence, sample_name=args.name or cond.get("sample_name", ""))
    if args.right_read_min is not None:
        cond["right_read_min"] = args.right_read_min
    if args.noise_max is not None:
        cond["noise_max"] = args.noise_max
    if not cond.get("sample_sequence"):
        ap.error("give --sequence or --settings-from")

    p = Path(args.path)
    if args.from_raw:
        files = sorted(f for f in p.glob("*.tdms") if not f.name[1:3] == "@@") if p.is_dir() else [p]
    else:
        files = sorted(p.glob("A@@*.tdms")) if p.is_dir() else [p]
    for f in files:
        try:
            if args.from_raw:
                f, _ = first_step_io.process_file(f, csv=args.csv)
                print(f"1st step -> {f}")
            out, res = process_file(f, cond, args.out_dir, args.csv)
            br = res["BR Table"].iloc[0]
            print(f"{f.name}\n  -> {out}  signals={int(br['Signal Number # [n]'])} "
                  f"long={int(br['Long Signal Number # [n]'])}")
        except Exception as e:  # keep going through the folder
            print(f"{f.name}\n  !! failed: {e}")


if __name__ == "__main__":
    main()
