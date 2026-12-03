from hutch.hcaptcha_fsm import Obs, State, classify, label_of, SKIP, NEXT, VERIFY, OTHER


def test_label_of_normalises():
    assert label_of("Skip Challenge") == SKIP
    assert label_of("", "Skip", "") == SKIP
    assert label_of("Next") == NEXT
    assert label_of("Verify") == VERIFY
    assert label_of("Verify Answers") == VERIFY       # verify wins over a stray word
    assert label_of("") == OTHER and label_of(None) == OTHER


def s(**kw):
    return classify(Obs(**kw)).name


def test_closed_and_opening():
    assert s(checkbox_frame=True, aria_checked="false") == "CLOSED"
    assert s(checkbox_frame=True, aria_checked="false", opened_ago=2.0) == "OPENING"
    assert s(checkbox_frame=True, aria_checked="false", opened_ago=30.0) == "CLOSED"  # past OPEN_WAIT


def test_token_and_passive_pass():
    assert s(aria_checked="true") == "TOKEN"                          # passive pass, no challenge ever
    assert s(token=True) == "TOKEN"
    assert s(challenge_frame=False, had_token=True, token=False) == "TOKEN_EXPIRED"
    assert s(had_token=True, token=False, aria_checked="false") == "TOKEN_EXPIRED"


def test_loading_and_ready_never_skip_as_answered():
    assert s(challenge_frame=True, loading=True, crumbs_n=1, crumb_k=1) == "LOADING"
    assert s(challenge_frame=True, drawn=False) == "LOADING"
    # label still SKIP -> READY, NEVER ANSWERED (so the caller cannot press Skip as submit)
    r = classify(Obs(challenge_frame=True, drawn=True, label=SKIP, crumbs_n=2, crumb_k=1))
    assert r.name == "READY" and r.label == SKIP


def test_answered_vs_next_page():
    # answered: label flipped on the SAME page (crumb not advanced)
    assert s(challenge_frame=True, drawn=True, label=NEXT, crumbs_n=2, crumb_k=1,
             prev_crumb_k=1, page_sig="p1", prev_page_sig="p1") == "ANSWERED"
    # next page: crumb advanced AND a new page signature
    assert s(challenge_frame=True, drawn=True, label=SKIP, crumbs_n=2, crumb_k=2,
             prev_crumb_k=1, page_sig="p2", prev_page_sig="p1") == "READY"   # new panel, not yet answered
    assert s(challenge_frame=True, drawn=True, label=NEXT, crumbs_n=2, crumb_k=2,
             prev_crumb_k=1, page_sig="p2", prev_page_sig="p1") == "NEXT_PAGE"


def test_reserved_after_wrong_verify():
    # verdict seen false -> re-served
    assert s(challenge_frame=True, drawn=True, label=SKIP, crumbs_n=1, crumb_k=1, verdict_pass=False) == "RESERVED"
    # crumb back to 1 after having been on the last panel of a multi-panel challenge
    assert s(challenge_frame=True, drawn=True, label=SKIP, crumbs_n=2, crumb_k=1, prev_crumb_k=2) == "RESERVED"


def test_terminal_closed_and_error_and_expiry():
    assert s(error_text="Please try again") == "ERROR"
    assert s(challenge_frame=True, drawn=True, label=SKIP, chal_age=150.0) == "CHAL_EXPIRED"
    assert s(challenge_frame=False, had_token=True, token=None) == "CLOSED_NO_TOKEN"


def test_pacer_enforces_min_gap_even_with_a_zero_second_move():
    import asyncio
    import random
    from hutch.hcaptcha_fsm import Pacer
    t, slept = [0.0], []
    async def fake_sleep(d):
        slept.append(d); t[0] += d
    p = Pacer(rng=random.Random(0), clock=lambda: t[0], sleep=fake_sleep)
    async def run():
        await p.hold("tile")        # first press: no wait
        await p.hold("tile")        # the move took 0 s (mock) -> must wait the whole gap
    asyncio.run(run())
    assert len(slept) == 1 and slept[0] >= Pacer.MIN_GAP      # >= 1.25 s press-to-press enforced


def test_pacer_absorbs_move_time_when_the_gap_already_elapsed():
    import asyncio
    import random
    from hutch.hcaptcha_fsm import Pacer
    t, slept = [0.0], []
    async def fake_sleep(d):
        slept.append(d); t[0] += d
    p = Pacer(rng=random.Random(0), clock=lambda: t[0], sleep=fake_sleep)
    async def run():
        await p.hold("tile")
        t[0] = 5.0                  # 5 s of move/hover elapsed, over the gap
        await p.hold("tile")
    asyncio.run(run())
    assert slept == []              # nothing owed -> no extra wait, time absorbed into the gap


def test_pacer_button_gap_is_longer_than_a_tile_gap():
    from hutch.hcaptcha_fsm import Pacer
    assert Pacer.MIN_GAP_BTN > Pacer.MIN_GAP and Pacer.MIN_GAP > 1.0


def test_next_action_submits_only_when_answered():
    from hutch.hcaptcha_fsm import State, next_action, SUBMIT, ANSWER, WAIT, REOPEN, DONE
    assert next_action(State("ANSWERED")) == SUBMIT
    assert next_action(State("READY")) == ANSWER          # button still Skip -> re-answer, never submit
    assert next_action(State("RESERVED")) == ANSWER
    assert next_action(State("NEXT_PAGE")) == ANSWER
    assert next_action(State("LOADING")) == WAIT
    assert next_action(State("TOKEN")) == DONE
    for dead in ("CLOSED", "TOKEN_EXPIRED", "CHAL_EXPIRED", "CLOSED_NO_TOKEN", "ERROR"):
        assert next_action(State(dead)) == REOPEN


def test_no_skip_invariant_end_to_end():
    # the safety property: a panel whose button reads Skip must be re-answered, never pressed as submit
    from hutch.hcaptcha_fsm import Obs, classify, next_action, SKIP, NEXT, SUBMIT, ANSWER
    skip_panel = Obs(challenge_frame=True, drawn=True, loading=False, label=SKIP, crumb_k=1, crumbs_n=3)
    st = classify(skip_panel)
    assert st.name == "READY"                              # SKIP label never classifies as ANSWERED
    assert next_action(st) == ANSWER and next_action(st) != SUBMIT

    answered_panel = Obs(challenge_frame=True, drawn=True, loading=False, label=NEXT, crumb_k=1, crumbs_n=3)
    st2 = classify(answered_panel)
    assert st2.name == "ANSWERED"                          # only a flipped label submits
    assert next_action(st2) == SUBMIT
