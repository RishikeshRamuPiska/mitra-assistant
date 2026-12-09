"""agent.is_confirmation — the per-turn "yes" that arms start_checkout (design doc D9).

The executor's gate trusts this flag, so a false yes reaches checkout on the model's word alone, and a
missed yes leaves a Hindi, Hinglish or Telugu user asked again and again.
"""
from __future__ import annotations

import pytest

from agentic.agents.assistant.agent import is_confirmation


@pytest.mark.parametrize("text", [
    "yes", "Yes please", "yes book it", "ok", "Okay, go ahead", "sure", "yeah do it", "proceed",
    "haan", "haan kar do", "ha bhai book karo", "theek hai, book kardo", "bilkul",
    "हाँ", "हां बुक करो", "ठीक है", "ओके",
    "avunu", "sare book cheyyi", "అవును", "సరే, బుక్ చేయండి",
    "book chey", "cheseyandi", "checkout ki teesukellu", "chalo, book karo", "సరే చేసేయండి",
    "no problem, book it", "No worries go ahead", "koi baat nahi, haan", "yes! can't wait",
])
def test_confirms(text):
    assert is_confirmation(text) is True


@pytest.mark.parametrize("text", [
    "", "what time does it start", "yesterday was fun", "tell me about the haunted walk", "okayish",
    "no, don't book it", "don't do it yet", "don’t book it", "not yet, I'll go ahead later",
    "don't proceed", "yes but 3 tickets not 2", "not sure", "wait, ok", "cancel it",
    "nahi", "haan nahi, abhi mat karo", "baad mein karo", "नहीं", "मत करो", "हाँ, बाद में",
    "vaddu", "sare kaadu", "వద్దు", "ఆగండి",
    "book cheyyaku", "ippudu vaddhu", "ela book chey?", "kaise book karu?", "how do I book it?",
])
def test_does_not_confirm(text):
    assert is_confirmation(text) is False
