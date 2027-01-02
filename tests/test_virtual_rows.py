"""A recycled control must still belong to the record the caller chose."""

import pytest
import pytest_asyncio

from hutch import Pool, steps

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module", params=["playwright", "patchright"])
async def worker(request, tmp_path_factory):
    async with Pool(base_dir=str(tmp_path_factory.mktemp("rows"))) as pool:
        yield await pool.create("rows", headless=True, private=True, driver=request.param)


async def _grid(worker):
    tab = worker._require_page()
    await tab.set_content("""<title>Quiet</title><label>Filter<input id=search></label>
        <table aria-rowcount=50000>
        <tr aria-rowindex=12><td id=first>R-12</td><td><button onclick="document.title=first.textContent">Save</button></td></tr>
        <tr aria-rowindex=27><td id=second>R-27</td><td><button onclick="document.title=second.textContent">Save</button></td></tr>
        </table>""")
    return tab


@pytest.mark.parametrize("change", [
    "[first.textContent,second.textContent]=[second.textContent,first.textContent]",
    "first.textContent='R-71'",
    "first.textContent='R-120'",
    "second.textContent='R-12'",
])
async def test_recycled_or_ambiguous_row_loses_approval(worker, change):
    tab = await _grid(worker)
    approvals = []

    async def review(step, element):
        approvals.append(element["ref"])
        await tab.evaluate(change)
        return True

    result = await worker.do('click "Save" in "R-12"\nlook', before=review, report=True)
    assert await tab.title() == "Quiet"
    assert len(approvals) == 1
    assert not result["ok"] and result["done"] == 0 and len(result["report"]) == 1
    assert "changed while it was being approved" in result["error"]


@pytest.mark.parametrize("change", [
    "second.textContent='R-88'",
    "first.parentNode.parentNode.appendChild(first.parentNode)",
])
async def test_same_record_can_move_during_review(worker, change):
    tab = await _grid(worker)

    async def review(step, element):
        await tab.evaluate(change)
        return True

    result = await worker.do('click "Save" in "R-12"', before=review, report=True)
    assert result["ok"] and result["done"] == 1
    assert await tab.title() == "R-12"


async def test_qualifier_cannot_degrade_to_a_prefix_after_an_edit(worker):
    tab = await _grid(worker)
    await tab.evaluate("() => { search.oninput = () => first.textContent='R-120' }")
    assert await tab.inner_text("#first") == "R-12"
    result = await worker.do('type "Filter" "r"\nclick "Save" in "R-12"', report=True)
    assert await tab.title() == "Quiet"
    assert await tab.inner_text("#first") == "R-120"
    assert result["done"] == 1 and result["report"][-1]["reason"] == "element_changed"


async def test_unique_name_becoming_ambiguous_during_review(worker):
    tab = worker._require_page()
    await tab.set_content("""<title>Quiet</title><button id=b onclick="document.title='Sent'">Send</button>""")

    async def review(step, element):
        await tab.evaluate("b.after(b.cloneNode(true))")
        return True

    result = await worker.do('click "Send"', before=review)
    assert not result["ok"] and await tab.title() == "Quiet"


async def test_scoped_typing_preserves_the_field_and_keeps_nearby_text_private(worker):
    tab = worker._require_page()
    await tab.set_content("""<ul>
        <li><span id=record>Case 東京 R-12 draft</span><input aria-label="Note"></li>
        <li>Case 東京 R-27 draft<input aria-label="Note"></li>
        </ul>""")
    asked = []

    async def review(step, element):
        asked.append((step, element))
        await tab.evaluate("record.textContent='Case 東京 R-12 other'")
        return True

    result = await worker.do('type "Note" in "東京 R-12" "example"', before=review, report=True)
    assert not result["ok"] and result["done"] == 0
    assert len(asked) == 1 and "draft" not in str(asked) and "example" not in str(asked)
    assert "other" not in str(result["report"])
    assert await tab.locator("input").evaluate_all("fields => fields.map(f => f.value)") == ["", ""]


async def test_approval_cannot_move_a_drag_destination(worker, monkeypatch):
    tab = await _grid(worker)
    await tab.evaluate("document.body.insertAdjacentHTML('afterbegin', '<button>Source</button>')")
    dragged = []

    async def dispatch(*args):
        dragged.append(True)

    async def review(step, element):
        await tab.evaluate("first.textContent='R-50'")
        return True

    monkeypatch.setattr(worker, "_drag_to", dispatch)
    result = await worker.do('drag "Source" to "Save" in "R-12"', before=review, report=True)
    assert not dragged and not result["ok"] and result["done"] == 0
    assert "changed while it was being approved" in result["error"]


@pytest.mark.parametrize("initial", ["hidden", "prefix"])
async def test_wait_for_requested_record_instead_of_clicking_a_neighbour(worker, monkeypatch, initial):
    tab = await _grid(worker)
    if initial == "hidden":
        await tab.evaluate("document.querySelector('button').hidden = true")
    else:
        await tab.evaluate("first.textContent = 'R-120'")
    observed = []

    async def reveal(run, most):
        observed.append(await tab.title())
        await tab.evaluate("""() => {
            first.textContent = 'R-12'
            document.querySelector('button').hidden = false
        }""")

    monkeypatch.setattr(steps.Run, "_stir", reveal)
    result = await worker.do('click "Save" in "R-12"', report=True)
    assert observed == ["Quiet"]
    assert result["ok"] and result["done"] == 1 and await tab.title() == "R-12"


async def test_heading_in_a_sibling_cannot_qualify_a_button(worker, monkeypatch):
    tab = worker._require_page()
    await tab.set_content("""<title>Quiet</title><ul>
        <li><h2>R-12</h2><button hidden onclick="document.title='R-12'">Save</button></li>
        <li>R-27<button onclick="document.title='R-27'">Save</button></li>
        </ul>""")
    observed = []

    async def reveal(run, most):
        observed.append(await tab.title())
        await tab.evaluate("document.querySelector('button').hidden = false")

    monkeypatch.setattr(steps.Run, "_stir", reveal)
    result = await worker.do('click "Save" in "R-12"', report=True)
    assert observed == ["Quiet"]
    assert result["ok"] and result["done"] == 1 and await tab.title() == "R-12"
