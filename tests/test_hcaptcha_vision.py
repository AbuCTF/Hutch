import json

import pytest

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


def _picture(seed, flat=False):
    import io

    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")
    a = np.full((570, 520, 3), 255, np.uint8)
    if not flat:
        a[140:470, 10:510] = np.random.default_rng(seed).integers(0, 255, (330, 500, 3), np.uint8)
    out = io.BytesIO()
    Image.fromarray(a).save(out, "PNG")
    return out.getvalue()


def _page(root, i, session, family, answer, *, seed=None, outcome="pass", origin="live", flat=False):
    prompt = next(f["prompts"][0] for f in vision.families() if f["name"] == family)
    return corpus.write({"id": f"p{i}", "session": session, "step": i, "prompt": prompt, "family": family,
                         "type": "area", "canvas": [10, 10, 500, 460], "example": None, "tiles": None,
                         "answer": answer, "outcome": outcome, "origin": origin},
                        _picture(i if seed is None else seed, flat), str(root))


def test_corpus_round_trip(tmp_path):
    _page(tmp_path, 1, "s", "towers", {"points": [[1, 2]]})
    (page,) = corpus.pages(str(tmp_path))
    assert page["answer"] == {"points": [[1, 2]]} and page["dir"].endswith("p1") and page["hutch"]
    assert (tmp_path / "p1" / "view.png").read_bytes()[:8] == PNG[:8]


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
    bench.main(["--corpus", str(tmp_path), "--handlers", "oracle", "--labels", "any", "--history", str(history)])
    assert "| vial | 2 | 2 | 100% | 2/2 | 100% |" in capsys.readouterr().out
    row = json.loads(history.read_text())
    assert row["sessions_local"] == 2 and len(row["load5"]) == 2


def test_truth_prefers_gold_then_a_passed_answer():
    assert corpus.truth({"gold": {"cells": [1]}, "answer": {"cells": [2]}, "outcome": "unknown"}) == {"cells": [1]}
    assert corpus.truth({"answer": {"cells": [2]}, "outcome": "pass"}) == {"cells": [2]}
    assert corpus.truth({"answer": {"cells": [2]}, "outcome": "pass"}, weak=False) is None
    assert corpus.truth({"answer": {"cells": [2]}, "outcome": "unknown"}) is None
    assert corpus.truth({"answer": {}, "outcome": "pass"}) is None
    assert not corpus.correct({"points": [[1, 1]]}, {})


def test_wilson_lower_bound():
    assert round(bench.wilson(40, 40), 3) == 0.912 and bench.wilson(0, 0) is None


def test_splits_keep_sessions_and_repeated_pictures_together(tmp_path):
    for i in range(12):
        _page(tmp_path, i, f"s{i}", "towers", {"points": [[1, 2]]})
    _page(tmp_path, 20, "s0", "towers", {"points": [[1, 2]]})
    _page(tmp_path, 21, "r", "towers", {"points": [[1, 2]]}, seed=5)
    _page(tmp_path, 22, "z", "towers", {"points": [[1, 2]]}, flat=True)
    pages = list(corpus.pages(str(tmp_path)))
    where = corpus.splits(pages)
    assert where["p20"] == where["p0"] and where["p21"] == where["p5"]
    assert set(where.values()) == {"calib", "held"}
    assert corpus.dhash(next(p for p in pages if p["id"] == "p22")) is None
    tiled = {**next(p for p in pages if p["id"] == "p0"), "tiles": [[20, 150, 100, 100], [0, 0, 5, 5]]}
    assert corpus.puzzle(tiled) is None and corpus.puzzle({**tiled, "tiles": [[20, 150, 100, 100]]}) is not None


def test_puzzle_passes_over_a_view_that_had_not_drawn_to_a_frame_that_did(tmp_path):
    np = pytest.importorskip("numpy")
    import io

    from PIL import Image
    _page(tmp_path, 1, "s", "towers", {"points": [[1, 2]]})
    y, x = np.mgrid[0:570, 0:520]
    a = np.full((570, 520, 3), 255, np.uint8)
    a[10:118, 10:510] = (0, 130, 140)
    a[abs(np.hypot(x - 260, y - 300) - 25) < 3] = 128
    out = io.BytesIO()
    Image.fromarray(a).save(out, "PNG")
    (tmp_path / "p1" / "view.png").write_bytes(out.getvalue())
    (page,) = corpus.pages(str(tmp_path))
    assert corpus.puzzle(page) is None
    (tmp_path / "p1" / "frames").mkdir()
    (tmp_path / "p1" / "frames" / "00.png").write_bytes(_picture(1))
    assert corpus.puzzle(page) is not None


def test_bench_skips_blank_pages_and_filters(tmp_path, capsys):
    _page(tmp_path, 1, "a", "towers", {"points": [[1, 2]]})
    _page(tmp_path, 2, "b", "towers", {"points": [[1, 2]]}, flat=True)
    _page(tmp_path, 3, "c", "vial", {"drags": [[1, 2, 3, 4]]})
    bench.main(["--corpus", str(tmp_path), "--handlers", "oracle", "--families", "towers", "--labels", "any",
                "--history", ""])
    out = capsys.readouterr().out
    assert "| towers | 1 | 1 |" in out and "vial" not in out


def test_blank_reads_play_area_under_banner_not_full_canvas(monkeypatch):
    np = pytest.importorskip("numpy")
    from PIL import Image

    from hutch import hcaptcha
    rng = np.random.default_rng(0)
    a = np.full((300, 400, 3), 255, "uint8")
    a[:90] = rng.integers(0, 255, (90, 400, 3), dtype="uint8")
    page = {"tiles": None, "image": Image.fromarray(a), "canvas": [0, 0, 400, 300]}
    assert hcaptcha._work_box(page) == [0, 0, 400, 300]
    monkeypatch.setattr(hcaptcha, "_below_banner", lambda im, footer=85: [0, 120, im.width, 150])
    assert hcaptcha._blank(page) is True
    a[120:270] = rng.integers(0, 255, (150, 400, 3), dtype="uint8")
    assert hcaptcha._blank({"tiles": None, "image": Image.fromarray(a)}) is False


def test_llm_arm_sends_only_own_sitekey_pages(tmp_path, monkeypatch):
    _page(tmp_path, 1, "a", "towers", {"points": [[100, 200]]})
    _page(tmp_path, 2, "b", "towers", {"points": [[100, 200]]}, origin="gmxch")
    sent = []
    monkeypatch.setattr(bench, "_solver", lambda task: sent.append(task) or {"points": [[90, 190]]})
    result = bench.run(list(corpus.pages(str(tmp_path))), bench.HANDLERS["llm"])
    row = result["families"]["towers"]
    assert len(sent) == 1 and sent[0]["mode"] == "coordinates" and sent[0]["cropped"]
    assert sent[0]["url"] == "https://accounts.hcaptcha.com/demo?sitekey=cdf2245e-2014-4030-b622-7d0c8b70aade"
    assert (row["pages"], row["answered"], row["right"], row["llm"]) == (2, 1, 1, 1)


def test_frames_load_from_the_page_directory(tmp_path):
    path = _page(tmp_path, 1, "a", "bee-flower", {"points": [[1, 2]]})
    from PIL import Image

    from hutch.vision import skills
    import os
    os.makedirs(f"{path}/frames")
    for n in range(3):
        Image.new("RGB", (520, 570)).save(f"{path}/frames/{n:02d}.png")
    page = next(corpus.pages(str(tmp_path)))
    assert len(skills.frames(page)) == 3 and skills.frames({"frames": ["x"]}) == ["x"]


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


def _shifted(dx=(0, 0, 0), dy=(0, 0, 0), widths=(100, 100, 100)):
    np = pytest.importorskip("numpy")
    from PIL import Image
    a = np.full((360, 480, 3), 215, "uint8")
    for r in range(3):
        for c in range(3):
            x, y = 70 + c * 110 + dx[r], 10 + r * 110 + dy[c]
            a[y:y + 100, x:x + widths[r]] = (40 * r + 20, 60 * c + 30, 90)
    return Image.fromarray(a)


def test_bands_split_a_grid_whose_rows_or_columns_are_shifted():
    from hutch.vision import cv
    rows = _shifted(dx=(0, 12, 0))
    assert cv.grid(rows) is None
    got = cv.bands(rows)
    assert len(got) == 9 and got[0] == [70, 10, 100, 100] and got[3] == [82, 120, 100, 100]
    cols = _shifted(dy=(0, 12, 0))
    assert cv.bands(cols) is None
    got = cv.bands(cols, axis=1)
    assert len(got) == 9 and got[1] == [180, 22, 100, 100] and got[3] == [70, 120, 100, 100]


def test_bands_number_cells_row_major_whichever_axis_splits_first():
    from hutch.vision import cv
    board = _shifted()
    assert cv.bands(board, axis=1) == cv.bands(board) == cv.grid(board)


def test_bands_abstain_when_a_band_is_off_size():
    from hutch.vision import cv
    assert cv.bands(_shifted(dx=(0, 12, 0), widths=(100, 100, 70))) is None


def test_labels_falls_back_to_bands_only_for_a_family_with_a_cell_count(monkeypatch):
    pytest.importorskip("numpy")
    from PIL import Image, ImageDraw
    from hutch.vision import skills
    img = Image.new("RGB", (500, 470), (215, 215, 215))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 499, 105], fill=(0, 130, 140))
    for i in range(9):
        x, y = 85 + (i % 3) * 112 + (12 if i // 3 == 1 else 0), 140 + (i // 3) * 108
        d.rectangle([x, y, x + 100, y + 98], fill=(220, 30, 30) if i == 4 else (30, 30, 220))
    page = {"prompt": "Click on the red item", "type": "area", "canvas": [0, 0, 500, 470], "image": img}
    family = _labels_family(monkeypatch, {"a": _FakeEmbedder(), "b": _FakeEmbedder()})
    assert skills.cells(page, img) is None and skills.solve(page) is None
    family["cells"] = 9
    (x, y), = skills.solve(page)["points"]
    assert 209 <= x <= 309 and 248 <= y <= 346


class _FakeEmbedder:
    def images(self, crops):
        import numpy as np
        rows = [np.asarray(c, float).mean((0, 1)) for c in crops]
        return np.array([[1.0, 0.0] if r[0] > r[2] else [0.0, 1.0] for r in rows])

    def texts(self, texts):
        import numpy as np
        return np.array([[1.0, 0.0] if "red" in t else [0.0, 1.0] for t in texts])


def _red_tiles():
    import numpy as np
    from PIL import Image
    a = np.zeros((360, 360, 3), "uint8")
    tiles = [[c * 120, r * 120, 120, 120] for r in range(3) for c in range(3)]
    for i in range(9):
        x, y, _, _ = tiles[i]
        a[y:y + 120, x:x + 120] = (220, 20, 20) if i in (0, 4, 8) else (20, 20, 220)
    return {"prompt": "Select the red things", "tiles": tiles, "image": Image.fromarray(a)}


class _ColourBlind(_FakeEmbedder):
    def images(self, crops):
        import numpy as np
        return np.array([[0.0, 1.0]] * len(crops))


def _labels_family(monkeypatch, towers):
    from hutch.vision import embed, skills
    monkeypatch.setattr(embed, "embedder", lambda model="clip-b32": towers[model])
    monkeypatch.setattr(embed, "ready", lambda root=None, models=None: True)
    family = {"name": "t", "handler": "labels", "threshold": 0.5, "positive": ["a red thing"],
              "negative": ["a blue thing"], "cuts": {m: 0.0 for m in towers}}
    monkeypatch.setattr(skills.vision, "route", lambda prompt: family)
    return family


def test_labels_handler_picks_positive_tiles_and_gates(monkeypatch):
    pytest.importorskip("numpy")
    from hutch.vision import skills
    family = _labels_family(monkeypatch, {"a": _FakeEmbedder(), "b": _FakeEmbedder()})
    page = _red_tiles()
    got = skills.solve(page)
    assert got["cells"] == [1, 5, 9] and got["confidence"] == 1.0
    family["k"] = 2
    assert skills.solve(page) is None and skills.answer(page)["confidence"] == 0.0


def test_labels_family_with_a_cell_count_skips_a_grid_split_wrong(monkeypatch):
    pytest.importorskip("numpy")
    from hutch.vision import skills
    family = _labels_family(monkeypatch, {"a": _FakeEmbedder(), "b": _FakeEmbedder()})
    family["cells"] = 9
    assert skills.solve(_red_tiles())["cells"] == [1, 5, 9]
    assert skills.answer({**_red_tiles(), "tiles": _red_tiles()["tiles"][:6]}) is None


def test_labels_handler_abstains_when_towers_disagree(monkeypatch):
    pytest.importorskip("numpy")
    from hutch.vision import skills
    _labels_family(monkeypatch, {"a": _FakeEmbedder(), "b": _ColourBlind()})
    assert skills.solve(_red_tiles()) is None and skills.answer(_red_tiles())["confidence"] == 0.0


def test_trial_family_answers_only_in_trial_mode(monkeypatch):
    pytest.importorskip("numpy")
    from hutch.vision import skills
    family = _labels_family(monkeypatch, {"a": _FakeEmbedder(), "b": _FakeEmbedder()})
    family["trial"] = True
    monkeypatch.delenv("HUTCH_VISION_TRIAL", raising=False)
    assert skills.solve(_red_tiles()) is None
    for off in ("0", "false", ""):
        monkeypatch.setenv("HUTCH_VISION_TRIAL", off)
        assert skills.solve(_red_tiles()) is None
    monkeypatch.setenv("HUTCH_VISION_TRIAL", "1")
    assert skills.solve(_red_tiles())["cells"] == [1, 5, 9]
    monkeypatch.setattr(skills.vision, "route", lambda prompt: None)
    monkeypatch.setattr(skills, "open_prompt", lambda page: {"points": [[1, 2]], "confidence": 0.0})
    assert skills.solve(_red_tiles()) == {"points": [[1, 2]], "confidence": 0.0}
    for off in ("0", "false"):
        monkeypatch.setenv("HUTCH_VISION_TRIAL", off)
        assert skills.solve(_red_tiles()) is None


def test_pull_verifies_checksums(tmp_path, monkeypatch):
    import hashlib
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import embed
    src = tmp_path / "src"
    (src / "onnx").mkdir(parents=True)
    (src / "onnx" / "m.onnx").write_bytes(b"model")
    good = hashlib.sha256(b"model").hexdigest()
    spec = {"url": src.as_uri() + "/", "files": {"onnx/m.onnx": good}}
    monkeypatch.setattr(embed, "MODELS", {"m": spec, "unhosted": {"url": None, "files": {"x.onnx": good}}})
    (path,) = embed.pull(str(tmp_path / "models"))
    assert open(path, "rb").read() == b"model" and embed.ready(str(tmp_path / "models"), models=["m"])
    assert not embed.ready(str(tmp_path / "models"))
    spec["files"] = {"onnx/m.onnx": "0" * 64}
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
    assert vision.route("Tap the instruments you hit to play")["name"] == "instruments"
    assert vision.route("Click on things that shine when you push a button") is None
    assert vision.route("Click the flower the bee never lands on")["animated"]
    assert vision.route("Please drag the missing spiral piece to its matching gap")["threshold"] == 0.5
    cloth = vision.route("Tap the item that is made of cloth or fabric")
    assert cloth["name"] == "cloth" and not cloth.get("trial")
    coffee = vision.route("Click on the item found in a coffee shop")
    assert coffee["name"] == "coffee-shop" and not coffee.get("trial")


def _meadow(bee):
    from PIL import Image
    import numpy as np
    a = np.full((330, 500, 3), 130, "uint8")
    for x, y, c in ((60, 60, (230, 40, 150)), (300, 80, (240, 120, 20)), (200, 220, (220, 30, 30))):
        a[y:y + 50, x:x + 50] = c
    x, y = bee
    a[y:y + 12, x:x + 16] = (10, 10, 10)
    return Image.fromarray(a)


def _yard(t, loop=24):
    from PIL import Image
    import numpy as np
    a = np.full((400, 500, 3), (246, 245, 238), "uint8")
    for y in (60, 260):
        a[y:y + 62, 60:116] = (160, 110, 60)
    lanes = [((420, 120), (88, 291)), ((420, 300), (88, 291)), ((420, 120), (88, 291)), ((420, 300), (88, 91))]
    for n, ((sx, sy), (ex, ey)) in enumerate(lanes + [((420, 300), (88, 91))]):
        s = (t % loop - 3 * n) / 14
        if 0 <= s <= 1:
            x, y = round(sx + (ex - sx) * s), round(sy + (ey - sy) * s)
            a[y - 13:y + 13, x - 10:x + 10] = (240, 128, 32) if n == 4 else (240, 208, 176)
    return Image.fromarray(a)


def test_eggs_counts_where_each_egg_lands_not_where_it_was_thrown():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import skills
    page = {"frames": [_yard(t) for t in range(60)], "canvas": [0, 0, 500, 400],
            "prompt": "Click the basket that receives the most eggs"}
    got = skills.eggs(page, {})
    assert got and got["confidence"] >= 0.8 and 60 <= got["points"][0][0] <= 116 and 260 <= got["points"][0][1] <= 322
    assert skills.eggs({**page, "frames": page["frames"][:1] * 60}, {}) is None
    assert skills.eggs({**page, "frames": None}, {}) is None
    egg = vision.route("Count only eggs. Click the basket that gets the most")
    assert egg["name"] == "egg-basket" and not egg.get("trial") and egg["burst"] == [60, 0.02] and not egg["trail"]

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


def test_llm_arm_skips_unlabelled_pages(tmp_path, monkeypatch, capsys):
    _page(tmp_path, 1, "a", "towers", {"points": [[100, 200]]})
    _page(tmp_path, 2, "b", "towers", {"points": [[100, 200]]}, outcome="unknown")
    sent = []
    monkeypatch.setattr(bench, "_solver", lambda task: sent.append(task) or {"points": [[90, 190]]})
    bench.main(["--corpus", str(tmp_path), "--handlers", "llm", "--labels", "any", "--history", ""])
    assert len(sent) == 1 and "| towers | 1 | 1 | 100% | 1/1 |" in capsys.readouterr().out


def _pattern_canvas(empty=(2, 1)):
    import numpy as np
    from PIL import Image
    from hutch.vision import cv
    rng = np.random.default_rng(1)
    a = rng.normal(60, 3, (470, 500, 3)).clip(0, 255).astype("uint8")
    a[:108] = (0, 128, 128)
    colours = [(200, 60, 60), (60, 200, 60), (60, 60, 200), (200, 200, 60)]
    for k in range(5):
        a[150:440, 40 + 72 * k:42 + 72 * k] = 190
        a[150 + 72 * k:152 + 72 * k, 40:330] = 190
    for r in range(4):
        for c in range(4):
            if (r, c) != empty:
                x, y = 40 + 72 * c, 150 + 72 * r
                a[y + 10:y + 62, x + 10:x + 62] = colours[r]
                a[y + 28:y + 44, x + 28:x + 44] = 250
    for (py, colour) in ((124, colours[1]), (216, colours[2])):
        a[py + 20:py + 80, 402:458] = colour
        a[py + 38:py + 54, 422:438] = 250
        a[py:py + 20, 400:460] = cv.BADGE
        a[py + 6:py + 14, 420:448] = 245
    return Image.fromarray(a)


def test_lattice_finds_the_grid_lines_on_any_background():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import cv
    cells = cv.lattice(_pattern_canvas().crop((0, 0, 380, 470)), top=108)
    assert len(cells) == 16 and abs(cells[0][0] - 41) <= 2 and abs(cells[0][1] - 151) <= 2
    assert all(abs(w - 72) <= 2 and abs(h - 72) <= 2 for _, _, w, h in cells)
    assert cv.lattice(_canvas()) is None


def test_pattern_drops_the_piece_that_matches_its_row_on_the_empty_cell():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import skills
    page = {"image": _pattern_canvas(), "canvas": [0, 0, 500, 470],
            "prompt": "Place the correct animal icon that fits the grid pattern"}
    got = skills.pattern(page, vision.route(page["prompt"]))
    (x0, y0, x1, y1), = got["drags"]
    assert abs(x0 - 430) <= 2 and abs(y0 - 264) <= 2 and abs(x1 - 149) <= 3 and abs(y1 - 331) <= 3
    assert got["confidence"] > 0.3
    page["image"] = _pattern_canvas(empty=None)
    assert skills.pattern(page, vision.route(page["prompt"])) is None


def _spiral_canvas():
    import numpy as np
    from PIL import Image, ImageDraw
    from hutch.vision import cv
    rng = np.random.default_rng(2)
    img = Image.fromarray(rng.normal(30, 3, (470, 500, 3)).clip(0, 255).astype("uint8"))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 500, 107], fill=(0, 128, 128))
    d.rectangle([380, 108, 500, 470], fill=(45, 45, 50))
    for (cx, cy), colour in zip(((100, 190), (260, 230), (130, 360)), ((240, 150, 200), (140, 230, 240), (240, 230, 120))):
        for r in (12, 24, 36, 46):
            d.arc([cx - r, cy - r, cx + r, cy + r], 0, 300, fill=colour, width=5)
    d.rectangle([394, 242, 466, 312], fill=(150, 150, 155))
    d.arc([405, 252, 455, 302], 200, 40, fill=(140, 230, 240), width=6)
    d.rectangle([400, 220, 460, 240], fill=cv.BADGE)
    d.rectangle([420, 226, 448, 234], fill=(245, 245, 245))
    return img


def test_shapes_find_each_stroke_drawing():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import cv
    found = cv.shapes(_spiral_canvas().crop((8, 120, 360, 462)))
    assert len(found) == 3 and all(80 <= w <= 110 and 80 <= h <= 110 for _, _, w, h in found)


def test_spiral_drops_the_piece_on_the_spiral_drawn_in_its_style():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import skills
    page = {"image": _spiral_canvas(), "canvas": [0, 0, 500, 470],
            "prompt": "Please drag the missing spiral piece to its matching gap"}
    got = skills.spiral(page, vision.route(page["prompt"]))
    (x0, y0, x1, y1), = got["drags"]
    assert abs(x0 - 430) <= 4 and abs(x1 - 260) <= 8 and abs(y1 - 230) <= 8
    assert got["confidence"] > 0.3


def _photo_canvas(example=(220, 30, 30)):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (500, 470), (180, 180, 190))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 499, 105], fill=(0, 130, 140))

    def photo(x, y, colour, size=90):
        for i in range(0, size, 10):
            for j in range(0, size, 10):
                d.rectangle([x + i, y + j, x + i + 9, y + j + 9], fill=colour if (i + j) // 10 % 2 else (255, 255, 255))

    photo(400, 12, example, 80)
    for (x, y), colour in zip([(40, 150), (220, 150), (380, 320), (60, 330)],
                              [(30, 30, 220), (30, 30, 220), (220, 30, 30), (30, 30, 220)]):
        photo(x, y, colour)
    return img


def _spot_family(monkeypatch, towers):
    from hutch.vision import embed, skills
    monkeypatch.setattr(embed, "embedder", lambda model="clip-b32": towers[model])
    monkeypatch.setattr(embed, "ready", lambda root=None, models=None: True)
    bank = {"positive": ["a red thing"], "negative": ["a blue thing"]}
    family = {"name": "t", "type": "area", "handler": "spot", "threshold": 0.5, **bank, "reference": bank,
              "cuts": {m: 0.0 for m in towers}}
    monkeypatch.setattr(skills.vision, "route", lambda prompt: family)
    return family


def test_spread_peaks_are_the_pasted_photos_and_pull_moves_into_one():
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import cv
    spread = cv.spread(_photo_canvas().crop((0, 120, 500, 470)))
    found = cv.peaks(spread, n=4)
    for x, y in [(470, 200), (475, 290), (380, 250)]:
        px, py = cv.pull(spread, x, y)
        assert 390 <= px <= 460 and 210 <= py <= 280
    centres = [(85, 195), (265, 195), (425, 365), (105, 375)]
    assert all(any(abs(x - cx) < 15 and abs(y + 120 - cy) < 15 for x, y in found) for cx, cy in centres)


def test_spot_clicks_the_photo_that_reads_as_the_target(monkeypatch):
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import skills
    _spot_family(monkeypatch, {"a": _FakeEmbedder(), "b": _FakeEmbedder()})
    got = skills.solve({"prompt": "p", "canvas": [0, 0, 500, 470], "image": _photo_canvas()})
    (x, y), = got["points"]
    assert 380 <= x <= 470 and 320 <= y <= 410 and got["confidence"] == 1.0


def test_spot_abstains_on_another_example_or_a_doubting_tower(monkeypatch):
    import pytest
    pytest.importorskip("numpy")
    from hutch.vision import skills
    _spot_family(monkeypatch, {"a": _FakeEmbedder(), "b": _FakeEmbedder()})
    assert skills.answer({"prompt": "p", "canvas": [0, 0, 500, 470], "image": _photo_canvas((30, 30, 220))}) is None
    _spot_family(monkeypatch, {"a": _FakeEmbedder(), "b": _ColourBlind()})
    assert skills.answer({"prompt": "p", "canvas": [0, 0, 500, 470], "image": _photo_canvas()}) is None


def test_trail_rings_the_bee_even_when_a_bigger_mover_shares_its_frame():
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import cv

    def scene(bee, ripple):
        a = np.full((330, 480, 3), 120, "uint8")
        a[200:250, 300:350] = (240, 40, 40)
        if ripple:
            a[20:120, 20:160] = (200, 230, 230)
        if bee:
            a[bee[1]:bee[1] + 14, bee[0]:bee[0] + 18] = (250, 200, 0)
        return Image.fromarray(a)

    frames = [scene(None, False)] * 5 + [scene((310, 210), True), scene(None, True), scene(None, False)]
    _, seen = cv.trail(frames)
    assert any(abs(x - 319) < 30 and abs(y - 217) < 30 for x, y in seen)


def _grid_canvas(red):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (500, 470), (215, 215, 215))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 499, 105], fill=(0, 130, 140))
    for i in range(9):
        x, y = 85 + (i % 3) * 112, 140 + (i // 3) * 108
        d.rectangle([x, y, x + 100, y + 98], fill=(220, 30, 30) if i == red else (30, 30, 220))
    return img


def test_open_prompt_clicks_the_tile_both_towers_read_as_the_prompt(monkeypatch):
    pytest.importorskip("numpy")
    from hutch.vision import embed, skills
    monkeypatch.setenv("HUTCH_VISION_TRIAL", "1")
    monkeypatch.setattr(embed, "ready", lambda root=None, models=None: True)
    monkeypatch.setattr(skills.vision, "route", lambda prompt: None)
    page = {"prompt": "Click on the red item", "type": "area", "canvas": [0, 0, 500, 470], "image": _grid_canvas(4)}
    towers = {"openclip-b32-laion2b": _FakeEmbedder(), "clip-b32": _FakeEmbedder()}
    monkeypatch.setattr(embed, "embedder", lambda model="clip-b32": towers[model])
    (x, y), = skills.solve(page)["points"]
    assert 197 <= x <= 297 and 248 <= y <= 346
    assert skills.solve({**page, "type": "binary"}) is None
    towers["clip-b32"] = _ColourBlind()
    assert skills.solve(page) is None
    monkeypatch.delenv("HUTCH_VISION_TRIAL")
    towers["clip-b32"] = _FakeEmbedder()
    assert skills.solve(page) is None


def test_kinds_picks_tiles_of_the_examples_kind_and_gates(monkeypatch):
    pytest.importorskip("numpy")
    from hutch.vision import embed, skills
    towers = {"a": _FakeEmbedder(), "b": _FakeEmbedder()}
    monkeypatch.setattr(embed, "embedder", lambda model="clip-b32": towers[model])
    monkeypatch.setattr(embed, "ready", lambda root=None, models=None: True)
    family = {"name": "t", "handler": "kinds", "threshold": 0.5, "cuts": {"a": 0.6, "b": 0.6},
              "kinds": {"red": ["a red thing"], "blue": ["a blue thing", "a blue shape"]}}
    monkeypatch.setattr(skills.vision, "route", lambda prompt: family)
    page = {**_red_tiles(), "example": [0, 0, 120, 120]}
    assert skills.solve(page) == {"cells": [1, 5, 9], "confidence": 1.0}
    assert skills.solve({**page, "example": [120, 0, 120, 120]})["cells"] == [2, 3, 4, 6, 7, 8]
    towers["b"] = _ColourBlind()
    assert skills.solve(page) is None


def test_shapes_keep_a_faint_thin_spiral():
    pytest.importorskip("numpy")
    from PIL import Image, ImageDraw
    from hutch.vision import cv
    img = Image.new("RGB", (240, 240), (18, 18, 28))
    d = ImageDraw.Draw(img)
    for r in (14, 26, 38, 50):
        d.arc([120 - r, 120 - r, 120 + r, 120 + r], 30, 330, fill=(125, 125, 130), width=2)
    assert len(cv.shapes(img)) == 1


def test_glyphs_find_hatched_letters_and_part_two_that_touch():
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import cv
    y, x = np.mgrid[0:300, 0:420]
    a = np.where(y % 6 < 3, 90.0, 170.0)
    for cx in (100, 174, 340):
        letter = (abs(x - cx) < 36) & (abs(y - 150) < 40)
        a[letter] = np.where((x + y)[letter] % 8 < 4, 125, 145)
    img = Image.fromarray(np.stack([a] * 3, -1).astype("uint8"))
    centres = sorted(round(bx + bw / 2) for bx, by, bw, bh in cv.glyphs(img))
    assert len(centres) == 3 and all(abs(c - t) <= 8 for c, t in zip(centres, (100, 174, 340)))
    assert len(cv.glyphs(img, split=1.0)) == 1


def test_hatch_draws_a_faint_hatched_letter_bright_on_a_dark_backdrop():
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import cv
    y, x = np.mgrid[0:200, 0:300]
    a = np.where(y % 6 < 3, 90.0, 170.0)
    letter = (abs(x - 150) < 36) & (abs(y - 100) < 40)
    a[letter] = np.where((x + y)[letter] % 8 < 4, 125, 145)
    m = np.asarray(cv.hatch(Image.fromarray(np.stack([a] * 3, -1).astype("uint8"))))
    assert m.shape == (200, 300)
    assert m[85:115, 125:175].min() > 120 and m[20:50, 20:80].max() < 30


class _Reader:
    def __init__(self, letters):
        self.letters = letters

    def images(self, crops):
        np = pytest.importorskip("numpy")
        return np.eye(26)[[ord(c) - 65 for c in self.letters[:len(crops)]]]

    def texts(self, texts):
        np = pytest.importorskip("numpy")
        return np.eye(26)[:len(texts)]


def test_letter_pick_answers_only_when_both_towers_agree_and_never_alone(monkeypatch):
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import cv, embed, skills
    y, x = np.mgrid[0:470, 0:500]
    a = np.where(y % 6 < 3, 90.0, 170.0)
    a[:, 360:] = 150
    for cx in (100, 250):
        letter = (abs(x - cx) < 30) & (abs(y - 300) < 30)
        a[letter] = np.where((x + y)[letter] % 8 < 4, 125, 145)
    a[170:220, 405:435] = 30
    page = {"prompt": "Drag the letter to the place where it fits", "type": "drag", "canvas": [0, 0, 500, 470],
            "image": Image.fromarray(np.stack([a] * 3, -1).astype("uint8"))}
    monkeypatch.setattr(cv, "header", lambda img: ([0, 0, 500, 90], None))
    monkeypatch.setattr(cv, "badges", lambda img: [[390, 122, 60, 20]])
    monkeypatch.setattr(cv, "glyphs", lambda board: [[58, 150, 60, 60], [208, 150, 60, 60]])
    monkeypatch.setattr(embed, "ready", lambda root=None, models=None: True)
    monkeypatch.setenv("HUTCH_VISION_TRIAL", "1")
    towers = {"openclip-b32-laion2b": _Reader("CCCA"), "clip-b32": _Reader("CCCA")}
    monkeypatch.setattr(embed, "embedder", lambda model="clip-b32": towers[model])
    assert skills.answer(page) == {"drags": [[420, 179, 100, 300]], "confidence": 0.0}
    assert skills.solve(page) is None
    towers["clip-b32"] = _Reader("CCAC")
    assert skills.answer(page) is None


def _letter_page(monkeypatch):
    np = pytest.importorskip("numpy")
    from PIL import Image
    from hutch.vision import cv
    y, x = np.mgrid[0:470, 0:500]
    a = np.where(y % 6 < 3, 90.0, 170.0)
    a[:, 360:] = 150
    for cx in (100, 250):
        letter = (abs(x - cx) < 30) & (abs(y - 300) < 30)
        a[letter] = np.where((x + y)[letter] % 8 < 4, 125, 145)
    monkeypatch.setattr(cv, "header", lambda img: ([0, 0, 500, 90], None))
    monkeypatch.setattr(cv, "badges", lambda img: [[390, 122, 60, 20]])
    monkeypatch.setattr(cv, "glyphs", lambda board: [[58, 150, 60, 60], [208, 150, 60, 60], [370, 40, 60, 60]])
    return {"prompt": "Drag the letter to the place where it fits", "type": "drag", "canvas": [0, 0, 500, 470],
            "image": Image.fromarray(np.stack([a] * 3, -1).astype("uint8"))}


def test_anchors_letter_the_piece_and_number_each_glyph_off_the_pill(monkeypatch):
    from hutch.vision import skills
    page = _letter_page(monkeypatch)
    img, pieces, targets = skills.anchors(page)
    assert img.size == (500, 470) and pieces == {"A": [420.0, 179.0]}
    assert targets == {"1": [100.0, 300.0], "2": [250.0, 300.0]}
    assert img.getpixel((71, 285)) == (220, 30, 30) and img.getpixel((385, 158)) == (30, 90, 230)


def test_hatch_board_shows_the_hatched_letters_with_the_numbered_targets_only(monkeypatch):
    from hutch.vision import skills
    page = _letter_page(monkeypatch)
    board = skills.hatch_board(page)
    assert board.size == (500, 470) and board.getpixel((71, 285)) == (220, 30, 30)
    assert min(board.getpixel((100, 305))) > 120 and max(board.getpixel((40, 420))) < 30
    assert board.getpixel((385, 158)) != (30, 90, 230)
    assert skills.hatch_board({**page, "prompt": "Please drag the missing spiral piece to its matching gap"}) is None


def test_anchors_letter_the_piece_and_number_each_spiral():
    pytest.importorskip("numpy")
    from hutch.vision import skills
    page = {"image": _spiral_canvas(), "canvas": [0, 0, 500, 470],
            "prompt": "Please drag the missing spiral piece to its matching gap"}
    img, pieces, targets = skills.anchors(page)
    assert img.size == (500, 470) and list(pieces) == ["A"] and list(targets) == ["1", "2", "3"]
    assert abs(pieces["A"][0] - 430) <= 4
    assert any(abs(x - 260) <= 8 and abs(y - 230) <= 8 for x, y in targets.values())
    x, y = targets["1"]
    assert img.getpixel((int(x), int(y))) == page["image"].convert("RGB").getpixel((int(x), int(y)))
    assert skills.anchors({**page, "prompt": "Select the red things"}) is None
