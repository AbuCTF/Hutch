"""A repeated label must not turn a small change into a page of phantom edits."""

import pytest

from hutch import snapshot


@pytest.mark.parametrize("positions", [(1,), (33,), (67,), (100,), (33, 67)])
def test_repeated_rows_show_only_the_changed_status(positions):
    old = ['- list "Work" [ref=e1]:'] + ["  - text: Open"] * 100
    new = old.copy()
    expected = []
    for index in positions:
        new[index] = f"  - text: 完了 {index}"
        expected.extend(['  list "Work" [ref=e1]:', "- text: Open", f"+ text: 完了 {index}"])
    assert snapshot.diff("\n".join(old), "\n".join(new)).splitlines() == expected


def test_changed_link_destination_has_its_own_parent():
    tree = "\n".join(f'  - link "Job {i}" [ref=e{i}]:\n    - /url: /job' for i in range(1, 501))
    changed = tree.replace('[ref=e247]:\n    - /url: /job', '[ref=e247]:\n    - /url: /job/247')
    assert snapshot.diff(tree, changed).splitlines() == [
        '  link "Job 247" [ref=e247]:', "- /url: /job", "+ /url: /job/247"]


def test_reordering_distinct_controls_keeps_a_compact_move():
    buttons = [f'- button "Job {i}" [ref=e{i}]' for i in range(1, 101)]
    moved = buttons[1:] + buttons[:1]
    assert snapshot.diff("\n".join(buttons), "\n".join(moved)).splitlines() == [
        '- button "Job 1" [ref=e1]', '+ button "Job 1" [ref=e1]']


@pytest.mark.parametrize("at", [0, 30, 50])
def test_insertion_and_removal_among_identical_lines(at):
    lines = ["- text: Open"] * 50
    before = "\n".join(lines)
    lines.insert(at, "- text: New")
    after = "\n".join(lines)
    assert snapshot.diff(before, after) == "+ text: New"
    assert snapshot.diff(after, before) == "- text: New"


def test_dense_edits_do_not_rescan_the_same_siblings(monkeypatch):
    checks = 0
    real = snapshot._NOISE

    class Row(str):
        def lstrip(self):
            nonlocal checks
            checks += 1
            return super().lstrip()

    class Counting:
        @staticmethod
        def sub(text, line):
            return Row(real.sub(text, line))

    monkeypatch.setattr(snapshot, "_NOISE", Counting)
    before, after, expected = [], [], []
    for group in range(3):
        title = f'list "Work {group}" [ref=e{group + 1}]:'
        before.append("- " + title)
        after.append("- " + title)
        for i in range(100):
            before.append("  - text: Open")
            after.append("  - text: Read" if i % 2 else "  - text: Open")
            if i % 2:
                expected.extend(["  " + title, "- text: Open", "+ text: Read"])
    assert snapshot.diff("\n".join(before), "\n".join(after)).splitlines() == expected
    assert checks <= len(after)
