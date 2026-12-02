import json

from hutch import vision
from hutch.vision import bench, corpus

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def test_route_exact_fuzzy_and_unknown():
    assert vision.route("Please drag the screw to the empty joint")["name"] == "screw"
    assert vision.route("Drag the screws to an empty joint")["name"] == "screw"
    assert vision.route("Click on the TWO letters that are part of this group: QXQRX")["name"] == "letters"
    assert vision.route("Select vehicles that could be towed by this one")["name"] == "vehicles"
    assert vision.route("Pick the cat wearing a hat") is None


def test_count_reads_number_words_not_one():
    assert vision.count("Select the TWO towers with missing blocks") == 2
    assert vision.count("Select vehicles that could be moved by this one") is None
    assert vision.count("Find the object turning against the group", {"k": 1}) == 1


def test_families_are_well_formed():
    names = [f["name"] for f in vision.families()]
    assert len(names) == len(set(names))
    for fam in vision.families():
        assert fam["type"] in ("binary", "area", "drag") and fam["prompts"] and fam["handler"]


def test_correct_points_cells_drags():
    gold = {"points": [[100, 100], [300, 200]]}
    assert corpus.correct({"points": [[310, 205], [95, 110]]}, gold)
    assert not corpus.correct({"points": [[100, 100]]}, gold)
    assert not corpus.correct({"points": [[100, 100], [400, 200]]}, gold)
    assert corpus.correct({"cells": [9, 1]}, {"cells": [1, 9]})
    assert not corpus.correct({"cells": [1]}, {"cells": [1, 9]})
    drag = {"drags": [[400, 300, 200, 150]]}
    assert corpus.correct({"drags": [[420, 310, 210, 155]]}, drag)
    assert not corpus.correct({"drags": [[420, 310, 230, 150]]}, drag)
    assert not corpus.correct(None, drag)


def _page(root, i, session, family, answer):
    corpus.write({"id": f"p{i}", "session": session, "step": i, "prompt": "x", "family": family,
                  "type": "area", "answer": answer, "outcome": "pass"}, PNG, str(root))


def test_corpus_round_trip(tmp_path):
    _page(tmp_path, 1, "s", "towers", {"points": [[1, 2]]})
    (page,) = corpus.pages(str(tmp_path))
    assert page["answer"] == {"points": [[1, 2]]} and page["dir"].endswith("p1") and page["hutch"]
    assert (tmp_path / "p1" / "view.png").read_bytes() == PNG


def test_bench_oracle_and_stub(tmp_path, capsys):
    _page(tmp_path, 1, "a", "towers", {"points": [[1, 2]]})
    _page(tmp_path, 2, "a", "vial", {"drags": [[1, 2, 3, 4]]})
    _page(tmp_path, 3, "b", "vial", {"drags": [[5, 6, 7, 8]]})
    pages = list(corpus.pages(str(tmp_path)))
    oracle = bench.run(pages, bench.HANDLERS["oracle"])
    assert oracle["families"]["vial"] == {**oracle["families"]["vial"], "pages": 2, "precision": 1.0}
    assert (oracle["sessions"], oracle["sessions_local"]) == (2, 2)
    stub = bench.run(pages, bench.HANDLERS["stub"])
    assert stub["families"]["towers"]["coverage"] == 0 and stub["sessions_local"] == 0
    history = tmp_path / "h.jsonl"
    bench.main(["--corpus", str(tmp_path), "--handlers", "oracle", "--history", str(history)])
    assert "| vial | 2 | 100% | 100% |" in capsys.readouterr().out
    assert json.loads(history.read_text())["sessions_local"] == 2


def _canvas():
    import numpy as np
    from PIL import Image
    rng = np.random.default_rng(0)
    a = (rng.normal(200, 4, (320, 480, 3))).clip(0, 255).astype("uint8")
    a[40:100, 50:120] = (200, 40, 40)
    a[180:260, 300:360] = (30, 30, 160)
    return Image.fromarray(a)


def test_proposals_find_objects_on_a_noisy_background():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import cv
    boxes = cv.proposals(_canvas())
    assert len(boxes) == 2
    big, small = boxes
    assert abs(big[0] - 300) <= 8 and abs(big[1] - 180) <= 8 and abs(big[2] - 60) <= 12
    assert abs(small[0] - 50) <= 8 and abs(small[1] - 40) <= 8


def test_grid_splits_a_photo_grid_on_flat_gutters():
    import pytest
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import cv
    a = np.full((330, 480, 3), 215, "uint8")
    for r in range(3):
        for c in range(3):
            a[10 + r * 110:110 + r * 110, 70 + c * 110:170 + c * 110] = (40 * r + 20, 60 * c + 30, 90)
    cells = cv.grid(Image.fromarray(a))
    assert len(cells) == 9 and cells[0] == [70, 10, 100, 100] and cells[8] == [290, 230, 100, 100]
    assert cv.grid(_canvas()) is None


class _FakeEmbedder:
    def images(self, crops):
        import numpy as np
        rows = [np.asarray(c, float).mean((0, 1)) for c in crops]
        return np.array([[1.0, 0.0] if r[0] > r[2] else [0.0, 1.0] for r in rows])

    def texts(self, texts):
        import numpy as np
        return np.array([[1.0, 0.0] if "red" in t else [0.0, 1.0] for t in texts])


def test_labels_handler_picks_positive_tiles_and_gates(monkeypatch):
    import pytest
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import embed, skills
    monkeypatch.setattr(embed, "embedder", lambda: _FakeEmbedder())
    monkeypatch.setattr(embed, "ready", lambda root=None: True)
    a = np.zeros((360, 360, 3), "uint8")
    tiles = [[c * 120, r * 120, 120, 120] for r in range(3) for c in range(3)]
    for i in (0, 4, 8):
        x, y, _, _ = tiles[i]
        a[y:y + 120, x:x + 120] = (220, 20, 20)
    for i in (1, 2, 3, 5, 6, 7):
        x, y, _, _ = tiles[i]
        a[y:y + 120, x:x + 120] = (20, 20, 220)
    family = {"name": "t", "handler": "labels", "threshold": 0.5, "positive": ["a red thing"], "negative": ["a blue thing"]}
    monkeypatch.setattr(skills.vision, "route", lambda prompt: family)
    page = {"prompt": "Select the red things", "tiles": tiles, "image": Image.fromarray(a)}
    got = skills.solve(page)
    assert got["cells"] == [1, 5, 9] and got["confidence"] > 0.9
    family["k"] = 2
    assert skills.solve(page) is None and skills.answer(page)["confidence"] == 0.0


def test_pull_verifies_checksums(tmp_path, monkeypatch):
    import hashlib
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import embed
    src = tmp_path / "src"
    (src / "onnx").mkdir(parents=True)
    (src / "onnx" / "m.onnx").write_bytes(b"model")
    good = hashlib.sha256(b"model").hexdigest()
    monkeypatch.setitem(embed.MODEL, "url", src.as_uri() + "/")
    monkeypatch.setitem(embed.MODEL, "files", {"onnx/m.onnx": good})
    (path,) = embed.pull(str(tmp_path / "models"))
    assert open(path, "rb").read() == b"model" and embed.ready(str(tmp_path / "models"))
    monkeypatch.setitem(embed.MODEL, "files", {"onnx/m.onnx": "0" * 64})
    with pytest.raises(RuntimeError):
        embed.pull(str(tmp_path / "models"))


def test_badges_find_move_pills_even_beside_a_dark_rail():
    import pytest
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import cv
    a = np.full((470, 500, 3), 120, "uint8")
    a[140:460, 380:490] = (50, 50, 56)
    for (x, y), colour in zip(((40, 210), (410, 350)), cv.BADGES):
        a[y:y + 20, x:x + 60] = colour
        a[y + 6:y + 14, x + 20:x + 48] = 245
    assert cv.badges(Image.fromarray(a)) == [[40, 210, 60, 20], [410, 350, 60, 20]]


def test_gold_boxes_and_labels(tmp_path):
    gold = {"boxes": [[40, 40, 100, 80], [300, 200, 50, 50]]}
    assert corpus.correct({"points": [[320, 220], [60, 100]]}, gold)
    assert not corpus.correct({"points": [[320, 220], [60, 130]]}, gold)
    assert not corpus.correct({"points": [[60, 100]]}, gold)
    path = corpus.write({"id": "p1", "prompt": "x", "answer": {"points": [[1, 1]]}}, b"png", str(tmp_path))
    corpus.label(path, gold)
    page = next(corpus.pages(str(tmp_path)))
    assert page["gold"] == gold and page["answer"] == {"points": [[1, 1]]}
    assert bench.run([page], bench.HANDLERS["oracle"])["sessions_local"] == 1


def test_live_prompt_variants_route_to_their_family():
    assert vision.route("Find the vehicle with the same number of wheels as the example")["name"] == "wheels"
    assert vision.route("Find everything you take camping")["name"] == "camping"
    assert vision.route("Please drag the square to the loop that is closed")["name"] == "loop-square"
    assert vision.route("Click the flower the bee never lands on")["animated"]


def _meadow(bee):
    from PIL import Image
    import numpy as np
    a = np.full((330, 500, 3), 130, "uint8")
    for x, y, c in ((60, 60, (230, 40, 150)), (300, 80, (240, 120, 20)), (200, 220, (220, 30, 30))):
        a[y:y + 50, x:x + 50] = c
    x, y = bee
    a[y:y + 12, x:x + 16] = (10, 10, 10)
    return Image.fromarray(a)


def test_untouched_flower_is_the_one_the_bee_never_visits():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import skills
    frames = [_meadow(b) for b in [(70, 70), (200, 140), (310, 90), (74, 72), (312, 92), (200, 140)]]
    page = {"frames": frames, "canvas": [0, 0, 500, 330], "prompt": "Click the flower the bee never lands on"}
    got = skills.untouched(page, {})
    assert got and 190 <= got["points"][0][0] <= 260 and 220 <= got["points"][0][1] <= 270
    frames = [_meadow(b) for b in [(70, 70), (310, 90), (210, 230), (74, 72)]]
    assert skills.untouched({**page, "frames": frames}, {}) is None
    assert skills.untouched({**page, "frames": None}, {}) is None
