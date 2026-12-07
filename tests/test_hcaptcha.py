import asyncio
import base64
import io
import json
import random

import pytest

from hutch import challenge, hcaptcha

np = pytest.importorskip("numpy")
from PIL import Image  # noqa: E402

from hutch.vision import cv  # noqa: E402

OUTER = {"x": 100, "y": 50, "width": 500, "height": 470}
FRAME = {"id": "f1", "url": "https://newassets.hcaptcha.com/captcha/v1/x/static/hcaptcha.html#frame=challenge",
         "key": 1}


def _drag_view(seed=5):
    a = np.clip(np.array((150, 90, 60)) + np.random.default_rng(seed).integers(-30, 30, (470, 500, 3)), 0, 255).astype("uint8")
    a[155:175, 40:100] = cv.BADGE
    a[160:168, 60:88] = 245
    return Image.fromarray(a)


def _grid_view():
    return Image.fromarray(np.random.default_rng(1).integers(0, 255, (470, 500, 3), dtype="uint8"))


class Challenge(challenge.Surface):
    """An open hCaptcha frame: DOM answers from ``dom``, pixels from ``view``, and it closes after Submit."""

    def __init__(self, view, prompt, tiles=None, submit=(380, 400, 100, 40)):
        self.view, self.prompt, self.tiles, self.submit = view, prompt, tiles or [], submit
        self.open, self.events, self.frame_calls = True, [], []

    async def send(self, method, params=None):
        params = params or {}
        if method == "Input.dispatchMouseEvent":
            self.events.append(params)
            x, y, w, h = self.submit
            ox, oy = OUTER["x"], OUTER["y"]
            if params["type"] == "mouseReleased" and x + ox <= params["x"] <= x + ox + w and y + oy <= params["y"] <= y + oy + h:
                self.open = False
        if method == "Page.captureScreenshot":
            out = io.BytesIO()
            self.view.save(out, "PNG")
            return {"data": base64.b64encode(out.getvalue()).decode()}
        if method == "DOM.getFrameOwner":
            return {"backendNodeId": 7}
        if method == "DOM.getBoxModel":
            b = OUTER
            q = [b["x"], b["y"], b["x"] + b["width"], b["y"], b["x"] + b["width"], b["y"] + b["height"], b["x"], b["y"] + b["height"]]
            return {"model": {"content": q}}
        if method == "Runtime.evaluate":
            return {"result": {"value": [1280, 720]}}
        return {}

    token = True

    async def evaluate(self, expression):
        return self.token if "h-captcha-response" in expression else [1280, 720]

    async def child_frames(self):
        return [FRAME] if self.open else []

    async def frame_send(self, frame):
        async def send(method, params=None):
            params = params or {}
            self.frame_calls.append(method)
            sel = params.get("selector", "")
            if method == "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            if method == "DOM.querySelector":
                return {"nodeId": {".prompt-text": 2, ".button-submit": 3}.get(sel, 0)}
            if method == "DOM.querySelectorAll":
                return {"nodeIds": list(range(100, 100 + len(self.tiles))) if sel == "div.task" else []}
            if method == "DOM.getOuterHTML":
                if params.get("nodeId") == 3:
                    return {"outerHTML": "<div class='button-submit'>Verify</div>"}
                return {"outerHTML": f"<div class='prompt-text'><span>{self.prompt}</span></div>"}
            if method == "DOM.getBoxModel":
                x, y, w, h = self.submit if params["nodeId"] == 3 else self.tiles[params["nodeId"] - 100]
                return {"model": {"content": [x, y, x + w, y, x + w, y + h, x, y + h]}}
            return {}
        return send


_real_local = hcaptcha._local


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda *_: real(0))
    monkeypatch.setattr(hcaptcha, "_local", lambda page: None)


def _solver(answer, seen):
    async def solver(task):
        seen.append(task)
        return answer
    return solver


@pytest.mark.asyncio
async def test_drag_page_goes_to_the_solver_and_is_dragged_with_the_button_held(tmp_path):
    surf, seen = Challenge(_drag_view(), "Please drag the screw to the empty joint"), []
    pointer = challenge.Pointer(surf, random.Random(3))
    out = await hcaptcha.solve(surf, pointer, _solver({"drags": [[70, 175, 250, 300]]}, seen), "https://x/", root=str(tmp_path))
    assert out["solved"] and out["pages"] == 1 and out["fallbacks"] == 1 and out["local"] == 0
    assert set(out["timing"][0]) == {"read", "answer", "act", "settle"}
    task = seen[0]
    assert task["kind"] == "image" and task["mode"] == "drag" and task["family"] == "screw"
    assert task["prompt"] == "Please drag the screw to the empty joint"
    kinds = [e["type"] for e in surf.events]
    down = kinds.index("mousePressed")
    assert surf.events[down]["x"] == 170 and surf.events[down]["y"] == 225
    held = [e for e in surf.events[down + 1:kinds.index("mouseReleased")] if e["type"] == "mouseMoved"]
    assert held and all(e["buttons"] == 1 and e["force"] == challenge.HELD for e in held)
    assert surf.events[down]["force"] == challenge.HELD and surf.events[kinds.index("mouseReleased")]["force"] == 0
    dropped = next(e for e in surf.events if e["type"] == "mouseReleased")
    assert (dropped["x"], dropped["y"]) == (350, 350)
    assert not any(m.startswith("Runtime.") for m in surf.frame_calls)

@pytest.mark.asyncio
async def test_a_drag_page_with_anchors_sends_the_marked_canvas_and_their_centres(tmp_path, monkeypatch):
    marked = Image.new("RGB", (40, 30), (1, 2, 3))
    centres = ({"A": [70.0, 175.0]}, {"1": [150.0, 186.0], "2": [250.0, 300.0]})
    pages = []
    monkeypatch.setattr(hcaptcha, "_anchors", lambda page: pages.append(page) or (marked, *centres))
    monkeypatch.setattr(hcaptcha, "_raw", lambda page: {"drags": [[100, 200, 300, 400]], "confidence": 0.1})
    monkeypatch.setattr(hcaptcha, "_hatch", lambda page: None)
    surf, seen = Challenge(_drag_view(), "Please drag the screw to the empty joint"), []
    pointer = challenge.Pointer(surf, random.Random(3))
    out = await hcaptcha.solve(surf, pointer, _solver({"drags": [[70, 175, 250, 300]]}, seen), "https://x/", root=str(tmp_path))
    x, y = pages[0]["canvas"][:2]
    assert out["solved"] and seen[0]["anchors"] == {"pieces": centres[0], "targets": centres[1],
                                                    "local": [[100 - x, 200 - y, 300 - x, 400 - y]]}
    assert Image.open(io.BytesIO(base64.b64decode(seen[0]["image"]))).size == (40, 30) and "hatch" not in seen[0]
    dropped = next(e for e in surf.events if e["type"] == "mouseReleased")
    assert (dropped["x"], dropped["y"]) == (350, 350)


@pytest.mark.asyncio
async def test_a_drag_page_without_anchors_sends_no_anchor_map(tmp_path, monkeypatch):
    monkeypatch.setattr(hcaptcha, "_anchors", lambda page: None)
    monkeypatch.setattr(hcaptcha, "_raw", lambda page: {"drags": [[1, 2, 3, 4]], "confidence": 0.1})
    surf, seen = Challenge(_drag_view(), "Please drag the screw to the empty joint"), []
    await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)), _solver({"drags": [[70, 175, 250, 300]]}, seen),
                         "https://x/", root=str(tmp_path))
    assert "anchors" not in seen[0] and "hatch" not in seen[0]


@pytest.mark.asyncio
async def test_a_letter_page_also_sends_the_hatch_board(tmp_path, monkeypatch):
    centres = ({"A": [70.0, 175.0]}, {"1": [150.0, 186.0], "2": [250.0, 300.0]})
    monkeypatch.setattr(hcaptcha, "_anchors", lambda page: (Image.new("RGB", (40, 30)), *centres))
    monkeypatch.setattr(hcaptcha, "_raw", lambda page: None)
    monkeypatch.setattr(hcaptcha, "_hatch", lambda page: Image.new("RGB", (40, 30), (9, 9, 9)))
    surf, seen = Challenge(_drag_view(), "Drag the letter to the place where it fits"), []
    await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)), _solver({"drags": [[70, 175, 250, 300]]}, seen),
                         "https://x/", root=str(tmp_path))
    board = Image.open(io.BytesIO(base64.b64decode(seen[0]["hatch"])))
    assert board.size == (40, 30) and board.getpixel((0, 0)) == (9, 9, 9)
    assert seen[0]["anchors"] == {"pieces": centres[0], "targets": centres[1]}


@pytest.mark.asyncio
async def test_a_field_letter_page_still_sends_the_local_pick_with_the_trial_off(tmp_path, monkeypatch):
    from hutch.vision import skills

    monkeypatch.delenv("HUTCH_VISION_TRIAL", raising=False)
    centres = ({"A": [70.0, 175.0]}, {"1": [150.0, 186.0], "2": [250.0, 300.0]})
    monkeypatch.setattr(hcaptcha, "_anchors", lambda page: (Image.new("RGB", (40, 30)), *centres))
    monkeypatch.setattr(hcaptcha, "_hatch", lambda page: None)
    monkeypatch.setattr(skills, "answer", lambda page: {"drags": [[170, 225, 350, 350]], "confidence": 0.0})
    assert skills.solve({"prompt": "Drag the letter to the place where it fits"}) is None
    surf, seen = Challenge(_drag_view(), "Drag the letter to the place where it fits"), []
    await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)), _solver({"drags": [[70, 175, 250, 300]]}, seen),
                         "https://signup.example.com/join", root=str(tmp_path))
    assert seen[0]["anchors"]["pieces"] == centres[0] and len(seen[0]["anchors"]["local"]) == 1



@pytest.mark.asyncio
async def test_binary_page_clicks_tiles_then_submit_and_records_the_corpus(tmp_path):
    tiles = [(20 + 100 * (i % 3), 130 + 100 * (i // 3), 90, 90) for i in range(9)]
    surf, seen = Challenge(_grid_view(), "Select vehicles that could be towed by this one", tiles), []
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)),
                               _solver({"cells": [1, 9]}, seen), root=str(tmp_path))
    assert out["solved"] and seen[0]["mode"] == "grid" and seen[0]["rows"] == 3
    pressed = [(e["x"] - 100, e["y"] - 50) for e in surf.events if e["type"] == "mousePressed"]
    assert len(pressed) == 3
    assert 20 <= pressed[0][0] <= 110 and 130 <= pressed[0][1] <= 220
    assert 220 <= pressed[1][0] <= 310 and 330 <= pressed[1][1] <= 420
    meta = json.loads(next(tmp_path.glob("field-*/meta.json")).read_text())
    assert meta["outcome"] == "pass" and meta["source"] == "llm" and meta["family"] == "vehicles"
    assert meta["answer"] == {"cells": [1, 9]} and meta["type"] == "binary"


@pytest.mark.asyncio
async def test_each_solver_task_names_the_corpus_page_it_is_recorded_as(tmp_path):
    tiles = [(20 + 100 * (i % 3), 130 + 100 * (i // 3), 90, 90) for i in range(9)]
    for record in (True, False):
        surf, seen = Challenge(_grid_view(), "Select vehicles that could be towed by this one", tiles), []
        await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"cells": [1, 9]}, seen),
                             hcaptcha.LAB_URL, root=str(tmp_path), record=record)
        if record:
            meta = json.loads(next(tmp_path.glob("live-*/meta.json")).read_text())
            assert seen[0]["page_id"] == meta["id"] and meta["id"].endswith("-01")
        else:
            assert "page_id" not in seen[0]


@pytest.mark.asyncio
async def test_only_our_lab_records_as_live_and_every_page_keeps_its_host(tmp_path):
    for url, origin in ((hcaptcha.LAB_URL, "live"), ("http://signup.gym.localhost:8471/join", "live"),
                        ("http://127.0.0.1:8471/join", "live"), ("https://accounts.hcaptcha.com/demo?sitekey=other", "field"),
                        ("https://signup.example.com/register", "field"), ("", "field")):
        assert hcaptcha._origin(url) == origin, url
    tiles = [(20 + 100 * (i % 3), 130 + 100 * (i // 3), 90, 90) for i in range(9)]
    for url, root in ((hcaptcha.LAB_URL, tmp_path / "lab"), ("https://signup.example.com/register", tmp_path / "site")):
        surf = Challenge(_grid_view(), "Select vehicles that could be towed by this one", tiles)
        await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"cells": [1, 9]}, []), url,
                             root=str(root))
    lab = json.loads(next((tmp_path / "lab").glob("live-*/meta.json")).read_text())
    site = json.loads(next((tmp_path / "site").glob("field-*/meta.json")).read_text())
    assert lab["origin"] == "live" and lab["host"] == "accounts.hcaptcha.com"
    assert site["origin"] == "field" and site["host"] == "signup.example.com" and not site["id"].startswith("live-")


@pytest.mark.asyncio
async def test_an_answer_outside_the_view_is_never_clicked(tmp_path):
    surf = Challenge(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)),
                               _solver({"drags": [[70, 175, 900, 300]]}, []), root=str(tmp_path))
    assert not out["solved"] and not [e for e in surf.events if e["type"] == "mousePressed"]


@pytest.mark.asyncio
async def test_a_trusted_local_answer_spends_no_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(hcaptcha, "_local", lambda page: {"drags": [[70, 175, 250, 300]], "confidence": 0.9})
    surf, seen = Challenge(_drag_view(), "Please drag the screw to the empty joint"), []
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({}, seen), root=str(tmp_path))
    assert out["solved"] and out["local"] == 1 and out["fallbacks"] == 0 and not seen
    assert json.loads(next(tmp_path.glob("field-*/meta.json")).read_text())["source"] == "local"


@pytest.mark.asyncio
async def test_an_unrouted_page_asks_the_local_solver_and_falls_back_outside_trial(tmp_path, monkeypatch):
    from hutch import vision
    monkeypatch.delenv("HUTCH_VISION_TRIAL", raising=False)
    asked = []
    monkeypatch.setattr(hcaptcha, "_local", lambda page: asked.append(page["prompt"]) or _real_local(page))
    prompt = "Select every tile showing a test pattern"
    assert vision.route(prompt) is None
    tiles = [(20 + 100 * (i % 3), 130 + 100 * (i // 3), 90, 90) for i in range(9)]
    surf, seen = Challenge(_grid_view(), prompt, tiles), []
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"cells": [2]}, seen),
                               root=str(tmp_path))
    assert asked == [prompt]
    assert out["solved"] and out["local"] == 0 and out["fallbacks"] == 1 and seen[0]["family"] is None
    assert json.loads(next(tmp_path.glob("field-*/meta.json")).read_text())["source"] == "llm"


@pytest.mark.asyncio
async def test_no_challenge_frame_means_nothing_to_solve(tmp_path):
    surf = Challenge(_drag_view(), "x")
    surf.open, surf.token = False, False
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), None, root=str(tmp_path))
    assert not out["solved"] and out["pages"] == 0


@pytest.mark.asyncio
async def test_same_process_frames_keep_their_url_fragment():
    class Local(Challenge):
        async def child_frames(self):
            return []

        async def send(self, method, params=None):
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "top", "url": "https://x/"}, "childFrames": [
                    {"frame": {"id": "c1", "url": "https://newassets.hcaptcha.com/captcha/v1/a/static/hcaptcha.html",
                               "urlFragment": "#frame=challenge&id=1"}}]}}
            return await super().send(method, params)

    found = await hcaptcha.frames(Local(_grid_view(), "x"))
    assert found == [{"id": "c1", "local": True, "url": "https://newassets.hcaptcha.com/captcha/v1/a/static/hcaptcha.html#frame=challenge&id=1"}]
    assert hcaptcha.FRAME.search(found[0]["url"])


@pytest.mark.asyncio
async def test_a_closed_challenge_without_a_token_is_not_a_pass(tmp_path):
    surf = Challenge(_drag_view(), "Please drag the screw to the empty joint")
    surf.evaluate = lambda expression: asyncio.sleep(0, False)
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)),
                               _solver({"drags": [[70, 175, 250, 300]]}, []), root=str(tmp_path))
    assert not out["solved"] and "token" in out["reason"]
    assert json.loads(next(tmp_path.glob("field-*/meta.json")).read_text())["outcome"] == "unknown"


def _wheels_view():
    a = np.full((470, 500, 3), 255, "uint8")
    a[10:100, 10:490] = (0, 128, 138)
    a[18:92, 400:482] = (200, 60, 60)
    a[110:460, 10:490] = np.random.default_rng(3).integers(0, 255, (350, 480, 3), dtype="uint8")
    return Image.fromarray(a)


@pytest.mark.asyncio
async def test_fallback_gets_only_the_canvas_and_the_example_and_answers_shift_back(tmp_path):
    class Wheels(Challenge):
        async def frame_send(self, frame):
            send = await super().frame_send(frame)

            async def wrapped(method, params=None):
                if method == "DOM.querySelector" and (params or {}).get("selector") == "canvas":
                    return {"nodeId": 9}
                if method == "DOM.getBoxModel" and params["nodeId"] == 9:
                    return {"model": {"content": [10, 110, 490, 110, 490, 460, 10, 460]}}
                return await send(method, params)
            return wrapped

    surf, seen = Wheels(_wheels_view(), "Select the vehicle with the same number of wheels as the example"), []
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)),
                               _solver({"points": [[30, 40]]}, seen), root=str(tmp_path))
    task = seen[0]
    assert task["family"] == "wheels" and "wheel" in task["hint"]
    assert task["cropped"] and Image.open(io.BytesIO(base64.b64decode(task["image"]))).size == (480, 350)
    assert Image.open(io.BytesIO(base64.b64decode(task["example"]))).size == (164, 148)
    meta = json.loads(next(tmp_path.glob("field-*/meta.json")).read_text())
    assert meta["answer"] == {"points": [[40, 150]]} and meta["example"] == [400, 18, 82, 74]


@pytest.mark.asyncio
async def test_a_canvas_that_never_draws_is_not_sent_to_the_solver(tmp_path):
    seen = []
    surf = Challenge(Image.fromarray(np.full((470, 500, 3), 200, "uint8")), "Click the flower the bee never lands on")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"points": [[5, 5]]}, seen),
                               root=str(tmp_path))
    assert not out["solved"] and out["reason"] == "challenge never drew" and not seen and not surf.events


@pytest.mark.asyncio
async def test_a_grid_still_on_its_loading_tiles_is_answered_only_once_drawn(tmp_path):
    tiles = [(20 + 130 * (i % 3), 130 + 110 * (i // 3), 100, 100) for i in range(9)]
    a = np.full((470, 500, 3), 255, "uint8")
    a[10:100, 10:490] = (0, 128, 138)
    for x, y, w, h in tiles:
        a[y + 32:y + 68, x + 32:x + 68] = 232
        a[y + 48:y + 52, x + 40:x + 60:7] = 150
    drawn = _grid_view()

    class Loading(Challenge):
        shots = 0

        async def send(self, method, params=None):
            if method == "Page.captureScreenshot":
                self.shots += 1
                self.view = drawn if self.shots > 2 else Image.fromarray(a)
            return await super().send(method, params)

    asked_at = []

    async def solver(task):
        asked_at.append((surf.shots, len(surf.events)))
        return {"cells": [1]}

    surf = Loading(Image.fromarray(a), "Find things you push or pull on the floor to use", tiles)
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), solver, root=str(tmp_path))
    assert out["solved"] and out["pages"] == 1 and asked_at == [(3, 0)]
    assert hcaptcha._blank({"tiles": tiles, "image": Image.fromarray(a)}) and not hcaptcha._blank(
        {"tiles": tiles, "image": drawn})


def _scene(bee):
    a = np.full((330, 480, 3), 120, "uint8")
    a[40:90, 40:90] = (230, 60, 160)
    a[200:250, 300:350] = (240, 240, 240)
    if bee:
        x, y = bee
        a[y:y + 14, x:x + 18] = (250, 200, 0)
    return Image.fromarray(a)


def test_trail_rings_where_the_bee_went_and_leaves_the_untouched_flower():
    frames = [_scene(b) for b in [(50, 50), (60, 60), (50, 50), (310, 210), (320, 215), (310, 210), (50, 52), (312, 212)]]
    img, seen = cv.trail(frames)
    near = lambda p, q: abs(p[0] - q[0]) < 30 and abs(p[1] - q[1]) < 30
    assert any(near(s, (59, 57)) for s in seen) and any(near(s, (319, 217)) for s in seen)
    assert not any(near(s, (10, 10)) for s in seen)
    assert img.size == (480, 330)


@pytest.mark.asyncio
async def test_an_animated_family_records_frames_and_sends_the_trail(tmp_path):
    seen = []
    surf = Challenge(_wheels_view(), "Click the flower the bee never lands on")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"points": [[30, 40]]}, seen),
                               root=str(tmp_path))
    assert "Red rings" in seen[0]["hint"]
    assert len(list(next(tmp_path.glob("field-*")).glob("frames/*.png"))) == 8


@pytest.mark.asyncio
async def test_a_tile_grid_with_an_unloaded_tile_is_not_answered(tmp_path):
    view = _grid_view()
    a = np.asarray(view).copy()
    a[130:220, 20:110] = 245
    tiles = [(20 + 100 * (i % 3), 130 + 100 * (i // 3), 90, 90) for i in range(9)]
    seen = []
    surf = Challenge(Image.fromarray(a), "Find everything you take camping", tiles)
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"cells": [1]}, seen),
                               root=str(tmp_path))
    assert out["reason"] == "challenge never drew" and not seen


def test_a_drag_prompt_is_a_drag_page_even_when_the_move_pills_are_hidden():
    page = {"tiles": None, "prompt": "Please drag the square to the loop that is closed", "image": _grid_view()}
    assert hcaptcha._kind(page) == "drag"
    assert hcaptcha._kind({**page, "prompt": "Place the correct animal icon that fits the grid pattern"}) == "drag"
    assert hcaptcha._kind({**page, "prompt": "Click the flower the bee never lands on"}) == "area"


@pytest.mark.asyncio
async def test_a_checkbox_that_opens_nothing_is_clicked_twice_and_reported(tmp_path):
    class Closed(Challenge):
        async def child_frames(self):
            return [{"id": "cb", "url": "https://newassets.hcaptcha.com/captcha/v1/x/static/hcaptcha.html#frame=checkbox", "key": 2}]

    surf = Closed(_drag_view(), "x")
    surf.token = False
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), None, root=str(tmp_path))
    assert out["reason"] == "no challenge on screen" and not out["solved"]
    assert len(out["checkbox"]) == 2 and out["checkbox"][0]["outer"] == [100, 50, 500, 470]
    assert len([e for e in surf.events if e["type"] == "mousePressed"]) == 1
    assert [c["path"] for c in out["checkbox"]] == ["pointer", "keyboard"]
    assert all(isinstance(c["t"], float) for c in out["checkbox"]) and set(out["steps"]) == {"token", "frames", "diag"}


@pytest.mark.asyncio
async def test_a_checkbox_click_that_never_returns_ends_the_solve_naming_the_call(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(hcaptcha, "CALL", 0.2)

    class Stuck(Challenge):
        async def child_frames(self):
            return [{"id": "cb", "url": "https://newassets.hcaptcha.com/captcha/v1/x/static/hcaptcha.html#frame=checkbox", "key": 2}]

        async def send(self, method, params=None):
            if method == "Input.dispatchMouseEvent":
                await asyncio.Event().wait()
            return await super().send(method, params)

    surf = Stuck(_drag_view(), "x")
    surf.token = False
    started = time.monotonic()
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), None, root=str(tmp_path))
    assert not out["solved"] and (out["reason"], out["phase"], out["call"]) == ("deadline", "open", "click")
    assert time.monotonic() - started < 3


@pytest.mark.asyncio
async def test_a_solve_past_its_deadline_comes_back_unsolved_and_keeps_its_page(tmp_path, monkeypatch):
    monkeypatch.setattr(hcaptcha, "DEADLINE", 0.5)

    async def never(task):
        await asyncio.Event().wait()

    surf = Challenge(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)), never, root=str(tmp_path))
    assert not out["solved"] and (out["reason"], out["phase"]) == ("deadline", "answer") and "call" not in out
    assert (out["local"], out["fallbacks"], sum(out["fallbacks_by_family"].values())) == (0, 1, 1)
    assert len(list(tmp_path.glob("*/meta.json"))) == 1


@pytest.mark.asyncio
async def test_a_space_press_cut_off_mid_way_still_lets_the_key_up():
    sent = []

    class Keys:
        async def send(self, method, params=None):
            sent.append(params["type"])
            if params["type"] == "keyDown":
                await asyncio.Event().wait()

    task = asyncio.ensure_future(hcaptcha._press_space(Keys(), random.Random(1)))
    while not sent:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sent == ["keyDown", "keyUp"]


@pytest.mark.asyncio
async def test_a_token_after_the_checkbox_without_a_challenge_is_a_passive_pass(tmp_path):
    class Passive(Challenge):
        async def child_frames(self):
            return [{"id": "cb", "url": "https://newassets.hcaptcha.com/captcha/v1/x/static/hcaptcha.html#frame=checkbox", "key": 2}]

    surf = Passive(_drag_view(), "x")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), None, root=str(tmp_path))
    assert out["solved"] and out["reason"] == "passed passively" and out["pages"] == 0


@pytest.mark.asyncio
async def test_a_slow_verify_is_waited_out_without_answering_the_page_again(tmp_path, monkeypatch):
    import time
    import types

    clock = [0.0]

    def tick():
        clock[0] += 0.5
        return clock[0]

    monkeypatch.setattr(hcaptcha, "time", types.SimpleNamespace(monotonic=tick, time=time.time))

    class SlowVerify(Challenge):
        pressed_at, presses = None, 0

        async def send(self, method, params=None):
            was_open = self.open
            out = await super().send(method, params)
            if was_open and not self.open:
                self.open, self.pressed_at, self.presses = True, clock[0], self.presses + 1
            return out

        async def child_frames(self):
            if self.pressed_at is not None and clock[0] - self.pressed_at >= 9.5:
                self.open = False
            return [FRAME] if self.open else []

    surf = SlowVerify(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)),
                               _solver({"drags": [[70, 175, 250, 300]]}, []), root=str(tmp_path))
    assert out["solved"] and out["pages"] == 1 and surf.presses == 1
    assert out["timing"][0]["settle"] >= 9


@pytest.mark.asyncio
async def test_a_piece_moved_by_the_answer_is_not_taken_for_a_new_page(tmp_path, monkeypatch):
    import time
    import types

    clock = [0.0]

    def tick():
        clock[0] += 0.5
        return clock[0]

    monkeypatch.setattr(hcaptcha, "time", types.SimpleNamespace(monotonic=tick, time=time.time))

    class MovedPiece(Challenge):
        pressed_at, presses = None, 0

        async def send(self, method, params=None):
            params = params or {}
            if method == "Input.dispatchMouseEvent" and params.get("type") == "mouseReleased" and self.pressed_at is None:
                x, y = int(params["x"] - OUTER["x"]), int(params["y"] - OUTER["y"])
                if not (380 <= x <= 480 and 400 <= y <= 440):
                    a = np.asarray(self.view).copy()
                    a[y - 10:y + 10, x - 10:x + 10] = (250, 250, 250)
                    self.view = Image.fromarray(a)
            was_open = self.open
            out = await super().send(method, params)
            if was_open and not self.open:
                self.open, self.pressed_at, self.presses = True, clock[0], self.presses + 1
            return out

        async def child_frames(self):
            if self.pressed_at is not None and clock[0] - self.pressed_at >= 9.5:
                self.open = False
            return [FRAME] if self.open else []

    seen = []
    surf = MovedPiece(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)),
                               _solver({"drags": [[70, 175, 250, 300]]}, seen), root=str(tmp_path))
    assert out["solved"] and out["pages"] == 1 and surf.presses == 1 and len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("closes_after,token", [(9.5, True), (None, True), (None, False)])
async def test_a_frame_left_blank_while_the_answer_is_checked_is_not_a_new_page(tmp_path, monkeypatch, closes_after,
                                                                                token):
    import time
    import types

    clock = [0.0]

    def tick():
        clock[0] += 0.5
        return clock[0]

    monkeypatch.setattr(hcaptcha, "time", types.SimpleNamespace(monotonic=tick, time=time.time))

    class Checking(Challenge):
        pressed_at, presses = None, 0

        async def send(self, method, params=None):
            was_open = self.open
            out = await super().send(method, params)
            if was_open and not self.open:
                self.open, self.pressed_at, self.presses = True, clock[0], self.presses + 1
                self.view = Image.new("RGB", self.view.size, (250, 250, 250))
            return out

        async def child_frames(self):
            if closes_after and self.pressed_at is not None and clock[0] - self.pressed_at >= closes_after:
                self.open = False
            return [FRAME] if self.open else []

    seen = []
    surf = Checking(_drag_view(), "Please drag the screw to the empty joint")
    surf.token = token
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)),
                               _solver({"drags": [[70, 175, 250, 300]]}, seen), root=str(tmp_path))
    assert out["pages"] == 1 and surf.presses == 1 and len(seen) == 1
    assert out["solved"] if token else out == {**out, "solved": False, "reason": "challenge never drew"}
    assert out["timing"][0]["settle"] <= 16


@pytest.mark.asyncio
async def test_the_old_board_shown_after_a_wrong_answer_is_not_answered_again(tmp_path, monkeypatch):
    import time
    import types

    clock = [0.0]

    def tick():
        clock[0] += 0.5
        return clock[0]

    monkeypatch.setattr(hcaptcha, "time", types.SimpleNamespace(monotonic=tick, time=time.time))
    piece = {"first": (70, 175), "try again": (250, 300), "fresh": (70, 175)}

    class TryAgain(Challenge):
        board, label, wrong_at, grabbed = "first", "Skip", None, None

        async def send(self, method, params=None):
            params = params or {}
            if method == "Input.dispatchMouseEvent" and params.get("type") in ("mousePressed", "mouseReleased"):
                x, y = params["x"] - OUTER["x"], params["y"] - OUTER["y"]
                px, py = piece[self.board]
                if params["type"] == "mousePressed":
                    self.grabbed = abs(x - px) < 30 and abs(y - py) < 30
                elif self.grabbed and not (380 <= x <= 480 and 400 <= y <= 440):
                    self.label = "Verify"
            was_open = self.open
            out = await super().send(method, params)
            if was_open and not self.open and self.board == "first":
                a = np.asarray(self.view).copy()
                a[290:310, 240:260] = (250, 250, 250)
                self.open, self.board, self.view, self.wrong_at = True, "try again", Image.fromarray(a), clock[0]
            return out

        def redraw(self):
            self.board, self.view, self.label = "fresh", _drag_view(9), "Skip"

        async def child_frames(self):
            if self.board == "try again" and clock[0] - self.wrong_at >= 3:
                self.redraw()
            return [FRAME] if self.open else []

        async def frame_send(self, frame):
            send = await super().frame_send(frame)

            async def labelled(method, params=None):
                if method == "DOM.getOuterHTML" and (params or {}).get("nodeId") == 3:
                    return {"outerHTML": f"<div class='button-submit'>{self.label}</div>"}
                return await send(method, params)
            return labelled

    seen = []

    async def solver(task):
        seen.append(surf.board)
        if surf.board == "try again":
            surf.redraw()
            return {"drags": [[250, 300, 400, 300]]}
        return {"drags": [[70, 175, 250, 300]]}

    surf = TryAgain(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)), solver, root=str(tmp_path))
    assert out["solved"] and seen == ["first", "fresh"], (out, seen)


@pytest.mark.asyncio
async def test_the_next_panel_opening_on_verify_is_answered_without_waiting(tmp_path, monkeypatch):
    import time
    import types

    clock = [0.0]

    def tick():
        clock[0] += 0.5
        return clock[0]

    monkeypatch.setattr(hcaptcha, "time", types.SimpleNamespace(monotonic=tick, time=time.time))

    class TwoPanels(Challenge):
        panel, label, widths = 1, "Skip", (24, 8)

        async def send(self, method, params=None):
            params = params or {}
            if method == "Input.dispatchMouseEvent" and params.get("type") == "mouseReleased":
                x, y = params["x"] - OUTER["x"], params["y"] - OUTER["y"]
                if not (380 <= x <= 480 and 400 <= y <= 440) and self.panel == 1:
                    self.label = "Next"
            was_open = self.open
            out = await super().send(method, params)
            if was_open and not self.open and self.panel == 1:
                self.open, self.panel, self.view = True, 2, _drag_view(9)
                self.label, self.widths = "Verify", (8, 24)
            return out

        async def frame_send(self, frame):
            send = await super().frame_send(frame)

            async def crumbs(method, params=None):
                params = params or {}
                if method == "DOM.getOuterHTML" and params.get("nodeId") == 3:
                    return {"outerHTML": f"<div class='button-submit'>{self.label}</div>"}
                if method == "DOM.querySelectorAll" and params.get("selector") == ".Crumb":
                    return {"nodeIds": [200, 201]}
                if method == "DOM.getAttributes" and params.get("nodeId") in (200, 201):
                    width = self.widths[params["nodeId"] - 200]
                    return {"attributes": ["class", "Crumb", "style", f"width: {width}px; height: 8px; left: 0px;"]}
                return await send(method, params)
            return crumbs

    seen = []
    surf = TwoPanels(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(3)),
                               _solver({"drags": [[70, 175, 250, 300]]}, seen), root=str(tmp_path))
    assert out["solved"] and out["pages"] == 2 and len(seen) == 2
    assert out["timing"][0]["settle"] < 3, out["timing"]
    ids = sorted(json.loads(meta.read_text())["id"] for meta in tmp_path.glob("*/meta.json"))
    assert [task["page_id"] for task in seen] == ids and ids[1].endswith("-02")


@pytest.mark.asyncio
async def test_a_node_that_vanishes_mid_read_is_read_again(tmp_path):
    class Flaky(Challenge):
        failed = False

        async def frame_send(self, frame):
            send = await super().frame_send(frame)

            async def wrapped(method, params=None):
                if method == "DOM.getOuterHTML" and not self.failed:
                    self.failed = True
                    raise RuntimeError("Could not find node with given id")
                return await send(method, params)
            return wrapped

    surf = Flaky(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)),
                               _solver({"drags": [[70, 175, 250, 300]]}, []), root=str(tmp_path))
    assert out["solved"] and out["pages"] == 1


@pytest.mark.asyncio
async def test_a_banner_over_an_empty_canvas_is_not_answered_and_a_failed_page_is_kept(tmp_path):
    a = np.full((470, 500, 3), 235, "uint8")
    a[10:100, 10:490] = (0, 128, 138)
    seen = []
    surf = Challenge(Image.fromarray(a), "Drag the correct shape to its matching outline")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"drags": []}, seen),
                               root=str(tmp_path))
    assert out["reason"] == "challenge never drew" and not seen
    b = np.random.default_rng(9).integers(0, 255, (470, 500, 3), dtype="uint8")
    b[10:100, 10:490] = (0, 128, 138)
    surf = Challenge(Image.fromarray(b), "Drag the correct shape to its matching outline")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"error": "x"}, seen),
                               root=str(tmp_path))
    assert out["reason"] == "solver gave no usable answer"
    assert json.loads(next(tmp_path.glob("field-*/meta.json")).read_text())["answer"] == {}


@pytest.mark.asyncio
async def test_a_drag_page_waits_for_its_pieces_but_still_answers_when_none_show(tmp_path, monkeypatch):
    reads = []
    real = hcaptcha.read

    async def counting(*a, **k):
        reads.append(1)
        return await real(*a, **k)

    monkeypatch.setattr(hcaptcha, "read", counting)
    seen = []
    surf = Challenge(_grid_view(), "Please drag the square to the loop that is closed")
    await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)), _solver({"drags": [[50, 50, 200, 200]]}, seen),
                         root=str(tmp_path))
    assert seen and len(reads) >= 6


@pytest.mark.asyncio
async def test_a_token_that_arrives_a_moment_after_the_frame_closes_still_counts(tmp_path):
    class Late(Challenge):
        calls = 0

        async def evaluate(self, expression):
            if "h-captcha-response" in expression:
                Late.calls += 1
                return Late.calls > 2
            return [1280, 720]

    surf = Late(_drag_view(), "Please drag the screw to the empty joint")
    out = await hcaptcha.solve(surf, challenge.Pointer(surf, random.Random(1)),
                               _solver({"drags": [[70, 175, 250, 300]]}, []), root=str(tmp_path))
    assert out["solved"]


class _Tower:
    def __init__(self, letters):
        self.letters = letters

    def images(self, crops):
        np = pytest.importorskip("numpy")
        return np.eye(26)[[ord(c) - 65 for c in self.letters[:len(crops)]]]

    def texts(self, texts):
        np = pytest.importorskip("numpy")
        return np.eye(26)[:len(texts)]


@pytest.mark.asyncio
async def test_a_letter_page_whose_towers_split_sends_the_solver_no_local_pick(monkeypatch):
    np = pytest.importorskip("numpy")
    from hutch import vision
    from hutch.vision import embed
    y, x = np.mgrid[0:470, 0:500]
    a = np.where(y % 6 < 3, 90.0, 170.0)
    a[:, 360:] = 150
    for cx in (100, 250):
        letter = (abs(x - cx) < 30) & (abs(y - 300) < 30)
        a[letter] = np.where((x + y)[letter] % 8 < 4, 125, 145)
    a[170:220, 405:435] = 30
    page = {"prompt": "Drag the letter to the place where it fits", "type": "drag", "canvas": [0, 0, 500, 470],
            "tiles": [], "example": None, "image": Image.fromarray(np.stack([a] * 3, -1).astype("uint8"))}
    monkeypatch.setattr(cv, "header", lambda img: ([0, 0, 500, 90], None))
    monkeypatch.setattr(cv, "badges", lambda img: [[390, 122, 60, 20]])
    monkeypatch.setattr(cv, "glyphs", lambda board: [[58, 150, 60, 60], [208, 150, 60, 60]])
    monkeypatch.setattr(embed, "ready", lambda root=None, models=None: True)
    centres = ({"A": [420.0, 179.0]}, {"1": [100.0, 300.0], "2": [250.0, 300.0]})
    monkeypatch.setattr(hcaptcha, "_anchors", lambda p: (Image.new("RGB", (40, 30)), *centres))
    monkeypatch.setattr(hcaptcha, "_hatch", lambda p: None)
    seen = []

    async def solver(task):
        seen.append(task)
        return {"drags": [[420, 179, 100, 300]]}

    towers = {}
    monkeypatch.setattr(embed, "embedder", lambda model="clip-b32": towers[model])
    for second, local in (("CCCA", True), ("CCAC", False), ("DDDA", False)):
        towers.update({"openclip-b32-laion2b": _Tower("CCCA"), "clip-b32": _Tower(second)})
        await hcaptcha._fallback(solver, page, vision.route(page["prompt"]), "https://x/")
        assert ("local" in seen[-1]["anchors"]) is local, second
    assert seen[0]["anchors"]["local"] == [[420, 179, 100, 300]]


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,confidence,family,sent", [
    ("Please drag the missing spiral piece to its matching gap", 0.05, None, False),
    ("Please drag the missing spiral piece to its matching gap", 0.45, None, False),
    ("Please drag the missing spiral piece to its matching gap", 0.55, None, True),
    ("Place the correct shape in the empty cell", 0.29, None, False),
    ("Place the correct shape in the empty cell", 0.3, None, True),
    ("Drag the new thing to its place", 0.9, {"name": "new", "type": "drag", "handler": "spiral"}, False),
])
async def test_a_check_pick_is_sent_only_when_its_family_would_trust_it(monkeypatch, prompt, confidence, family, sent):
    from hutch import vision
    from hutch.vision import skills
    if family:
        monkeypatch.setattr(vision, "route", lambda p: family)
    monkeypatch.setattr(skills, "answer", lambda page: {"drags": [[100, 200, 300, 400]], "confidence": confidence})
    centres = ({"A": [70.0, 175.0]}, {"1": [150.0, 186.0]})
    monkeypatch.setattr(hcaptcha, "_anchors", lambda page: (Image.new("RGB", (40, 30)), *centres))
    monkeypatch.setattr(hcaptcha, "_hatch", lambda page: None)
    page = {"prompt": prompt, "type": "drag", "canvas": [0, 0, 500, 470], "tiles": [], "example": None,
            "image": _drag_view()}
    seen = []
    await hcaptcha._fallback(_solver({"drags": [[70, 175, 150, 186]]}, seen), page, vision.route(prompt), "https://x/")
    assert ("local" in seen[0]["anchors"]) is sent

