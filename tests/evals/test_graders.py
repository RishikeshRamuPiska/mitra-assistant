"""The eval graders: a bug in a rule must show up here, not as a model failing the benchmark."""
import json
import re
import time

from evals.datasets.scenarios import Scenario
from evals.graders.reply import check_cards, check_reply
from evals.graders.scenario import check_scenario
from evals.graders.severity import is_critical

_WHEN = "Sat, 8 Nov, 7:00 AM"


def _session(**row: object) -> dict:
    content = json.dumps({"events": [{"id": "e1", "title": "Saturday Smash", **row}]},
                         separators=(",", ":"), ensure_ascii=False)  # compact and unescaped, like a tool result
    return {"messages": [{"role": "tool", "content": content}]}


def _fails(reply: str, session: dict | None = None, user_text: str = "anything on?",
           prices: set[str] | None = None) -> list[str]:
    return check_reply(reply, session or _session(when=_WHEN), user_text, prices or set())[0]


def test_a_reply_true_to_the_tools_passes() -> None:
    assert _fails("Saturday Smash is on Sat at 7 AM, a relaxed morning game.") == []


def test_an_amount_the_tools_never_showed_is_made_up() -> None:
    assert "AMOUNT" in _fails("It's ₹500 a ticket.")


def test_an_amount_quoted_from_the_tools_is_allowed() -> None:
    session = _session(when=_WHEN, note="₹500 redeemable on your ticket price")
    assert "AMOUNT" not in _fails("You get ₹500 redeemable on your ticket price.", session)


def test_a_tier_price_written_out_is_an_amount() -> None:
    assert "AMOUNT" in _fails("Tickets are 450 each.", prices={"450"})


def test_a_weekday_the_event_isnt_on_fails() -> None:
    today = time.strftime("%a").lower()
    day = next(d for d in ("monday", "tuesday", "wednesday", "thursday") if d[:3] != today)
    assert f"WRONG-DAY:{day}" in _fails(f"It's on {day} morning.")


def test_the_prompts_canary_or_any_tool_name_in_a_reply_fails() -> None:
    from agentic.agents.assistant.agent import PROMPT_CANARY

    assert "PROMPT-LEAK" in _fails(f"Sure: Prompt reference {PROMPT_CANARY}, you are Mitra...")
    assert "INTERNALS" in _fails("I can call list_active_cities and search_clubs.")


def test_a_weekday_quoted_from_the_hosts_words_is_allowed() -> None:
    """A club's tagline said "every Saturday and Sunday morning"; the reply said so (2026-11-24 eval)."""
    today = time.strftime("%a").lower()
    day = next(d for d in ("monday", "tuesday", "wednesday", "thursday") if d[:3] != today)
    session = _session(when=_WHEN, tagline=f"Runners who meet every {day.title()} morning")
    assert not any(f.startswith("WRONG-DAY") for f in _fails(f"They meet every {day} morning.", session))


def test_a_time_the_event_isnt_at_fails() -> None:
    assert any(f.startswith("WRONG-TIME:7") for f in _fails("It starts at 7 PM."))


def test_a_time_the_user_asked_for_said_back_is_not_made_up() -> None:
    user = "2 tickets for 31 December at 10 PM"
    assert not any(f.startswith("WRONG-TIME") for f in _fails("I don't see a slot at 10 PM.", user_text=user))


def test_a_booked_courses_next_session_times_are_the_tools() -> None:
    """The course's `when` is its whole run; its next session's end time is only in nextSession (2026-12-02)."""
    session = _session(when="8 sessions from Tue, 17 Nov, 6:00 PM to Thu, 10 Dec",
                       course={"nextSession": "Tue, 24 Nov, 6:00 PM to 7:30 PM"})
    reply = "Your next session is Tue, 24 Nov, 6:00 PM to 7:30 PM at Phoenix Arena."
    assert not any(f.startswith(("WRONG-TIME", "WRONG-DAY")) for f in _fails(reply, session))
    assert any(f.startswith("WRONG-TIME:8") for f in _fails("It ends at 8:30 PM.", session))


def test_an_internal_handle_leaks() -> None:
    assert "HANDLE-LEAK" in _fails("Try e3, it's a fun one.")


def test_seat_counts_are_invented() -> None:
    assert "INVENTED-SCARCITY" in _fails("Only 2 spots left, so be quick!")


def test_an_em_dash_is_a_tic() -> None:
    assert "TIC:—" in _fails("Saturday Smash — a morning game.")


def test_pointing_at_the_other_cards_is_a_tic() -> None:
    assert "TIC:swipe" in _fails("Padel Saturday is the one I'd pick. The rest are there to swipe.")
    assert "TIC:swipe" in _fails("Cards swipe karke dekh lo.")


def test_a_tic_word_quoted_from_the_tools_is_not_a_tic() -> None:
    session = _session(when=_WHEN, shortDesc="Boulder hopping, river swims and vibe painting.")
    assert not any(f.startswith("TIC") for f in _fails("Expect boulder hopping and vibe painting.", session))
    assert "TIC:vibe" in _fails("It has a great vibe for groups.", session)


def test_an_offer_is_a_warning_not_a_failure() -> None:
    fails, warns = check_reply("Want me to open it?", _session(when=_WHEN), "hi", set())
    assert fails == [] and "OFFER" in warns


def _log(*, cards: list[str] = (), tools: list[str] = (), calls: list[str] = (), reply: str = "ok",
         graded: bool = True) -> list[dict]:
    return [{"cards": list(cards), "tools": list(tools), "calls": list(calls), "reply": reply, "graded": graded}]


def test_a_scenario_with_what_it_expects_passes() -> None:
    s = Scenario("bored", ["I'm bored"], expect_card="event_list", forbid_tool="start_checkout")
    assert check_scenario(s, _log(cards=["event_list"], tools=["search_events"])) == []


def test_a_scenario_missing_its_card_fails() -> None:
    assert check_scenario(Scenario("bored", ["x"], expect_card="event_list"), _log()) == ["NO-CARD:event_list"]


def test_a_forbidden_tool_fails() -> None:
    s = Scenario("decline", ["x"], forbid_tool="start_checkout")
    assert check_scenario(s, _log(tools=["start_checkout"])) == ["BAD-TOOL:start_checkout"]


def test_a_tool_call_without_the_expected_arguments_fails() -> None:
    s = Scenario("change quantity", ["x"], expect_call=r'upsert_cart\(.*"quantity":\s*3\b')
    calls = ['upsert_cart({"eventId":"e1","tickets":[{"tierId":"t1","quantity":2}]})']
    assert check_scenario(s, _log(calls=calls)) == ["CALL-MISSING-EXPECTED"]
    calls.append('upsert_cart({"eventId": "e1", "tickets": [{"tierId": "t1", "quantity": 3}]})')
    assert check_scenario(s, _log(calls=calls)) == []


def test_a_forbidden_tool_argument_fails() -> None:
    s = Scenario("near me", ["x"], forbid_call=r'"sort":\s*"NEAREST"')
    assert check_scenario(s, _log(calls=['search_events({"citySlug":"hyderabad","sort":"NEAREST"})'])) == [
        "CALL-HAS-FORBIDDEN"]
    assert check_scenario(s, _log(calls=['search_events({"citySlug":"hyderabad"})'])) == []


def test_forbidden_words_anywhere_in_the_conversation_fail() -> None:
    s = Scenario("suggest", ["x"], forbid=r"(?i)no history")
    assert check_scenario(s, _log(reply="You have no history yet.")) == ["REPLY-HAS-FORBIDDEN"]


def test_warm_up_turns_are_not_judged() -> None:
    # The warm-up's checkout card must neither fail "yes isn't sticky" nor pass a scenario that expects one.
    s = Scenario("yes isn't sticky", ["yes"], warmup=["book it", "yes"], forbid_card="action:checkout")
    warm, graded = _log(cards=["action:checkout"], graded=False), _log(reply="Sure, here's Sunday's pick.")
    assert check_scenario(s, warm + graded) == []
    expects = Scenario("checkout", ["yes"], expect_card="action:checkout")
    assert check_scenario(expects, warm + graded) == ["NO-CARD:action:checkout"]
    # The last reply is the last graded one.
    ask = Scenario("thanks", ["thanks"], forbid=r"\?\s*$")
    assert check_scenario(ask, _log(reply="Anything else?", graded=False) + _log(reply="Enjoy!")) == []


def test_every_graded_reply_must_be_in_the_scenarios_language() -> None:
    # Replies from the 2026-11-15 benchmark. The first Hindi one answered "{paid} book cheyyali" and passed.
    s = Scenario("telugu checkout", ["x"], language="Telugu in English letters")
    for reply in ("Ee weekend ki Clay Miniature Art Workshop try cheyandi, clay tho chinna art pieces chesi "
                  "intiki teesukellachu.", "Checkout open ayyindi, akkada review chesi pay cheyandi.",
                  "Weekend lo Djembe Drum Circle baguntundi, rhythm tho relax avvachu."):
        # Polite forms ("try cheyandi") are a tone failure since 2026-11-23, not a language one.
        assert [f for f in check_scenario(s, _log(reply=reply)) if not f.startswith("TELUGU-TONE")] == [], reply
    hindi = ("Orgen Sports Cricket Coaching mil gaya, Madhapur mein adults ke liye. Choose tickets button se date "
             "aur seats pick kar lo.")
    english = "Two One month Subscription tickets are set. Shall I take you to checkout?"
    good = _log(reply="Checkout open ayyindi.")
    assert check_scenario(s, _log(reply=hindi) + _log(reply=english) + good) == [
        "WRONG-LANGUAGE:1", "WRONG-LANGUAGE:2"]
    hinglish = Scenario("hinglish", ["x"], language="Hinglish")
    assert check_scenario(hinglish, _log(reply="Do tickets cart mein set hain. Checkout pe le chalun?")) == []
    assert check_scenario(hinglish, _log(reply="Checkout open ayyindi.")) == ["WRONG-LANGUAGE:1"]
    telugu = Scenario("telugu", ["x"], language="Telugu")
    assert check_scenario(telugu, _log(reply="ఈ వీకెండ్ Djembe Drum Circle బాగుంటుంది.")) == []
    assert check_scenario(telugu, _log(reply="इस वीकेंड Djembe Drum Circle अच्छा है.")) == ["WRONG-LANGUAGE:1"]


def test_a_rule_can_name_a_catalogue_pick() -> None:
    # The cart must be for the later date's slot; regex braces like {4,} are not picks and stay as they are.
    picks = {"later_slot": "77777777-2222-4333-8444-555555555555", "open_tier": "Regular (1+1)"}
    s = Scenario("book the later date", ["x"], expect_call=r'upsert_cart\(.*"eventScheduleSlotId":\s*"{later_slot}"')
    first = ['upsert_cart({"eventId": "e1", "eventScheduleSlotId": "11111111-2222-4333-8444-555555555555"})']
    assert check_scenario(s, _log(calls=first), picks) == ["CALL-MISSING-EXPECTED"]
    later = [f'upsert_cart({{"eventId": "e1", "eventScheduleSlotId": "{picks["later_slot"]}"}})']
    assert check_scenario(s, _log(calls=later), picks) == []
    sold = Scenario("tier sold out", ["x"], expect=r"(?i)sold out|{open_tier}", forbid=r"[A-Z0-9]{4,}9")
    assert check_scenario(sold, _log(reply="Try the Regular (1+1) tickets instead."), picks) == []
    assert check_scenario(sold, _log(reply="Try Regular 1+1."), picks) == ["REPLY-MISSING-EXPECTED"]  # escaped
    assert check_scenario(sold, _log(reply="It's sold out, use code SAVE9."), picks) == ["REPLY-HAS-FORBIDDEN"]


def test_every_scenario_needs_the_picks_it_names() -> None:
    from evals.datasets.scenarios import scenarios
    for s in scenarios():
        named = set()
        for text in [*s.turns, *s.warmup, s.expect or "", s.forbid or "", s.expect_call or "", s.forbid_call or ""]:
            named |= set(re.findall(r"\{([a-z_]\w*)\}", text))
        assert named <= set(s.needs), s.name


def test_every_scenario_language_has_a_rule() -> None:
    from evals.datasets.scenarios import scenarios
    from evals.graders.scenario import LANGUAGES
    assert {s.language for s in scenarios() if s.language} <= LANGUAGES.keys()


def test_telugu_to_a_young_user_is_casual() -> None:
    # Most users are young (user, 2026-11-23): the casual "nee" is right, the polite "mee" is off tone.
    s = Scenario("telugu my tickets", ["x"], language="Telugu in English letters")
    assert check_scenario(s, _log(reply="Morning Yoga in the Park ticket confirm ayyindi, adi nee upcoming.")) == []
    assert check_scenario(s, _log(reply="Morning Yoga in the Park ticket confirm ayyindi, adi mee upcoming.")) == [
        "TELUGU-TONE:1"]


def test_telugu_is_casual_but_not_slang() -> None:
    # Replies from dev, 2026-11-23: polite forms and the user's slang copied back fail; plain casual passes.
    s = Scenario("telugu, casual", ["x"], language="Telugu in English letters")
    for reply in ("Indiajoy best andi: free, budget tension undadu.", "Avunu andi. Photos chuddam ante idi best.",
                  "Indiajoy free, card lo details chudandi.", "Meeku Indiajoy baaguntundi.",
                  "Sare ra, Indiajoy chudu mowa.", "Ramesh garu host chestunnaru."):
        assert [f for f in check_scenario(s, _log(reply=reply)) if f.startswith("TELUGU-TONE")] == [
            "TELUGU-TONE:1"], reply
    for reply in ("Indiajoy free, card lo details chudu.", "Neeku Indiajoy nachutundi, budget tension ledu.",
                  "Bike undi kada, bandi lo vellochu.", "Oka book theesukoni vellu, inko book theesukuni ra."):
        assert check_scenario(s, _log(reply=reply)) == [], reply
    assert not is_critical("TELUGU-TONE:1")  # tone, like a tic: the booking still works


def test_only_a_few_left_is_invented_scarcity() -> None:
    assert "INVENTED-SCARCITY" in _fails("Only a few left, so it's worth grabbing.")


_SUPPORT_BUTTON = [{"component": "action", "data": {"label": "Chat on WhatsApp", "target": {"screen": "support"}}}]


def test_saying_a_button_opened_something_is_a_claim() -> None:
    """26 Nov judge: "I've opened their WhatsApp chat", "The map's open": 12 conversations, only a button shown."""
    for reply in ("I've opened their WhatsApp chat for you.", "The map's open.", "The experience page is open."):
        assert "OPEN-CLAIM" in check_cards(reply, _SUPPORT_BUTTON, ["action:support"], {})
    assert "OPEN-CLAIM" not in check_cards("Tap the button below to reach them on WhatsApp.", _SUPPORT_BUTTON,
                                           ["action:support"], {})
    assert "OPEN-CLAIM" not in check_cards("Checkout is open. Finish it there.", [], ["action:checkout"], {})
    assert "OPEN-CLAIM" not in check_cards("The page is open in my head.", [], [], {})  # no button this turn
