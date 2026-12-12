"""A dead upstream must not stop the leaderboard build, or erase its tab.

main.py used to call the intelligence-index extractor with check=True, so the
same upstream change that killed intel_index_full_extract.py also killed the
agents scrape, the site build and the Pages deploy. The other half is that the
models_full tab must still be rebuilt from the last good CSV, or consumers of
that tab (the free-models dashboard, its tests) break too.
"""
import subprocess
from pathlib import Path

from src.main import refresh_intel_index

EXTRACT = Path("pkg/intel_index_full_extract.py")
TAB = Path("pkg/build_index_tab.py")


def _runner(fail_extract: bool):
    calls = []

    def run(cmd, check=True):
        calls.append(cmd)
        if fail_extract and cmd[1].endswith("intel_index_full_extract.py"):
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    return run, calls


def _names(calls):
    return [c[1].rsplit("/", 1)[-1] for c in calls]


def test_extractor_failure_rebuilds_tab_from_last_good_csv(tmp_path):
    csv = tmp_path / "index.csv"
    csv.write_text("slug,model\nm1,Model One\n")
    run, calls = _runner(fail_extract=True)
    assert refresh_intel_index(EXTRACT, TAB, csv, runner=run) is False
    assert _names(calls) == ["intel_index_full_extract.py", "build_index_tab.py"]


def test_extractor_failure_without_any_csv_skips_the_tab(tmp_path):
    run, calls = _runner(fail_extract=True)
    assert refresh_intel_index(EXTRACT, TAB, tmp_path / "missing.csv", runner=run) is False
    assert _names(calls) == ["intel_index_full_extract.py"]


def test_extractor_success_rebuilds_the_tab(tmp_path):
    csv = tmp_path / "index.csv"
    run, calls = _runner(fail_extract=False)
    assert refresh_intel_index(EXTRACT, TAB, csv, runner=run) is True
    assert _names(calls) == ["intel_index_full_extract.py", "build_index_tab.py"]
