"""Do not borrow an identifier from another record or match part of a number."""

import pytest

from hutch import reader, steps


def _controls(tree, text):
    page = reader.lines(tree)
    return [node.ref for node in reader.beside(tree, page, reader.match(page, "Save"), text)]


@pytest.mark.parametrize("role", ["row", "listitem"])
@pytest.mark.parametrize("contents", ["", '\n    - button "Save as" [ref=e8]'])
def test_a_missing_control_cannot_borrow_one_from_the_next_record(role, contents):
    tree = f"""- generic [ref=e1]:
  - {role} [ref=e2]:
    - text: R-12{contents}
  - {role} [ref=e3]:
    - text: R-27
    - button "Save" [ref=e4]"""
    assert _controls(tree, "R-12") == []
    assert _controls(tree, "R-27") == ["e4"]


@pytest.mark.parametrize("role", ["row", "listitem", "article"])
def test_nested_heading_stops_at_the_end_of_its_record(role):
    tree = f"""- heading "Orders" [level=1]
- {role} [ref=e1]:
  - heading "R-12" [level=2]
  - text: No actions
- {role} [ref=e2]:
  - text: R-27
  - button "Save" [ref=e3]"""
    assert _controls(tree, "R-12") == []
    assert _controls(tree, "R-27") == ["e3"]
    assert _controls(tree, "Orders") == ["e3"]


def test_heading_cannot_select_the_only_button_under_a_different_heading():
    tree = """- heading "Billing" [level=2]
- textbox "Address" [ref=e1]
- heading "Shipping" [level=2]
- button "Save" [ref=e2]"""
    assert _controls(tree, "Billing") == []
    assert _controls(tree, "Shipping") == ["e2"]


def test_match_in_a_heading_cannot_hide_an_ambiguous_record():
    tree = """- listitem [ref=e1]:
  - heading "R-12" [level=2]
  - button "Save" [ref=e2]
- listitem [ref=e3]:
  - text: R-12
  - button "Save" [ref=e4]"""
    assert _controls(tree, "R-12") == ["e2", "e4"]


@pytest.mark.parametrize("text, match", [
    ("Case R-120", "R-12"), ("Case 112", "12"), ("Case 120", "12"), ("Case １２３", "１２"),
    ("Case ١٢٣", "١٢"), ("Case 0012", "012"),
])
def test_numeric_qualifiers_cannot_match_part_of_a_longer_number(text, match):
    tree = f"""- listitem [ref=e1]:
  - text: {text}
  - button "Save" [ref=e2]"""
    assert _controls(tree, match) == []
    assert _controls(tree, text) == ["e2"]


@pytest.mark.parametrize("qualifier", ["R-12", "12", "Nord", "日本", "r-12", "Case R-12"])
def test_complete_numbers_and_partial_names_still_match(qualifier):
    tree = """- listitem [ref=e1]:
  - text: Nordlicht 日本語 (Case R-12)
  - button "Save" [ref=e2]"""
    assert _controls(tree, qualifier) == ["e2"]


@pytest.mark.parametrize("qualifier", ["", "   "])
def test_empty_scope_stops_the_whole_batch_before_input(qualifier):
    with pytest.raises(steps.StepError, match="in .*non-empty"):
        steps.parse(f'click "Start"\nclick "Save" in "{qualifier}"')
