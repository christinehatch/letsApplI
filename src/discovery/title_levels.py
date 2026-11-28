"""
What a job title says about level, read from the title alone (no AI).

Shared by Search's Level filter, Today, and profile matching, so all three
agree on what counts as "Senior" or "Entry".
"""

from __future__ import annotations

import re
from typing import Optional

LEVELS = ("intern", "entry", "mid", "senior", "staff", "principal", "manager", "director")

_LEVEL_WORDS = r"senior|sr\.?|junior|jr\.?|staff|principal|lead|intern|entry[- ]level|associate"


def core_title(title: str) -> str:
    """
    The role itself, without employer, dates or seniority:
    "Senior Data Engineer at Acme Health (2022-2025)" -> "Data Engineer".
    """
    t = re.sub(r"\(.*?\)", " ", title)
    t = re.split(r"\s+(?:at|@)\s+|\s+[-–—|]\s+|,\s*", t, maxsplit=1)[0]
    t = re.sub(rf"^(?:(?:{_LEVEL_WORDS})\s+)+", "", t.strip(), flags=re.I)
    t = re.sub(r"\s+(?:I{1,3}|IV|[1-4])$", "", t)
    return " ".join(t.split())


# A level number standing on its own: "Engineer II", "Engineer II, Ads", "Engineer 2 - Infra".
_NUM = r"(?=\s*(?:$|[,(\-–—|/]))"


def title_level(title: str) -> Optional[str]:
    """The level a job title states outright, or None if it doesn't say."""
    t = title.lower()
    if re.search(r"\bintern(ship)?\b", t):
        return "intern"
    if re.search(r"\b(vp|vice president|chief|head of|director)\b", t):
        return "director"
    if re.search(r"\b(engineering|people|team) manager\b|\bmanager,? (engineering|software)\b", t):
        return "manager"
    if re.search(r"\bprincipal\b|\bdistinguished\b", t):
        return "principal"
    if re.search(r"\bstaff\b", t):
        return "staff"
    if re.search(rf"\b(senior|sr\.?)\b|\blead\b|\b(iii|iv|3|4){_NUM}", t):
        return "senior"
    if re.search(rf"\b(junior|jr\.?|new grad(uate)?|entry[- ]level|early[- ]career|apprentice)\b|\b(i|1){_NUM}", t):
        return "entry"
    if re.search(rf"\b(ii|2){_NUM}", t):
        return "mid"
    return None
