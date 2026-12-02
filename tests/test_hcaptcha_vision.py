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
