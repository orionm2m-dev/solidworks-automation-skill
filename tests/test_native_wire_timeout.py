"""Лимит времени solidworks_build_round_sweeps растёт с числом элементов."""
from types import SimpleNamespace

from scripts.sw_native_wire import build_timeout_seconds


def spec(sweeps, boxes=0):
    return SimpleNamespace(sweeps=[object()] * sweeps, boxes=[object()] * boxes)


def test_small_jobs_keep_the_old_240_s():
    assert build_timeout_seconds(spec(5)) == 240


def test_large_jobs_get_20_s_per_feature():
    assert build_timeout_seconds(spec(55)) == 60 + 20 * 55
    assert build_timeout_seconds(spec(64, 64)) == 2620


def test_explicit_value_wins_and_cap():
    assert build_timeout_seconds(spec(55), 600) == 600
    assert build_timeout_seconds(spec(10_000)) == 3600
