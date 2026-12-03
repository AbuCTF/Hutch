"""The hCaptcha solve state machine: an observation record and a PURE ``classify`` that maps it to a state.

``observe()`` (elsewhere) does the CDP reads and fills an ``Obs``; ``classify(obs)`` is a pure function, so the
whole decision table is unit-testable with synthetic observations and no browser. Design + state table:
BBP knowledge/research/captcha-deterministic-2026-12-03/04-deterministic-action-layer.md section 5.

The label flip is the key oracle: with Skip -> Next/Verify an answer registered; a button still reading Skip
means the click was dropped, and pressing a Skip button throws the page away. classify never reports a state
that would let the caller press Skip as if it were submit.
"""
import asyncio
import random
import time
from dataclasses import dataclass
from typing import Optional

# budgets / constants (section 5.3)
OPEN_WAIT = 10.0
CHAL_TTL = 100.0       # a challenge dies ~120 s; treat >100 s open as expired
TOKEN_TTL = 90.0       # a token expires ~120 s; 90 s safety

SKIP, NEXT, VERIFY, OTHER = "SKIP", "NEXT", "VERIFY", "OTHER"


def label_of(*texts):
    """Normalise a .button-submit text / title / aria-label to SKIP | NEXT | VERIFY | OTHER. 'Skip Challenge'
    is the pre-answer label; it flips to Next (more panels) or Verify (last panel) once an answer registers."""
    t = " ".join(x for x in texts if x).strip().lower()
    if "verify" in t:
        return VERIFY
    if "next" in t:
        return NEXT
    if "skip" in t:
        return SKIP
    return OTHER


@dataclass
class Obs:
    """One observation. Raw CDP reads plus the few context hints classify needs (opened_ago, chal_age,
    had_token, minted_ago, and the previous page's crumb/sig/prompt) so that classify stays a pure function."""
    t: float = 0.0
    checkbox_frame: bool = False
    aria_checked: Optional[str] = None     # "true" | "false" | None
    checkbox_text: str = ""
    challenge_frame: bool = False          # on screen: owner box > 100x100 and y >= 0 (a parked y<0 frame is hidden)
    loading: bool = False
    drawn: bool = True                     # not _blank / _pieceless
    prompt: str = ""
    crumbs_n: int = 0
    crumb_k: int = 0                       # 1-based index of the active crumb
    label: str = OTHER                     # from label_of
    error_text: str = ""
    token: Optional[bool] = None           # host h-captcha-response non-empty; None = unread
    verdict_pass: Optional[bool] = None    # last /checkcaptcha/ .pass seen passively; None = unseen
    page_sig: str = ""
    # context hints (derived from ctx by observe, kept here so classify is pure)
    opened_ago: Optional[float] = None     # s since we pressed the checkbox
    chal_age: Optional[float] = None       # s since the challenge frame opened
    had_token: bool = False                # we previously reached TOKEN
    minted_ago: Optional[float] = None     # s since minted_at
    prev_crumb_k: Optional[int] = None
    prev_page_sig: Optional[str] = None
    prev_prompt: Optional[str] = None


@dataclass
class State:
    name: str
    k: int = 0
    n: int = 0
    label: str = OTHER
    reason: str = ""


def classify(o: Obs) -> State:
    """Pure Obs -> State, in precedence order: terminal/expiry, then token, then a challenge on screen, then a
    closed widget. See the state table (section 5.2)."""
    # --- terminal / expiry first ---
    if o.had_token and (o.aria_checked == "false" or o.token is False
                        or (o.minted_ago is not None and o.minted_ago > TOKEN_TTL)):
        return State("TOKEN_EXPIRED", reason="token went away")
    if o.error_text or o.verdict_pass is False and not o.challenge_frame:
        return State("ERROR", reason=o.error_text or "verdict error")

    # --- a challenge frame is on screen ---
    if o.challenge_frame:
        # re-served after a wrong Verify: still on screen, crumb back to 1 or the prompt family changed
        if o.verdict_pass is False or (o.prev_crumb_k is not None and o.prev_crumb_k == o.crumbs_n
                                       and o.crumb_k <= 1 and o.crumbs_n > 1):
            return State("RESERVED", k=o.crumb_k, n=o.crumbs_n, reason="re-served")
        if o.chal_age is not None and o.chal_age > CHAL_TTL:
            return State("CHAL_EXPIRED", reason="challenge too old")
        if o.loading or not o.drawn:
            return State("LOADING", k=o.crumb_k, n=o.crumbs_n)
        if o.label in (NEXT, VERIFY):
            if (o.prev_crumb_k is not None and o.crumb_k > o.prev_crumb_k
                    and o.page_sig and o.page_sig != o.prev_page_sig):
                return State("NEXT_PAGE", k=o.crumb_k, n=o.crumbs_n, label=o.label)
            return State("ANSWERED", k=o.crumb_k, n=o.crumbs_n, label=o.label)
        return State("READY", k=o.crumb_k, n=o.crumbs_n, label=o.label)   # SKIP or OTHER: nothing registered yet

    # --- no challenge frame on screen ---
    if o.aria_checked == "true" or o.token:
        return State("TOKEN", reason="passive or post-solve token")
    if o.had_token:
        return State("CLOSED_NO_TOKEN", reason="frame gone, no token")
    if o.checkbox_frame:
        if o.opened_ago is not None and o.opened_ago < OPEN_WAIT:
            return State("OPENING")
        return State("CLOSED")
    return State("CLOSED")


# action verbs the solve loop dispatches on (section 5.4)
SUBMIT, ANSWER, WAIT, REOPEN, DONE, ABORT = "submit", "answer", "wait", "reopen", "done", "abort"


def next_action(s: State) -> str:
    """The deterministic action for a classified state. The safety invariant (the whole point of this layer):
    a state whose button still reads Skip (READY) never yields SUBMIT -- pressing a Skip button throws the panel
    away. classify maps a SKIP label to READY (never ANSWERED), and READY maps here to ANSWER, so the two
    together guarantee a Skip button is re-answered, never pressed as submit. Only ANSWERED submits."""
    name = s.name
    if name == "TOKEN":
        return DONE                                  # a token is in hand -> submit the host form
    if name == "ANSWERED":
        return SUBMIT                                # label flipped to Next/Verify -> safe to press
    if name in ("READY", "RESERVED", "NEXT_PAGE"):
        return ANSWER                                # button still Skip, re-served, or a fresh panel -> (re)answer
    if name in ("LOADING", "OPENING"):
        return WAIT                                  # let it settle before reading again
    if name in ("CLOSED", "TOKEN_EXPIRED", "CHAL_EXPIRED", "CLOSED_NO_TOKEN", "ERROR"):
        return REOPEN                                # closed / expired / errored -> re-press the checkbox, start over
    return WAIT


class Pacer:
    """Pace presses on MEASURED timestamps, not fixed sleeps: a press waits only long enough that at least the
    target gap has passed since the previous press, so the move + hover time is absorbed INTO the gap instead of
    adding to it. Field (lessons 07 item 3): hCaptcha dropped clicks under 1 s apart and registered 1.2-2 s gaps.
    ``clock`` and ``sleep`` are injectable so the pacing is unit-testable without real time."""
    MIN_GAP = 1.25        # tile / point press -> next press
    MIN_GAP_BTN = 1.4     # last answer press -> Next/Verify press
    MIN_DRAG_GAP = 0.8    # drag release -> next press (a drag already takes 2-3 s)
    JITTER = 0.55         # added uniformly on top of the floor (tile -> 1.25-1.80 s)

    def __init__(self, rng=None, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.rng = rng or random.Random()
        self._clock, self._sleep = clock, sleep
        self._last = None

    def _target(self, kind):
        floor = {"tile": self.MIN_GAP, "point": self.MIN_GAP, "btn": self.MIN_GAP_BTN,
                 "drag": self.MIN_DRAG_GAP}.get(kind, self.MIN_GAP)
        return floor + self.rng.uniform(0.0, self.JITTER)

    async def hold(self, kind="tile"):
        """Call right before dispatching a mousePressed: waits only the time still owed on the target gap since
        the previous press (nothing on the first press). Returns the press timestamp."""
        target = self._target(kind)
        now = self._clock()
        if self._last is not None and now - self._last < target:
            await self._sleep(self._last + target - now)
        self._last = self._clock()
        return self._last
