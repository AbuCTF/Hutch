from hutch.selftest import _os, native_verdict

_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/158.0.0.0 Safari/537.36")
_NATIVE = {
    "webdriver": False,
    "userAgent": _UA,
    "platform": "Linux x86_64",
    "uaData": {"platform": "Linux", "major": 158, "brands": ["Chromium;158"]},
    "gpu": {"renderer": "ANGLE (Intel, Mesa Intel(R) HD Graphics 620 (KBL GT2), OpenGL ES 3.2)"},
    "timezone": "Asia/Kolkata",
}


def test_host_native_linux_passes():
    v = native_verdict(_NATIVE)
    assert v["native"] is True and v["reasons"] == []


def test_webdriver_true_fails():
    assert native_verdict({**_NATIVE, "webdriver": True})["native"] is False


def test_webdriver_undefined_fails():
    assert native_verdict({**_NATIVE, "webdriver": None})["native"] is False


def test_os_mismatch_fails():
    windows_ua = _UA.replace("X11; Linux x86_64", "Windows NT 10.0; Win64; x64")
    v = native_verdict({**_NATIVE, "userAgent": windows_ua})  # UA says Windows, platform/uaData say Linux
    assert v["native"] is False and any("OS" in r for r in v["reasons"])


def test_user_agent_version_override_fails():
    v = native_verdict({**_NATIVE, "userAgent": _UA.replace("Chrome/158", "Chrome/137")})
    assert v["native"] is False and any("137" in r for r in v["reasons"])


def test_missing_useragentdata_is_still_coherent():
    assert native_verdict({**_NATIVE, "uaData": None})["native"] is True


def test_os_normaliser():
    assert _os("Windows NT 10.0") == "windows"
    assert _os("MacIntel") == "mac"
    assert _os("X11; Linux x86_64") == "linux"
    assert _os("") == ""
