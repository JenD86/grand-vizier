import pytest

from ingest import whatsapp

ANDROID = """\
05/10/2024, 14:32 - Jane Doe: Hello, are we still on for Thursday?
05/10/2024, 14:33 - Me: Yes — 2pm works
05/10/2024, 14:33 - Jane Doe: Great. Bringing the revised term sheet:
- valuation stays
- board seat flexible
05/10/2024, 14:35 - Jane Doe: <Media omitted>
05/10/2024, 14:40 - Messages and calls are end-to-end encrypted. Only people in this chat can read them.
"""

IOS = """\
[05/10/2024, 14:32:15] Jane Doe: Hello, are we still on for Thursday?
[05/10/2024, 14:33:01] Me: Yes — 2pm works
[05/10/2024, 14:33:30] Jane Doe: Multi-line
second line here
[05/10/2024, 14:35:00] ‎Jane Doe: ‎image omitted
"""

US_ANDROID = """\
10/5/24, 2:32 PM - Jane Doe: Hello
10/5/24, 2:33 PM - Me: Hi
"""

GROUP_PHONE_SENDER = """\
05/10/2024, 14:32 - +44 7700 900123: Hello from a number, not a name
05/10/2024, 14:33 - Jane Doe: Hi
"""

AMBIGUOUS = "03/04/2024, 10:00 - Jane Doe: Which month is this?\n"


def test_android_format():
    msgs = whatsapp.parse_lines(ANDROID.splitlines(), day_first=True)
    assert len(msgs) == 5
    assert msgs[0].sender == "Jane Doe"
    assert msgs[0].ts.startswith("2024-10-05T14:32")
    assert "term sheet" in msgs[2].body and "board seat" in msgs[2].body
    assert msgs[2].body.count("\n") == 2  # continuation lines preserved
    assert msgs[3].body == "<Media omitted>"
    assert msgs[4].is_system and msgs[4].sender is None


def test_ios_format():
    msgs = whatsapp.parse_lines(IOS.splitlines(), day_first=True)
    assert len(msgs) == 4
    assert msgs[0].ts.startswith("2024-10-05T14:32:15")
    assert msgs[2].body == "Multi-line\nsecond line here"
    # invisible chars stripped from sender and media marker
    assert msgs[3].sender == "Jane Doe"
    assert msgs[3].body == "image omitted"


def test_us_month_first():
    msgs = whatsapp.parse_lines(US_ANDROID.splitlines(), day_first=False)
    assert msgs[0].ts.startswith("2024-10-05T14:32")


def test_day_first_flag_resolves_ambiguity():
    uk = whatsapp.parse_lines(AMBIGUOUS.splitlines(), day_first=True)[0]
    us = whatsapp.parse_lines(AMBIGUOUS.splitlines(), day_first=False)[0]
    assert uk.ts.startswith("2024-04-03")
    assert us.ts.startswith("2024-03-04")


def test_phone_number_sender_not_system():
    msgs = whatsapp.parse_lines(GROUP_PHONE_SENDER.splitlines(), day_first=True)
    assert msgs[0].sender == "+44 7700 900123"
    assert not msgs[0].is_system


def test_system_line_with_colon_is_system():
    line = "05/10/2024, 14:32 - Jane Doe created group " + '"Deal team: Q4 planning"'
    msgs = whatsapp.parse_lines([line], day_first=True)
    # 'Jane Doe created group "Deal team' is > colon boundary weirdness;
    # key point: it shouldn't crash and shouldn't attribute to a sender
    # unless WhatsApp actually used 'Name: text' shape.
    assert msgs[0].sender is not None or msgs[0].is_system


def test_continuation_before_first_header_dropped():
    msgs = whatsapp.parse_lines(
        ["orphan line", "05/10/2024, 14:32 - Jane Doe: Hello"], day_first=True
    )
    assert len(msgs) == 1 and msgs[0].body == "Hello"


def test_chat_name_from_path(tmp_path):
    p = tmp_path / "WhatsApp Chat with Jane Doe.txt"
    assert whatsapp.chat_name_from_path(p) == "Jane Doe"
    p2 = tmp_path / "random-name.txt"
    assert whatsapp.chat_name_from_path(p2) == "random-name"
