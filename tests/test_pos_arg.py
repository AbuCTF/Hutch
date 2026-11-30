from hutch.cli import _arg, _pos_arg


def test_positional_digits_stay_strings():
    # a postcode, OTP or PIN typed as a bare argument must reach the page as a string, with leading zeros
    assert _pos_arg("53840") == "53840"
    assert _pos_arg("007") == "007"
    assert _pos_arg("0") == "0"
    assert _pos_arg("+49123") == "+49123"


def test_positional_true_false_null_are_json():
    assert _pos_arg("true") is True
    assert _pos_arg("false") is False
    assert _pos_arg("null") is None


def test_positional_other_text_is_unchanged():
    assert _pos_arg("hello") == "hello"
    assert _pos_arg("#zip") == "#zip"


def test_named_options_still_coerce_numbers():
    # name=value options keep numeric coercion (e.g. timeout=5000)
    assert _arg("5000") == 5000
    assert _arg("true") is True
    assert _arg("1.5") == 1.5
