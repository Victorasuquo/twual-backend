"""Input hygiene for names, emails and free text.

SQL injection is not possible through these values: every query goes through SQLAlchemy with bound
parameters, never string-built SQL. These rules stop the other problems hostile text causes:
emoji or look-alike characters in emails (two addresses that look identical), invisible and
right-to-left override characters that disguise names in the admin console and in emails,
control characters and line breaks that can split email headers or logs, and `%` / `_` that
would turn a LIKE search into "match everything".
"""

from __future__ import annotations

import re
import unicodedata
from typing import Annotated

from pydantic import AfterValidator, EmailStr

# Zero-width, bidi override/isolate and other format characters (Unicode category Cf) are never
# allowed anywhere: they make text display differently from what it contains.
_ALWAYS_BAD = {"Cc", "Cf", "Cs", "Co", "Cn"}

# RFC 5322 dot-atom, ASCII only. Quoted local parts ("a b"@x) and IP-literal domains are refused.
_LOCAL = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*$")
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_TLD = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")

# Names: letters and combining marks of any script, spaces, and the punctuation real names use.
_NAME_PUNCTUATION = set("'’-.‐")


def strict_email(value: str) -> str:
    """Lower-cased ASCII address. Emoji, accented letters, spaces and control characters are refused.

    Internationalised (non-Latin) domains are refused in either form, so two different addresses
    can never look the same on screen.
    """
    email = value.strip()
    if not email.isascii():
        raise ValueError("Use an email address with plain letters, numbers and . _ - + only (no emoji or accented letters)")
    email = email.lower()
    if len(email) > 254 or email.count("@") != 1:
        raise ValueError("Enter a valid email address")
    local, domain = email.split("@")
    labels = domain.split(".")
    if not local or len(local) > 64 or not _LOCAL.match(local) or len(labels) < 2 or not all(_LABEL.match(label) for label in labels) or not _TLD.match(labels[-1]):
        raise ValueError("Enter a valid email address")
    return email


def person_name(value: str) -> str:
    """A person's name: letters of any language, spaces, apostrophes, hyphens and full stops.

    Emoji, symbols, digits, HTML characters, line breaks and invisible characters are refused.
    """
    name = " ".join(unicodedata.normalize("NFC", value).split())
    if not 2 <= len(name) <= 100:
        raise ValueError("Name must be between 2 and 100 characters")
    letters = 0
    for char in name:
        category = unicodedata.category(char)
        if category[0] == "L":
            letters += 1
        elif category[0] == "M" or char == " " or char in _NAME_PUNCTUATION:
            continue
        else:
            raise ValueError("Names can only contain letters, spaces, apostrophes, hyphens and full stops (no emoji or symbols)")
    if letters < 2:
        raise ValueError("Enter your name")
    return name


def display_name(value: str) -> str:
    """An organisation or source name: like a person's name, plus digits and & ( ) , / + : ! ?"""
    name = " ".join(unicodedata.normalize("NFC", value).split())
    if not 2 <= len(name) <= 180:
        raise ValueError("Name must be between 2 and 180 characters")
    for char in name:
        category = unicodedata.category(char)
        if category[0] in "LMN" or char == " " or char in _NAME_PUNCTUATION or char in "&(),/+:!?":
            continue
        raise ValueError("Names can only contain letters, numbers, spaces and & ( ) , / + : ! ? ' - . (no emoji or symbols)")
    return name


def free_text(value: str, *, multiline: bool = False) -> str:
    """Bios, descriptions and notes: emoji are fine; control and invisible characters are removed."""
    text = unicodedata.normalize("NFC", value)
    # Line breaks and tabs become spaces (or stay, for multi-line text); every other control or
    # invisible character is dropped.
    kept = "".join(char if (multiline and char == "\n") or unicodedata.category(char) not in _ALWAYS_BAD else (" " if char.isspace() else "") for char in text.replace("\r\n", "\n"))
    if multiline:
        lines = [" ".join(line.split()) for line in kept.split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return " ".join(kept.split())


def search_text(value: str) -> str:
    """A search box value: invisible characters removed and whitespace collapsed."""
    return free_text(value)


def like_pattern(value: str) -> str:
    """`%value%` for a LIKE with escape="\\": the user's % and _ are matched literally."""
    escaped = search_text(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


SafeEmail = Annotated[EmailStr, AfterValidator(strict_email)]
PersonName = Annotated[str, AfterValidator(person_name)]
DisplayName = Annotated[str, AfterValidator(display_name)]
