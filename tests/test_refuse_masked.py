import pytest

from hutch.session import _refuse_masked


def test_clean_values_pass():
    _refuse_masked("https://example.com/api/me", {"Accept": "application/json"}, None)
    _refuse_masked("console.log(document.title)")
    _refuse_masked(None, None, None)


@pytest.mark.parametrize("values", [
    ("https://example.com/[masked]",),
    ("https://example.com/api", {"Authorization": "Bearer [masked]"}, None),
    ("https://example.com/api", {}, "token=[masked]&x=1"),
    ("fetch('/x', {headers: {Authorization: '[masked]'}})",),
    ("https://example.com/api", {}, {"token": "[masked]"}),
])
def test_masked_marker_anywhere_is_refused(values):
    with pytest.raises(ValueError) as exc:
        _refuse_masked(*values)
    assert "[masked]" in str(exc.value)
    assert "{{name}}" in str(exc.value)
