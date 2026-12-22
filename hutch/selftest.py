"""Hutch self-test: one fresh headed profile through public bot detectors and challenge demos.

    hutch selftest [--json out.json] [--echo https://tls.peet.ws/api/all]

Prints a line for each as it finishes and, with --json, writes every reading. Each row says what a real Chrome should show; a row
that fails points at something a site can see. Run it on a quiet machine: Cloudflare's challenge times out
on an overloaded one and reports "older computer".
"""

import argparse
import asyncio
import json
import re
import shutil
import tempfile
import time

from . import driver as _driver
from . import ui
from .pool import Pool


async def text(page):
    return await page.evaluate("() => document.body ? document.body.innerText : ''", isolated_context=True)


async def visit(page, url, wait):
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    await asyncio.sleep(wait)
    return await text(page)


_PROBE_JS = """() => ({webdriver: navigator.webdriver, userAgent: navigator.userAgent,
    platform: navigator.platform, languages: navigator.languages,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone, cores: navigator.hardwareConcurrency,
    screen: [screen.width, screen.height, devicePixelRatio], plugins: navigator.plugins.length,
    gpu: (() => { try {
        const c = document.createElement('canvas').getContext('webgl');
        const e = c && c.getExtension('WEBGL_debug_renderer_info');
        return e ? {renderer: c.getParameter(e.UNMASKED_RENDERER_WEBGL), vendor: c.getParameter(e.UNMASKED_VENDOR_WEBGL)} : {};
    } catch (_) { return {}; } })(),
    uaData: (() => { const d = navigator.userAgentData; if (!d) return null;
        const b = (d.brands || []).find(x => /Chromium|Google Chrome/.test(x.brand));
        return {platform: d.platform, mobile: d.mobile, major: b ? parseInt(b.version) : null,
                brands: (d.brands || []).map(x => x.brand + ';' + x.version)}; })()})"""


async def probe_native(page):
    """The fingerprint readings native_verdict judges, from the page as it stands (no navigation)."""
    return await page.evaluate(_PROBE_JS, **_driver.main_world(page))


async def basics(page):
    await page.goto("data:text/html,<title>selftest</title>")
    return await probe_native(page)


def _os(s):
    s = (s or "").lower()
    if "win" in s:
        return "windows"
    if "mac" in s or "darwin" in s:
        return "mac"
    if "linux" in s or "x11" in s or "android" in s:
        return "linux"
    return ""


def native_verdict(b):
    """Is this bare host Chrome with no fingerprint spoofing? Coherence only, no host lookup: a real
    ``navigator.webdriver`` false, a userAgent / platform / userAgentData that agree on one OS, and a
    userAgent Chrome version that matches userAgentData's brand version (a ``--user-agent`` override changes
    the string but not the brand). The GPU renderer and timezone travel in the reading for the record; the
    detector suite is what judges their coherence. Returns ``{native, reasons}``."""
    reasons = []
    if b.get("webdriver") is not False:
        reasons.append(f"navigator.webdriver={b.get('webdriver')!r}, not false")
    uad = b.get("uaData") or {}
    oses = {_os(b.get("userAgent")), _os(b.get("platform")), _os(uad.get("platform"))}
    oses.discard("")
    if len(oses) > 1:
        reasons.append(f"OS disagrees across userAgent/platform/userAgentData: {sorted(oses)}")
    found = re.search(r"Chrome/(\d+)", b.get("userAgent") or "")
    ua_major, brand_major = (int(found.group(1)) if found else None), uad.get("major")
    if ua_major and brand_major and ua_major != brand_major:
        reasons.append(f"userAgent Chrome {ua_major} != userAgentData brand {brand_major} (UA override)")
    return {"native": not reasons, "reasons": reasons}


async def rebrowser(page):
    body = await visit(page, "https://bot-detector.rebrowser.net/", 8)
    red = [line.split("\t")[0][2:].strip() for line in body.splitlines() if line.startswith("🔴")]
    return {"pass": not red, "red": red}


async def deviceandbrowserinfo(page):
    body = await visit(page, "https://deviceandbrowserinfo.com/are_you_a_bot", 10)
    flagged = re.findall(r'"(\w+)":\s*true', body)
    return {"pass": "You are human" in body and not flagged, "flagged": flagged}


async def browserscan(page):
    body = await visit(page, "https://www.browserscan.net/bot-detection", 10)
    head = body.split("BrowserScan detects", 1)[0]
    return {"pass": "Normal" in head and "Abnormal" not in head and "Robot" not in head}


async def creepjs(page):
    body = await visit(page, "https://abrahamjuliot.github.io/creepjs/", 15)
    read = {k: int(m.group(1)) if (m := re.search(rf"(\d+)% {k}", body)) else None
            for k in ("like headless", "headless", "stealth")}
    return {"pass": read["headless"] == 0 and read["stealth"] == 0, **read}


async def sannysoft(page):
    body = await visit(page, "https://bot.sannysoft.com/", 6)
    return {"pass": "missing (passed)" in body and "present (failed)" not in body}


async def recaptcha_v3(page):
    await page.goto("https://recaptcha-demo.appspot.com/recaptcha-v3-request-scores.php", wait_until="domcontentloaded")
    for _ in range(40):
        await asyncio.sleep(1)
        if m := re.search(r'"score"\s*:\s*([0-9.]+)', await text(page)):
            return {"pass": float(m.group(1)) >= 0.7, "score": float(m.group(1))}
    return {"pass": False, "score": None}


async def turnstile(session, page, url):
    await page.goto(url, wait_until="domcontentloaded")
    result = await session.clear_challenge(timeout=90)
    token = await page.evaluate("() => Array.from(document.querySelectorAll('[name=cf-turnstile-response]'))"
                                ".map(e => e.value).join('')", isolated_context=True)
    return {"pass": bool(token), "status": result.get("status"), "clicks": result.get("clicks"),
            "seconds": result.get("seconds")}


async def cloudflare(session, page):
    await page.goto("https://www.scrapingcourse.com/cloudflare-challenge", wait_until="domcontentloaded")
    result = await session.clear_challenge(timeout=90)
    return {"pass": "just a moment" not in (await page.title()).lower(), "status": result.get("status"),
            "clicks": result.get("clicks"), "seconds": result.get("seconds")}


async def echo(page, url):
    await page.goto(url, wait_until="domcontentloaded")
    data = json.loads(await text(page))
    return {"ja4": data.get("tls", {}).get("ja4"), "http2": data.get("http2", {}).get("akamai_fingerprint_hash"),
            "userAgent": data.get("user_agent")}


def _detail(value):
    shown = [f"{k} {v if isinstance(v, (str, int, float)) else json.dumps(v, default=str)}"
             for k, v in value.items() if k != "pass" and v not in (None, [], {}, "")]
    return ui.paint(ui.clip(", ".join(shown), 110), "dim")


def _show(name, value):
    ui.out(f"  {ui.mark('ok' if value['pass'] else 'fail')} {name.ljust(25)} {_detail(value)}".rstrip())


async def main(args):
    base = tempfile.mkdtemp(prefix="hutch-selftest-")
    pool = Pool(base_dir=base, max_sessions=1)
    await pool.start()
    session = await pool.create("selftest", headless=False)
    page = await session.new_page()
    report = {"started": time.time()}
    checks = [
        ("rebrowser", lambda: rebrowser(page)),
        ("deviceandbrowserinfo", lambda: deviceandbrowserinfo(page)),
        ("browserscan", lambda: browserscan(page)),
        ("creepjs", lambda: creepjs(page)),
        ("sannysoft", lambda: sannysoft(page)),
        ("recaptcha_v3", lambda: recaptcha_v3(page)),
        ("turnstile_noninteractive", lambda: turnstile(session, page, "https://peet.ws/turnstile-test/non-interactive.html")),
        ("turnstile_managed", lambda: turnstile(session, page, "https://peet.ws/turnstile-test/managed.html")),
        ("cloudflare_challenge", lambda: cloudflare(session, page)),
    ]
    try:
        report["basics"] = await basics(page)
        verdict = native_verdict(report["basics"])
        report["basics"]["native"] = verdict["native"]
        report["basics"]["native_reasons"] = verdict["reasons"]
        report["basics"]["pass"] = report["basics"]["webdriver"] is False and verdict["native"]
        _show("basics", report["basics"])
        for name, run in checks:
            try:
                report[name] = await run()
            except Exception as exc:
                report[name] = {"pass": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
            _show(name, report[name])
        for url in args.echo:
            try:
                report.setdefault("echo", {})[url] = await echo(page, url)
            except Exception as exc:
                report.setdefault("echo", {})[url] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    finally:
        await pool.stop()
        shutil.rmtree(base, ignore_errors=True)
    report["seconds"] = round(time.time() - report["started"], 1)
    rows = [v for v in report.values() if isinstance(v, dict) and "pass" in v]
    for url, value in report.get("echo", {}).items():
        ui.out(f"  {ui.mark('none')} {url}  {_detail(value)}")
    ui.out(f"\n{sum(v['pass'] for v in rows)} of {len(rows)} passed in {report['seconds']} s.")
    if args.json:
        with open(args.json, "w") as f:
            json.dump(report, f, indent=1, default=str)


def parser(sub=None):
    p = sub or argparse.ArgumentParser(prog="hutch selftest")
    p.add_argument("--json", metavar="PATH", help="also write every reading as json")
    p.add_argument("--echo", action="append", metavar="URL", default=["https://tls.peet.ws/api/all"],
                   help="tls/http2 echo to read the fingerprint from (repeatable)")
    return p


if __name__ == "__main__":
    asyncio.run(main(parser().parse_args()))
