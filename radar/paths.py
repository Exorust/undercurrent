"""Central workspace path resolution for Undercurrent.

Set RADAR_ROOT to an isolated directory to run dry runs, benchmarks, or tests without
ever reading or overwriting production data/radar.duckdb, data/raw/, report/points.bin,
or site/. When RADAR_ROOT is unset, defaults to the repository root.
"""
import os
import pathlib

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def work_root() -> pathlib.Path:
    raw = os.environ.get("RADAR_ROOT", "").strip()
    return pathlib.Path(raw).expanduser().resolve() if raw else REPO_ROOT


def data_dir() -> pathlib.Path:
    return work_root() / "data"


def raw_dir() -> pathlib.Path:
    return data_dir() / "raw"


def log_dir() -> pathlib.Path:
    return data_dir() / "log"


def report_dir() -> pathlib.Path:
    return work_root() / "report"


def site_dir() -> pathlib.Path:
    return work_root() / "site"


def db_path() -> pathlib.Path:
    raw = os.environ.get("RADAR_DB", "").strip()
    return pathlib.Path(raw).expanduser().resolve() if raw else data_dir() / "radar.duckdb"


def workbench_path() -> pathlib.Path:
    raw = os.environ.get("RADAR_WORKBENCH", "").strip()
    return pathlib.Path(raw).expanduser().resolve() if raw else data_dir() / "workbench.duckdb"


def points_path() -> pathlib.Path:
    raw = os.environ.get("RADAR_POINTS", "").strip()
    return pathlib.Path(raw).expanduser().resolve() if raw else report_dir() / "points.bin"
