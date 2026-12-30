"""The short page text agents read: what it keeps, what it leaves out, and how a name finds its element."""

from hutch import reader

_PAGE = """\
- generic [active] [ref=e1]:
  - heading "Invoices" [level=1] [ref=e2]
  - generic [ref=e3]:
    - text: Search
    - textbox "Search" [ref=e4]: Nord
  - combobox "State" [ref=e5]:
    - option "Any"
    - option "Open" [selected]
  - table [ref=e6]:
    - rowgroup [ref=e7]:
      - row "1 Nordlicht Approve" [ref=e8]:
        - cell "1" [ref=e9]
        - cell "Nordlicht" [ref=e10]
        - cell "Approve" [ref=e11]:
          - button "Approve" [ref=e12] [cursor=pointer]
  - checkbox "Paid" [checked] [ref=e13]
  - 'button "Delete: all" [ref=e14] [cursor=pointer]'
  - dialog "Cookies" [ref=e15]:
    - paragraph [ref=e16]: We use cookies.
    - button "Reject all" [ref=e17]
"""


def _texts(snapshot):
    return [line.text for line in reader.lines(snapshot)]


def test_a_page_reads_as_a_person_would_read_it():
    assert _texts(_PAGE) == [
        "## Invoices",
        'e4 textbox "Search" = "Nord"',
        'e5 combobox "State" = "Open" (Any | Open)',
        '1 | Nordlicht | e12 button "Approve"',
        'e13 checkbox "Paid" [checked]',
        'e14 button "Delete: all"',
        'e15 dialog "Cookies":',
        "  We use cookies.",
        '  e17 button "Reject all"',
    ]


def _rows(n, state="Open"):
    return "\n".join(["- table [ref=e1]:"] + [
        f'  - row "r{i}" [ref=e{i}0]:\n    - cell "INV-{i:04}" [ref=e{i}1]\n    - cell "{state}" [ref=e{i}2]'
        for i in range(1, n + 1)])


def test_a_long_list_loses_its_middle_and_says_which_lines():
    page = reader.lines(_rows(600))
    text = reader.shorten(page)
    assert "INV-0001" in text and "INV-0600" in text and "INV-0300" not in text
    assert "… lines 9-598 of 600 not shown" in text
    assert reader.between(page, 300, 301) == "INV-0300 | Open\nINV-0301 | Open"


def test_shorten_stays_near_its_limit_on_a_page_without_lists():
    page = [reader.Line(f"{'word ' * 20}{i}", role=str(i)) for i in range(500)]
    assert len(reader.shorten(page, 5_000)) < 5_300
    assert len(reader.shorten([reader.Line("x" * 50_000)], 5_000)) < 5_300


def test_find_gives_the_line_and_its_place():
    text, count = reader.find(reader.lines(_PAGE), "nordLICHT")
    assert count == 1 and text == 'in "Invoices":\n1 | Nordlicht | e12 button "Approve"'
    assert reader.find(reader.lines(_PAGE), "nowhere") == ("", 0)


def test_changes_show_new_changed_and_gone():
    after = _PAGE.replace('[checked] [ref=e13]', '[ref=e13]').replace(_PAGE[_PAGE.index('  - dialog'):], "  - text: Saved\n")
    got = [line.text for line in reader.changes(reader.lines(_PAGE), reader.lines(after))]
    assert '~ e13 checkbox "Paid"' in got and "+ Saved" in got and '- e15 dialog "Cookies":' in got
    assert reader.changes(reader.lines(_PAGE), reader.lines(_PAGE)) == []


def _match(snapshot, name, role=None):
    return [n.ref for n in reader.match(reader.lines(snapshot), name, role)]


def test_a_name_means_the_exact_one_before_one_that_only_holds_it():
    page = '- button "Save as" [ref=e1]\n- button "Save" [ref=e2]\n- button "save" [ref=e3]\n- link "Save" [ref=e4]'
    assert _match(page, "Save") == ["e2", "e4"]
    assert _match(page, "Save", "link") == ["e4"]
    assert _match(page, "SAVE as") == ["e1"]
    assert _match(page, "Sav") == ["e1", "e2", "e3", "e4"]


def test_an_option_is_meant_and_not_the_list_named_after_it():
    page = '- listbox "Zurich" [ref=e5]:\n  - option "Zurich" [ref=e6]'
    assert _match(page, "Zurich") == ["e6"]


def test_long_find_shows_original_match_after_unicode_expansion_and_escaped_quotes():
    quoted = r'order \"東京\"'
    for prefix in ("ß" * 900, "İ" * 900, r'\"' * 900):
        page = [reader.Line(prefix + quoted + "📦" * 950)]
        excerpt, count = reader.find(page, 'Order "東京"')
        assert count == 1 and quoted in excerpt and len(excerpt) <= 502
        excerpt, count = reader.find(page, "ORDER")
        assert count == 1 and quoted in excerpt


def test_presence_stops_at_first_match_without_formatting_or_consuming_more():
    def page():
        yield reader.Line(r'Join \"東京\"')
        raise AssertionError("a presence check read past a match")

    assert reader.contains(page(), 'join "東京"')
    assert not reader.contains([reader.Line("Open")], "Closed")


def test_grouped_pages_budget_includes_gap_labels():
    import re

    page = [reader.Line(f"Row {i} in section {i // 20}", path=(str(i // 20),), role="row")
            for i in range(2000)]
    for numbered in (True, False):
        text = reader.shorten(page, numbered=numbered)
        assert len(text) <= reader.FULL
        assert text.startswith("Row 0 ") and text.endswith(page[-1].text)
        at = 0
        for line in text.splitlines():
            if line.startswith("…"):
                if numbered:
                    match = re.fullmatch(r"… lines (\d+)-(\d+) of 2000 not shown", line)
                    assert int(match[1]) == at + 1
                    at = int(match[2])
                else:
                    at += int(line.split()[1])
            else:
                assert line == page[at].text
                at += 1
        assert at == len(page)
