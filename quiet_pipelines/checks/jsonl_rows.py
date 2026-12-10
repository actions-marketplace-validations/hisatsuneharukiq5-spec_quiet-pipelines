"""jsonl_rows — did each run write about as many rows as usual?

For jobs that write a new JSONL file on every run, on a disk quiet-pipelines can read
(run it from cron next to the job). quiet-pipelines counts the rows itself, one row per
line that parses as JSON. It never reads a number the job prints about itself.

Each file is counted once. The counts go into a small file next to the outputs
(`.quiet-pipelines-counts.jsonl`, one line per run), so the history survives when old
outputs are deleted and nothing has to be committed anywhere. Each line carries the
check's name, so several checks can share one folder; renaming a check starts its history over.

Params:
  path (required)   glob of the per-run files, e.g. /data/exports/*.jsonl (*.jsonl.gz works too).
                    Relative paths are relative to where quiet-pipelines runs.
  max_age_hours     the newest file must be younger than this (default 36)
  window            compare a run with the median of the N runs before it (default 7)
  min_ratio         flag a run below this share of that median (default 0.5; 0 turns it off)
  min_rows          flag a run below this many rows, whatever the median (default: off)
  min_history       runs needed before the median is used (default 3)
  allow_zero        a run with zero rows is fine (default false: zero rows are always flagged)
  settle_minutes    files modified in the last N minutes may still be written; count them next time (default 10)
  counts_file       where the counts are kept (default: .quiet-pipelines-counts.jsonl in the folder of `path`)
"""
from __future__ import annotations

import glob
import gzip
import json
import os
import statistics
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .base import ABNORMAL, BAD_OUTPUT, CONFIG, LOW_OUTPUT, NO_OUTPUT, BaseCheck, CheckError, CheckResult, iso

COUNTS_NAME = ".quiet-pipelines-counts.jsonl"
KEEP_RECORDS = 1000
_WILDCARDS = set("*?[")


def count_rows(path: Path) -> dict[str, Any]:
    """Count the lines that parse as JSON, streaming the file. Blank lines are skipped.

    `last_line_ok` is False when the last non-blank line is not valid JSON, or when a
    .gz file stops in the middle: both usually mean the writer died before finishing.
    """
    rows = bad = 0
    last_ok = True
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rb") as fh:
        try:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    json.loads(line)
                except (ValueError, RecursionError):
                    bad += 1
                    last_ok = False
                else:
                    rows += 1
                    last_ok = True
        except (EOFError, gzip.BadGzipFile):
            last_ok = False
    return {"rows": rows, "bad_lines": bad, "last_line_ok": last_ok}


def load_counts(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("file"), str) and isinstance(rec.get("rows"), int):
            out.append(rec)
    return out


def save_counts(path: Path, records: list[dict[str, Any]]) -> None:
    """Write the whole file at once (temp file + rename), so a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".qp-counts-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _n(x: float | int | None) -> str:
    if x is None:
        return "-"
    if isinstance(x, float) and not x.is_integer():
        return f"{x:,.1f}"
    return f"{int(x):,}"


class JsonlRows(BaseCheck):
    type_name = "jsonl_rows"
    required = ("path",)

    # -- settings -----------------------------------------------------------
    def _settings(self) -> dict[str, Any]:
        p = self.params

        def number(key: str, default: Any, kind: type, low: float, high: float | None = None, allow_none: bool = False):
            value = p.get(key, default)
            if value is None and allow_none:
                return None
            try:
                value = kind(value)
            except (TypeError, ValueError):
                raise CheckError(CONFIG, f"{key} must be a number") from None
            if value < low or (high is not None and value > high):
                limit = f"between {low:g} and {high:g}" if high is not None else f"at least {low:g}"
                raise CheckError(CONFIG, f"{key} must be {limit}")
            return value

        return {
            "path": str(p["path"]),
            "window": number("window", 7, int, 1),
            "min_ratio": number("min_ratio", 0.5, float, 0, 1),
            "min_rows": number("min_rows", None, int, 0, allow_none=True),
            "min_history": number("min_history", 3, int, 1),
            "settle_minutes": number("settle_minutes", 10, float, 0),
            "allow_zero": _truthy(p.get("allow_zero", False)),
            "counts_file": p.get("counts_file"),
        }

    def _counts_path(self, s: dict[str, Any]) -> Path:
        if s["counts_file"]:
            return Path(os.path.expanduser(str(s["counts_file"])))
        folder = Path(os.path.expanduser(s["path"])).parent
        if _WILDCARDS & set(str(folder)):
            raise CheckError(CONFIG, "path has a wildcard in its folder part; set counts_file to say where the counts go")
        return folder / COUNTS_NAME

    @staticmethod
    def _key(f: Path, counts: Path) -> str:
        try:
            return f.resolve().relative_to(counts.parent.resolve()).as_posix()
        except ValueError:
            return f.resolve().as_posix()

    # -- counting -----------------------------------------------------------
    def latest_output(self) -> tuple[datetime, dict[str, Any]]:
        s = self._settings()
        counts_path = self._counts_path(s)
        counts_real = counts_path.resolve()
        files: list[tuple[datetime, Path, os.stat_result]] = []
        for name in glob.glob(os.path.expanduser(s["path"])):
            f = Path(name)
            if not f.is_file() or f.resolve() == counts_real:
                continue
            st = f.stat()
            files.append((datetime.fromtimestamp(st.st_mtime, tz=timezone.utc), f, st))
        if not files:
            raise CheckError(NO_OUTPUT, f"no files match {s['path']}")
        files.sort(key=lambda t: (t[0], t[1].name))

        try:
            all_records = load_counts(counts_path)
        except OSError as exc:
            raise CheckError(CONFIG, f"cannot read {counts_path}: {exc.strerror or exc}") from exc
        records = [r for r in all_records if r.get("check") == self.name]
        others = [r for r in all_records if r.get("check") != self.name]
        by_file = {r["file"]: r for r in records}
        on_disk: set[str] = set()
        now = self.now()
        settled_before = now - timedelta(minutes=s["settle_minutes"])
        newly: list[dict[str, Any]] = []
        waiting = 0
        for mtime, f, st in files:
            key = self._key(f, counts_path)
            on_disk.add(key)
            if mtime > settled_before:
                waiting += 1
                continue
            old = by_file.get(key)
            if old and old.get("modified") == iso(mtime) and old.get("size") == st.st_size:
                continue
            try:
                counted = count_rows(f)
            except OSError as exc:
                raise CheckError(CONFIG, f"cannot read {f}: {exc.strerror or exc}") from exc
            rec = {"check": self.name, "file": key, **counted, "size": st.st_size, "modified": iso(mtime),
                   "counted_at": iso(now)}
            by_file[key] = rec
            newly.append(rec)

        ordered = sorted(by_file.values(), key=lambda r: (r.get("modified") or "", r["file"]))
        if newly:
            gone = [r for r in ordered if r["file"] not in on_disk]
            keep = {id(r) for r in gone[-KEEP_RECORDS:]} | {id(r) for r in ordered if r["file"] in on_disk}
            mine = [r for r in ordered if id(r) in keep]
            try:
                save_counts(counts_path, others + mine)
            except OSError as exc:
                raise CheckError(CONFIG, f"cannot write {counts_path}: {exc.strerror or exc}") from exc

        # The first time, every file on disk is new: they become the history, and only the newest
        # run is judged. After that, each run counted since the last check is judged on its own,
        # so a bad run in the middle is not hidden by a good one after it.
        judged = ordered[-1:] if not records else (newly or ordered[-1:])
        self._verdicts = [self._judge(rec, ordered, s) for rec in judged]
        details: dict[str, Any] = {"files_matched": len(files), "counted_now": len(newly), "waiting": waiting,
                                   "counts_file": str(counts_path)}
        if self._verdicts:
            # Show the run that looks off (the newest one, if several do), else the newest run.
            focus = next((v for v in reversed(self._verdicts) if v["broken_end"] or v["low"]), self._verdicts[-1])
            idx = next(i for i, r in enumerate(ordered) if r["file"] == focus["file"])
            details.update({
                "file": focus["file"], "rows": focus["rows"], "median": focus["median"], "line": focus["line"],
                "window": s["window"], "history": focus["history"], "bad_lines": focus["bad_lines"],
                "recent_rows": [r["rows"] for r in ordered[max(0, idx - s["window"]):idx + 1]],
            })
        return files[-1][0], details

    def _judge(self, rec: dict[str, Any], ordered: list[dict[str, Any]], s: dict[str, Any]) -> dict[str, Any]:
        idx = next(i for i, r in enumerate(ordered) if r["file"] == rec["file"])
        history = [r["rows"] for r in ordered[:idx]][-s["window"]:]
        median = statistics.median(history) if len(history) >= s["min_history"] else None
        ratio_line = s["min_ratio"] * median if (median is not None and s["min_ratio"] > 0) else None
        rows = rec["rows"]
        reason = None
        if rows == 0 and not s["allow_zero"]:
            reason = "wrote 0 rows"
        elif s["min_rows"] is not None and rows < s["min_rows"]:
            reason = f"wrote {_n(rows)} rows, below min_rows {_n(s['min_rows'])}"
        elif ratio_line is not None and rows < ratio_line:
            reason = (f"wrote {_n(rows)} rows, below the line of {_n(ratio_line)} "
                      f"({s['min_ratio']:g} x the median {_n(median)} of the last {len(history)} runs)")
        line = max([x for x in (ratio_line, s["min_rows"]) if x is not None], default=None)
        return {"file": rec["file"], "rows": rows, "median": median, "line": line, "history": len(history),
                "bad_lines": rec.get("bad_lines", 0), "broken_end": not rec.get("last_line_ok", True), "low": reason}

    # -- verdict ------------------------------------------------------------
    def run(self) -> CheckResult:
        self._verdicts = []
        result = super().run()
        if not result.ok:
            return result
        if not self._verdicts:
            result.message += "; the newest file may still be written, it will be counted next time"
            return result
        broken = [v for v in self._verdicts if v["broken_end"]]
        low = [v for v in self._verdicts if v["low"]]
        if broken or low:
            result.status = ABNORMAL
            result.category = BAD_OUTPUT if broken else LOW_OUTPUT
            parts = [f"{v['file']} ends with a line that is not valid JSON (the job may have died mid-write; "
                     f"{_n(v['rows'])} rows before it)" for v in broken]
            parts += [f"{v['file']} {v['low']}" for v in low if not v["broken_end"]]
            result.message = "; ".join(parts)
            if len(self._verdicts) > 1:
                off = len({v["file"] for v in broken + low})
                result.message = f"{off} of {len(self._verdicts)} new runs look off: {result.message}"
            return result
        last = self._verdicts[-1]
        summary = f"{last['file']}: {_n(last['rows'])} rows"
        summary += (f" (median of the last {last['history']}: {_n(last['median'])})" if last["median"] is not None
                    else " (not enough runs yet for a median)")
        if last["bad_lines"]:
            n = last["bad_lines"]
            summary += f"; {_n(n)} line{'s were' if n != 1 else ' was'} not valid JSON"
        result.message += "; " + summary
        return result
