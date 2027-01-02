"""A repeated status list should not crowd real changes out of the view."""

import pytest

from hutch import Pool, reader, snapshot


@pytest.mark.parametrize("length", [50, 1000, 1200, 5000])
def test_three_changes_in_a_repeated_list_keep_the_middle_update(length):
    before = [reader.Line("Waiting on receipt") for _ in range(length)]
    after = before.copy()
    positions = (1, length // 2, length - 2)
    for i in positions:
        after[i] = reader.Line(f"Job {i} accepted")
    changed = reader.changes(before, after)
    assert [line.text for line in changed] == [
        text for i in positions for text in ("- Waiting on receipt", f"+ Job {i} accepted")
    ]
    assert f"+ Job {length // 2} accepted" in reader.shorten(changed, numbered=False)


def test_an_actual_move_and_insert_are_not_positional_replacements():
    before = [reader.Line(t) for t in ("A", "B", "C", "D")]
    moved = before[1:] + before[:1]
    assert [line.text for line in reader.changes(before, moved)] == ["- A", "+ A"]
    inserted = [reader.Line("new"), *before]
    assert [line.text for line in reader.changes(before, inserted)] == ["+ new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_batch_view_shows_every_changed_status(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path)) as pool:
        worker = await pool.create("queue", headless=True, private=True, driver=driver)
        tab = worker._require_page()
        await tab.set_content("<title>Queue</title><ul>" + "<li>Waiting on receipt</li>" * 1200 + "</ul>")
        assert (await worker.do("look"))["ok"]
        await tab.evaluate("""() => {
            const items = document.querySelectorAll('li');
            for (const i of [1, 600, 1198]) items[i].textContent = 'Job ' + i + ' accepted';
        }""")
        result = await worker.do('wait "Job 1 accepted" 2')
        assert result["ok"]
        for i in (1, 600, 1198):
            assert f"+ Job {i} accepted" in result["page"]
        assert "not shown" not in result["page"] and "more changed" not in result["page"]


def test_one_move_among_repeated_labels_cannot_hide_other_updates():
    before = [reader.Line("Pending") for _ in range(1200)]
    before[100] = reader.Line("Needs review")
    after = before.copy()
    after[900], after[100] = after[100], after[900]
    for i in (1, 600, 1198):
        after[i] = reader.Line(f"Job {i} accepted")
    changed = reader.changes(before, after)
    assert len(changed) <= 10  # there are only five positions with any change
    assert "+ Needs review" in [line.text for line in changed]
    assert all(f"+ Job {i} accepted" in reader.shorten(changed, numbered=False) for i in (1, 600, 1198))


@pytest.mark.parametrize("autojunk", [False, True])
def test_ordered_edits_reconstruct_moves_and_duplicate_runs(autojunk):
    original = ["Pending"] * 1200
    original[30] = "Hold"
    moved = original.copy()
    moved[30], moved[900] = moved[900], moved[30]
    moved[8] = moved[1140] = "Saved"
    for target in (moved, original[5:], ["New", *original], original, ["Other"] * 1200):
        pos = past = removed = 0
        rebuilt = []
        for start, stop, first, end in snapshot._edits(original, target, autojunk=autojunk):
            assert pos <= start <= stop and past <= first <= end
            assert original[pos:start] == target[past:first]
            rebuilt.extend(original[pos:start])
            rebuilt.extend(target[first:end])
            removed += stop - start
            pos, past = stop, end
        rebuilt.extend(original[pos:])
        assert rebuilt == target
        if len(original) == len(target):
            assert removed <= sum(a != b for a, b in zip(original, target))
