import gzip
import json
import os
from datetime import timedelta

import pytest

from quiet_pipelines.checks import build
from quiet_pipelines.checks.jsonl_rows import COUNTS_NAME, count_rows, load_counts
from quiet_pipelines.issues import render_check
from tests.conftest import NOW


def write(folder, name, rows, hours_ago, tail=""):
    p = folder / name
    p.write_text("".join(json.dumps({"i": i}) + "\n" for i in range(rows)) + tail)
    ts = (NOW - timedelta(hours=hours_ago)).timestamp()
    os.utime(p, (ts, ts))
    return p


def history(folder, counts, first_hours_ago=200):
    """One file per day, oldest first, ending a day before NOW-ish."""
    for i, n in enumerate(counts):
        write(folder, f"run-{i:03d}.jsonl", n, first_hours_ago - 24 * i)


def check(folder, now, pattern="*.jsonl", **params):
    spec = {"name": "rows", "type": "jsonl_rows", "path": str(folder / pattern), "max_age_hours": 400, **params}
    return build(spec, now=now).run()


def test_counts_rows_and_keeps_a_counts_file(tmp_path, now):
    history(tmp_path, [100, 100, 100, 100])
    write(tmp_path, "newest.jsonl", 98, 2)
    r = check(tmp_path, now)
    assert r.ok, r.message
    assert r.details["rows"] == 98 and r.details["median"] == 100 and r.details["counted_now"] == 5
    assert "newest.jsonl: 98 rows (median of the last 4: 100)" in r.message
    saved = load_counts(tmp_path / COUNTS_NAME)
    assert [s["rows"] for s in saved] == [100, 100, 100, 100, 98]
    assert saved[-1]["file"] == "newest.jsonl" and saved[-1]["last_line_ok"] is True

    again = check(tmp_path, now)  # nothing new: nothing is counted twice
    assert again.ok and again.details["counted_now"] == 0 and again.details["rows"] == 98


def test_counts_file_is_not_counted_as_output(tmp_path, now):
    history(tmp_path, [10, 10, 10])
    check(tmp_path, now)
    r = check(tmp_path, now, pattern=".*")  # a pattern that matches dotfiles still skips the counts file
    assert r.category == "no_output" and "no files match" in r.message


def test_drop_below_half_the_median_is_low_output(tmp_path, now):
    history(tmp_path, [100, 100, 100, 100, 100])
    write(tmp_path, "newest.jsonl", 30, 2)
    r = check(tmp_path, now)
    assert r.category == "low_output"
    assert "newest.jsonl wrote 30 rows, below the line of 50 (0.5 x the median 100 of the last 5 runs)" == r.message


def test_quiet_day_above_the_line_is_fine(tmp_path, now):
    history(tmp_path, [100, 100, 60, 100, 100])  # a quiet day in the history barely moves the median
    write(tmp_path, "sunday.jsonl", 60, 2)
    r = check(tmp_path, now)
    assert r.ok and r.details["median"] == 100


def test_small_job_needs_a_floor_not_a_ratio(tmp_path, now):
    history(tmp_path, [4, 5, 3, 4, 4])
    write(tmp_path, "newest.jsonl", 1, 2)
    assert check(tmp_path, now).category == "low_output"           # 1 < 0.5 x 4
    r = check(tmp_path, now, min_ratio=0, min_rows=1)                # same run, judged with a floor
    assert r.ok and r.details["line"] == 1
    assert check(tmp_path, now, min_ratio=0, min_rows=2).category == "low_output"


def test_zero_rows_always_flagged_even_without_history(tmp_path, now):
    write(tmp_path, "only.jsonl", 0, 2)
    r = check(tmp_path, now, min_ratio=0)
    assert r.category == "low_output" and r.message == "only.jsonl wrote 0 rows"
    assert check(tmp_path, now, allow_zero=True).ok


def test_broken_last_line_is_bad_output(tmp_path, now):
    p = write(tmp_path, "cut.jsonl", 10, 2, tail='{"i": 10, "na')
    assert count_rows(p) == {"rows": 10, "bad_lines": 1, "last_line_ok": False}
    r = check(tmp_path, now)
    assert r.category == "bad_output" and "cut.jsonl ends with a line that is not valid JSON" in r.message


def test_bad_line_in_the_middle_is_reported_not_flagged(tmp_path, now):
    p = tmp_path / "mixed.jsonl"
    p.write_text('{"a": 1}\nnot json\n\n{"a": 2}\n')
    ts = (NOW - timedelta(hours=2)).timestamp()
    os.utime(p, (ts, ts))
    r = check(tmp_path, now)
    assert r.ok and r.details["rows"] == 2 and "1 line was not valid JSON" in r.message


def test_no_files_and_stale_files_are_no_output(tmp_path, now):
    r = check(tmp_path, now)
    assert r.category == "no_output" and "no files match" in r.message
    write(tmp_path, "old.jsonl", 50, 48)
    r = check(tmp_path, now, max_age_hours=36)
    assert r.category == "no_output" and "48.0h old" in r.message


def test_file_still_being_written_waits_for_the_next_check(tmp_path, now):
    history(tmp_path, [100, 100, 100, 100])
    write(tmp_path, "writing.jsonl", 3, 2 / 60)  # modified 2 minutes ago
    r = check(tmp_path, now)
    assert r.ok and r.details["waiting"] == 1 and r.details["rows"] == 100
    assert len(load_counts(tmp_path / COUNTS_NAME)) == 4
    assert check(tmp_path, now, settle_minutes=0).category == "low_output"


def test_rewritten_file_is_counted_again(tmp_path, now):
    history(tmp_path, [100, 100, 100])
    write(tmp_path, "rerun.jsonl", 100, 5)
    assert check(tmp_path, now).ok
    write(tmp_path, "rerun.jsonl", 5, 1)  # the job re-ran and replaced its file
    r = check(tmp_path, now)
    assert r.category == "low_output" and r.details["counted_now"] == 1
    assert [s["rows"] for s in load_counts(tmp_path / COUNTS_NAME)][-1] == 5


def test_first_check_judges_only_the_newest_run(tmp_path, now):
    history(tmp_path, [1000, 1000, 1000, 10, 1000, 1000])  # an old bad day is history, not news
    write(tmp_path, "newest.jsonl", 990, 2)
    r = check(tmp_path, now)
    assert r.ok and r.details["counted_now"] == 7


def test_median_uses_only_the_window(tmp_path, now):
    history(tmp_path, [1000] * 10 + [100] * 7, first_hours_ago=24 * 18)
    write(tmp_path, "newest.jsonl", 60, 2)
    assert check(tmp_path, now).ok                                 # median of the last 7 = 100, line 50
    assert check(tmp_path, now, window=17).category == "low_output"  # 10 x 1000 + 7 x 100: median 1000


def test_median_waits_for_min_history(tmp_path, now):
    history(tmp_path, [100, 100])
    write(tmp_path, "newest.jsonl", 10, 2)
    r = check(tmp_path, now)
    assert r.ok and "not enough runs yet for a median" in r.message
    assert check(tmp_path, now, min_history=2).category == "low_output"


def test_several_new_runs_are_judged_one_by_one(tmp_path, now):
    history(tmp_path, [100, 100, 100, 100, 100])
    assert check(tmp_path, now).ok
    write(tmp_path, "a.jsonl", 100, 3)
    write(tmp_path, "b.jsonl", 20, 2)
    write(tmp_path, "c.jsonl", 100, 1)
    r = check(tmp_path, now)
    assert r.category == "low_output" and r.message.startswith("1 of 3 new runs look off: b.jsonl wrote 20 rows")
    assert r.details["file"] == "b.jsonl" and r.details["recent_rows"][-2:] == [100, 20]  # the Issue shows the bad run
    assert check(tmp_path, now).ok  # no new file: the newest run (100 rows) is judged again


@pytest.mark.parametrize("params, needle", [
    ({"min_ratio": 2}, "min_ratio must be between 0 and 1"),
    ({"window": 0}, "window must be at least 1"),
    ({"min_rows": "many"}, "min_rows must be a number"),
])
def test_config_errors(tmp_path, now, params, needle):
    write(tmp_path, "a.jsonl", 1, 1)
    r = check(tmp_path, now, **params)
    assert r.category == "config" and needle in r.message


def test_wildcard_folder_needs_counts_file(tmp_path, now):
    (tmp_path / "day1").mkdir()
    write(tmp_path / "day1", "out.jsonl", 5, 2)
    spec = {"name": "rows", "type": "jsonl_rows", "path": str(tmp_path / "day*" / "out.jsonl")}
    assert build(spec, now=now).run().category == "config"
    spec["counts_file"] = str(tmp_path / "state" / "counts.jsonl")
    r = build(spec, now=now).run()
    assert r.ok and r.details["file"].endswith("day1/out.jsonl")
    assert (tmp_path / "state" / "counts.jsonl").exists()


def test_gzip_files_and_a_cut_gzip(tmp_path, now):
    p = tmp_path / "run.jsonl.gz"
    data = gzip.compress("".join(json.dumps({"i": i}) + "\n" for i in range(7)).encode())
    p.write_bytes(data)
    assert count_rows(p) == {"rows": 7, "bad_lines": 0, "last_line_ok": True}
    cut = tmp_path / "cut.jsonl.gz"
    cut.write_bytes(data[:-8])  # drop the gzip trailer: the writer never finished
    assert count_rows(cut)["last_line_ok"] is False


def test_load_counts_skips_garbage(tmp_path):
    f = tmp_path / COUNTS_NAME
    f.write_text('{"file": "a.jsonl", "rows": 3}\nnot json\n{"rows": 4}\n')
    assert load_counts(f) == [{"file": "a.jsonl", "rows": 3}]


def test_issue_shows_the_run_next_to_its_median(tmp_path, now):
    history(tmp_path, [100, 100, 100, 100, 100])
    write(tmp_path, "newest.jsonl", 30, 2)
    body = render_check(check(tmp_path, now).to_dict(), "en")
    assert "| Rows | `newest.jsonl`: **30** (median of the last 5: 100; line 50) |" in body
    assert "| Recent runs (oldest to newest) | 100 · 100 · 100 · 100 · 100 · **30** |" in body
    assert "| 行数 |" in render_check(check(tmp_path, now).to_dict(), "ja")


def test_two_checks_can_share_a_folder(tmp_path, now):
    for i in range(4):
        write(tmp_path, f"a-{i}.jsonl", 1000, 100 - 24 * i)
        write(tmp_path, f"b-{i}.jsonl", 10, 100 - 24 * i)
    a = build({"name": "a", "type": "jsonl_rows", "path": str(tmp_path / "a-*.jsonl"), "max_age_hours": 400}, now=now).run()
    b = build({"name": "b", "type": "jsonl_rows", "path": str(tmp_path / "b-*.jsonl"), "max_age_hours": 400}, now=now).run()
    assert a.ok and b.ok and a.details["median"] == 1000 and b.details["median"] == 10
    saved = load_counts(tmp_path / COUNTS_NAME)
    assert sorted({s["check"] for s in saved}) == ["a", "b"] and len(saved) == 8


def test_files_still_on_disk_are_never_trimmed_away(tmp_path, now, monkeypatch):
    monkeypatch.setattr("quiet_pipelines.checks.jsonl_rows.KEEP_RECORDS", 2)
    history(tmp_path, [100] * 6)
    assert check(tmp_path, now).details["counted_now"] == 6
    assert check(tmp_path, now).details["counted_now"] == 0  # nothing is counted twice
    for f in list(tmp_path.glob("run-00[0-3].jsonl")):
        f.unlink()                                             # old outputs deleted
    write(tmp_path, "new.jsonl", 100, 1)
    r = check(tmp_path, now)
    assert r.ok and r.details["counted_now"] == 1
    assert len(load_counts(tmp_path / COUNTS_NAME)) == 2 + 3   # 2 kept for deleted files, 3 on disk


def test_allow_zero_accepts_yaml_strings(tmp_path, now):
    write(tmp_path, "only.jsonl", 0, 2)
    assert check(tmp_path, now, allow_zero="true").ok
    assert check(tmp_path, now, allow_zero="no").category == "low_output"
