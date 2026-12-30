"""A submit control can keep both its accessible name and ref while its purpose changes."""

import pytest
import pytest_asyncio

from hutch import Pool

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module", params=["playwright", "patchright"])
async def worker(request, tmp_path_factory):
    async with Pool(base_dir=str(tmp_path_factory.mktemp("form"))) as pool:
        yield await pool.create("editor", headless=True, private=True, driver=request.param)


async def _prepare(worker, button="<button>Save</button>"):
    tab = worker._require_page()
    await tab.set_content(f"""<title>Draft</title>
        <form method=post action="about:blank#original-route"
              onsubmit="event.preventDefault();document.title='Submitted'">
            <label>Note<input name=action></label>
            {button}
        </form>""")
    return tab


@pytest.mark.parametrize("step, change", [
    ('click "Save"', "f.setAttribute('action', 'about:blank#new-route')"),
    ('click "Save"', "f.method = 'get'"),
    ('click "Save"', "f.enctype = 'text/plain'"),
    ('click "Save"', "f.target = '_blank'"),
    ('click "Save"', "f.noValidate = true"),
    ('press "Save" Space', "b.formAction = 'about:blank#new-route'"),
    ('press "Note" Enter', "b.formMethod = 'get'"),
    ('type "Note" "hello" enter', "b.formTarget = '_blank'"),
    ('press Enter', "b.formEnctype = 'multipart/form-data'"),
    ('click "Save"', "b.formNoValidate = true"),
])
async def test_submit_change_during_review_stops_the_step(worker, step, change):
    tab = await _prepare(worker)
    await tab.focus("input")
    seen = []

    async def review(line, element):
        seen.append((line, element))
        await tab.evaluate(f"() => {{ const f = document.forms[0], b = f.querySelector('button'); {change} }}")
        return True

    result = await worker.do(step, before=review, report=True)
    assert len(seen) == 1 and seen[0][1]["form_button"] == "Save"
    assert "original-route" not in str(seen) and "new-route" not in str(result)
    assert "hello" not in str(seen)
    assert await tab.title() == "Draft" and await tab.input_value("input") == ""
    assert not result["ok"] and result["done"] == 0
    assert "changed while it was being approved" in result["error"]


async def test_implicit_enter_without_button_still_checks_the_form(worker):
    tab = await _prepare(worker, "")

    async def review(line, element):
        assert element["form_button"] == ""
        await tab.evaluate("document.forms[0].method = 'get'")
        return True

    result = await worker.do('press "Note" Enter', before=review)
    assert await tab.title() == "Draft"
    assert "changed while it was being approved" in result["error"]


async def test_effective_submitter_overrides_an_unused_form_default(worker):
    tab = await _prepare(worker, '<button formaction="about:blank#button-route">Save</button>')
    seen = []

    async def review(line, element):
        seen.append(element)
        await tab.evaluate("document.forms[0].setAttribute('action', 'about:blank#new-route')")
        return True

    result = await worker.do('click "Save"', before=review)
    assert set(seen[0]) == {"ref", "role", "name", "tag", "type", "link", "editable", "frame_url", "form_button"}
    assert "button-route" not in str(seen)
    assert result["ok"] and await tab.title() == "Submitted"


@pytest.mark.parametrize("step, event, change", [
    ('type "Note" "hello" enter', "input", "b.formAction='about:blank#new-route'"),
    ('type "Note" "hello" enter', "input", "b.textContent='Publish'"),
    ('press "Note" Enter', "focus", "b.formMethod='get'"),
    ('press "Save" Space', "focus", "b.formTarget='_blank'"),
])
async def test_change_after_approval_cannot_redirect_the_key(worker, step, event, change):
    tab = await _prepare(worker)
    await tab.evaluate(f"""() => {{
        const b = document.querySelector('button');
        document.forms[0].addEventListener('{event}', () => {{ {change} }}, true);
    }}""")
    asked = []
    result = await worker.do(step + '\nlook', before=lambda line, el: asked.append(el) or True, report=True)
    assert len(asked) == 1 and asked[0]["form_button"] == "Save"
    assert await tab.title() == "Draft"
    assert await tab.input_value("input") == ("hello" if event == "input" else "")
    assert not result["ok"] and result["done"] == 0
    assert result["report"][0]["status"] == "uncertain" and len(result["report"]) == 1
    assert "form changed" in result["error"] and "new-route" not in str(result)
