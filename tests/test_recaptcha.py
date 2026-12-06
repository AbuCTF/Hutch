import asyncio
import base64
import io
import json
import random

import pytest

from hutch import challenge, recaptcha

np = pytest.importorskip("numpy")
from PIL import Image  # noqa: E402

OUTER = {"x": 100, "y": 60, "width": 400, "height": 580}
BFRAME = {"id": "b1", "url": "https://www.google.com/recaptcha/api2/bframe?hl=en&v=x&k=key"}
TILES = [(10 + 128 * (i % 3), 120 + 128 * (i // 3), 126, 126) for i in range(9)]
VERIFY = (290, 520, 100, 40)


class Board(challenge.Surface):
    """An open reCAPTCHA image challenge. ``truth`` holds the tiles that match; a dynamic board replaces each
    clicked tile with the next picture from ``refill`` (True = it matches too)."""

    def __init__(self, prompt, truth, *, dynamic=False, refill=(), selected=()):
        self.prompt, self.truth, self.dynamic, self.refill = prompt, set(truth), dynamic, list(refill)
        self.selected, self.srcs = set(selected), [f"p/{i}" for i in range(9)]
        self.open, self.token, self.events, self.verified, self.errors = True, False, [], 0, set()
        self.view = Image.fromarray(np.random.default_rng(2).integers(0, 255, (580, 400, 3), dtype="uint8"))

    def _hit(self, x, y):
        for n, (tx, ty, tw, th) in enumerate(TILES, 1):
            if tx + OUTER["x"] <= x <= tx + tw + OUTER["x"] and ty + OUTER["y"] <= y <= ty + th + OUTER["y"]:
                return n
        vx, vy, vw, vh = VERIFY
        return "verify" if vx + OUTER["x"] <= x <= vx + vw + OUTER["x"] and vy + OUTER["y"] <= y <= vy + vh + OUTER["y"] else None

    def _release(self, x, y):
        hit = self._hit(x, y)
        if hit == "verify":
            self.verified += 1
            if self.selected == self.truth or (self.dynamic and not self.truth):
                self.open, self.token = False, True
            else:
                self.errors = {"incorrect"}
        elif isinstance(hit, int) and self.dynamic:
            if hit in self.truth:
                self.truth.discard(hit)
                if self.refill and self.refill.pop(0):
                    self.truth.add(hit)
            self.srcs[hit - 1] += "+"
        elif isinstance(hit, int):
            self.selected ^= {hit}

    async def send(self, method, params=None):
        params = params or {}
        if method == "Input.dispatchMouseEvent":
            self.events.append(params)
            if params["type"] == "mouseReleased":
                self._release(params["x"], params["y"])
        if method == "Page.captureScreenshot":
            out = io.BytesIO()
            self.view.save(out, "PNG")
            return {"data": base64.b64encode(out.getvalue()).decode()}
        if method == "DOM.getFrameOwner":
            return {"backendNodeId": 7}
        if method == "DOM.getBoxModel":
            b = OUTER
            return {"model": {"content": [b["x"], b["y"], b["x"] + b["width"], b["y"], b["x"] + b["width"],
                                          b["y"] + b["height"], b["x"], b["y"] + b["height"]]}}
        return {}

    async def evaluate(self, expression):
        if "g-recaptcha-response" in expression:
            return self.token
        if "bframe" in expression:
            return self.open
        return [1280, 720]

    async def child_frames(self):
        return [BFRAME] if self.open else []

    async def local_frames(self):
        return []

    async def frame_send(self, frame):
        nodes = {recaptcha.DESC: 2, recaptcha.TABLE: 3, recaptcha.VERIFY: 4,
                 **{sel: 50 + i for i, sel in enumerate(recaptcha.ERRORS.values())}}
        names = list(recaptcha.ERRORS)

        async def send(method, params=None):
            params = params or {}
            sel, node = params.get("selector", ""), params.get("nodeId")
            if method == "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            if method == "DOM.querySelector":
                return {"nodeId": nodes.get(sel, 0)}
            if method == "DOM.querySelectorAll":
                return {"nodeIds": list(range(100, 109)) if sel == recaptcha.TILE else []}
            if method == "DOM.getOuterHTML":
                if node == 2:
                    tail = " Click verify once there are none left." if self.dynamic else ""
                    return {"outerHTML": f"<div class='rc-imageselect-desc-wrapper'>{self.prompt}{tail}</div>"}
                if node == 3:
                    return {"outerHTML": "<table class='rc-imageselect-table-33'></table>"}
                if 100 <= node < 109:
                    n = node - 99
                    picked = " rc-imageselect-tileselected" if n in self.selected else ""
                    return {"outerHTML": f'<td class="rc-imageselect-tile{picked}"><img class="rc-image-tile-33" '
                                         f'src="{self.srcs[n - 1]}"></td>'}
                return {"outerHTML": ""}
            if method == "DOM.getBoxModel":
                if 50 <= node < 50 + len(names):
                    if names[node - 50] not in self.errors:
                        raise RuntimeError("not rendered")
                    x, y, w, h = (10, 500, 200, 20)
                else:
                    x, y, w, h = VERIFY if node == 4 else TILES[node - 100]
                return {"model": {"content": [x, y, x + w, y, x + w, y + h, x, y + h]}}
            return {}
        return send


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda *_: real(0))
    monkeypatch.setattr(recaptcha, "_local", lambda page: None)


def _pressed(board):
    return [board._hit(e["x"], e["y"]) for e in board.events if e["type"] == "mousePressed"]


def _solver(answers, seen):
    async def solver(task):
        seen.append(task)
        return answers.pop(0) if isinstance(answers, list) else answers
    return solver


def test_the_prompt_names_the_target_the_probe_knows():
    assert recaptcha.target("Select all images with traffic lights") == "Traffic Light"
    assert recaptcha.target("Select all squares with motorcycles If there are none, click skip") == "Motorcycle"
    assert recaptcha.target("Select all images with a fire hydrant") == "Hydrant"
    assert recaptcha.target("Select all images with crosswalks Click verify once there are none left.") == "Crosswalk"
    assert recaptcha.target("Select all images with taxis") is None


@pytest.mark.asyncio
async def test_a_static_board_clicks_the_answer_then_verify_and_counts_only_the_token(tmp_path):
    board, seen = Board("Select all images with buses", {1, 5}), []
    out = await recaptcha.solve(board, challenge.Pointer(board, random.Random(1)), _solver({"cells": [1, 5]}, seen),
                                "http://127.0.0.1:8471/practice", root=str(tmp_path))
    assert out["solved"] and out["fallbacks"] == 1 and out["boards"] == 1
    assert _pressed(board) == [1, 5, "verify"]
    task = seen[0]
    assert task["vendor"] == "recaptcha" and task["mode"] == "grid" and (task["rows"], task["cols"]) == (3, 3)
    assert task["numbered"] and task["prompt"].startswith("Select all images with buses")
    assert Image.open(io.BytesIO(base64.b64decode(task["image"]))).size == (382, 382)
    meta = json.loads(next(tmp_path.glob("live-*/meta.json")).read_text())
    assert meta["vendor"] == "recaptcha" and meta["host"] == "127.0.0.1" and meta["outcome"] == "pass"


@pytest.mark.asyncio
async def test_a_dynamic_board_is_solved_again_until_nothing_matches():
    board, seen = Board("Select all images with crosswalks", {2, 4}, dynamic=True, refill=[False, True, False]), []
    out = await recaptcha.solve(board, challenge.Pointer(board, random.Random(2)),
                                _solver([{"cells": [2, 4]}, {"cells": [4]}, {"cells": []}], seen), record=False)
    assert out["solved"] and len(seen) == 3
    assert _pressed(board) == [2, 4, 4, "verify"]


@pytest.mark.asyncio
async def test_a_wrong_tile_left_selected_is_clicked_off():
    board = Board("Select all images with cars", {1}, selected={3})
    out = await recaptcha.solve(board, challenge.Pointer(board, random.Random(3)), _solver({"cells": [1]}, []),
                                record=False)
    assert out["solved"] and sorted(_pressed(board)[:2]) == [1, 3]


@pytest.mark.asyncio
async def test_an_answer_off_the_grid_clicks_nothing():
    board = Board("Select all images with cars", {1})
    out = await recaptcha.solve(board, challenge.Pointer(board, random.Random(4)), _solver({"cells": [10]}, []),
                                record=False)
    assert not out["solved"] and out["reason"] == "answer out of range" and not board.events


@pytest.mark.asyncio
async def test_a_site_page_records_as_field_with_its_host(tmp_path):
    board = Board("Select all images with buses", {2})
    await recaptcha.solve(board, challenge.Pointer(board, random.Random(5)), _solver({"cells": [2]}, []),
                          "https://signup.example.com/join", root=str(tmp_path))
    meta = json.loads(next(tmp_path.glob("field-*/meta.json")).read_text())
    assert meta["origin"] == "field" and meta["host"] == "signup.example.com"


@pytest.mark.asyncio
async def test_the_cpu_pick_is_recorded_beside_the_model_and_answers_only_for_an_allowed_target(tmp_path, monkeypatch):
    monkeypatch.setattr(recaptcha, "_local", lambda page: {"cells": [2]})
    board, seen = Board("Select all images with buses", {1, 5}), []
    out = await recaptcha.solve(board, challenge.Pointer(board, random.Random(6)), _solver({"cells": [1, 5]}, seen),
                                "http://127.0.0.1:8471/practice", root=str(tmp_path))
    assert out["solved"] and out["local"] == 0 and len(seen) == 1 and _pressed(board) == [1, 5, "verify"]
    meta = json.loads(next(tmp_path.glob("live-*/meta.json")).read_text())
    assert meta["source"] == "llm" and meta["answer"] == {"cells": [1, 5]} and meta["local"] == {"cells": [2]}
    monkeypatch.setattr(recaptcha, "LOCAL", frozenset({"Bus"}))
    board, seen = Board("Select all images with buses", {2}), []
    out = await recaptcha.solve(board, challenge.Pointer(board, random.Random(7)), _solver({"cells": [9]}, seen),
                                record=False)
    assert out["solved"] and out["local"] == 1 and not seen and _pressed(board) == [2, "verify"]


def test_the_cpu_picks_only_when_both_towers_agree_on_every_tile(monkeypatch):
    monkeypatch.undo()
    from hutch.vision import embed

    classes = ["Bus", "Car", "Other"]
    eye = np.eye(3, dtype=np.float32)
    monkeypatch.setattr(recaptcha, "_probes", lambda: (classes, {t: (eye, np.zeros(3, np.float32)) for t in recaptcha.TOWERS}))
    monkeypatch.setattr(embed, "ready", lambda **_: True)
    picks = {"clip-b32": [0, 2, 2, 0, 2, 2, 2, 2, 1], "openclip-b32-laion2b": [0, 2, 2, 0, 2, 2, 2, 2, 1]}

    class Tower:
        def __init__(self, name):
            self.name = name

        def images(self, crops):
            return eye[picks[self.name]]

    monkeypatch.setattr(embed, "embedder", Tower)
    page = {"prompt": "Select all images with buses", "rows": 3, "cols": 3, "tiles": TILES,
            "image": Image.new("RGB", (400, 580))}
    assert recaptcha._local(page) == {"cells": [1, 4]}
    picks["openclip-b32-laion2b"][4] = 0
    assert recaptcha._local(page) is None
    picks["openclip-b32-laion2b"][4] = 2
    page["prompt"] = "Select all images with cars"
    assert recaptcha._local(page) == {"cells": [9]}
    page["prompt"] = "Select all images with taxis"
    assert recaptcha._local(page) is None


def test_the_shipped_probe_has_both_towers_over_the_same_classes():
    classes, probes = recaptcha._probes()
    assert set(recaptcha.TARGETS) | set(recaptcha.LOCAL) <= set(classes)
    for tower in recaptcha.TOWERS:
        w, b = probes[tower]
        assert w.shape == (512, len(classes)) and b.shape == (len(classes),)
