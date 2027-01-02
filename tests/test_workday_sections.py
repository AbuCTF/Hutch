"""Separate runs can be counted together only for disjoint synthetic records."""

import bench_workday as bench
import pytest


@pytest.mark.parametrize("total,cancel,crash", [(9, 5, 6), (14, 5, 10), (1251, 625, 938), (1252, 625, 938)])
def test_existing_workday_jobs_keep_their_identifiers(total, cancel, crash):
    assert bench._plan(total) == (range(total), cancel, crash)


def test_sections_cover_distinct_records_and_keep_the_fault_layouts():
    covered = []
    inputs = opens = 0
    for index in range(10):
        cases, cancel, crash = bench._plan(127, section=index)
        assert cases.start < cancel < crash < cases.stop - 1
        assert bench._LAYOUTS[cancel % 4] == "nested"
        assert bench._LAYOUTS[crash % 4] == "shadow"
        covered.extend(cases)
        inputs += (len(cases) - 2) * 8
        opens += 2
    assert covered == list(range(1270))
    assert inputs == 10_000 and opens == 20
