"""Per-run BNAL status files on the shared Qstatus folder."""
import json
import math
import os
from pathlib import Path
import socket
import threading
import time
from uuid import uuid4


DIRECTORY = Path(r"D:\Qstatus\database") / "bnal_live"
INTERVAL = 5
STALE = 45
RETENTION = 3600


class Run:
    def __init__(self, directory=DIRECTORY):
        self.path = directory / f"{uuid4().hex}.json"
        self.pc = socket.gethostname()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.rows = {}
        self.status = "running"
        self.eta = ""

    def start(self, pairs):
        self.schedule(pairs)
        threading.Thread(target=self._publish, daemon=True).start()

    def schedule(self, pairs):
        with self.lock:
            for r, target, _ in pairs:
                key = (r["root"], r["experiment"], r["sample"]), target
                self.rows.setdefault(key, {"root": r["root"], "experiment": r["experiment"],
                                           "sample": r["sample"], "target": target, "state": "planned"})

    def remove(self, keys):
        with self.lock:
            for key in keys:
                self.rows.pop(key, None)

    def update(self, key, **values):
        with self.lock:
            if key in self.rows:
                self.rows[key].update(values)

    def set_eta(self, eta):
        with self.lock:
            self.eta = eta

    def finish(self, status):
        with self.lock:
            self.status = status
        self.wake.set()

    def _publish(self):
        while True:
            with self.lock:
                status = self.status
                data = dict(pc=self.pc, updated=time.time(), status=status, eta=self.eta,
                            rows=[dict(row) for row in self.rows.values()])
            tmp = self.path.with_suffix(".tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                pass
            if status != "running":
                return
            self.wake.wait(INTERVAL)


def read(directory=DIRECTORY, *, now=None):
    """Read available reports and flag interrupted heartbeats."""
    now = time.time() if now is None else now
    reports = []
    try:
        paths = list(directory.glob("*.json"))
    except OSError:
        return reports
    for path in paths:
        try:
            if now - path.stat().st_mtime > RETENTION:
                continue
            report = json.loads(path.read_text(encoding="utf-8"))
            report["updated"] = float(report["updated"])
            if not math.isfinite(report["updated"]):
                continue
            age = now - report["updated"]
            if age > RETENTION or not isinstance(report["pc"], str) or not isinstance(report["rows"], list):
                continue
            report["rows"] = [row for row in report["rows"] if isinstance(row, dict) and all(
                isinstance(row.get(key), str) for key in ("root", "experiment", "sample", "target", "state"))]
            report["stale"] = report["status"] == "running" and age > STALE
            reports.append(report)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return reports
