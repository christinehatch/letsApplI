"""
Recognise pages that a site served instead of the job posting: bot checks,
"you have been blocked", CAPTCHA walls. Such text must never be stored as a
posting, summarized, or used to replace a good saved summary.
"""

from __future__ import annotations

from typing import Optional

BLOCKED_PHRASES = (
    "sorry, you have been blocked",
    "you are unable to access",
    "performance & security by cloudflare",
    "performance and security by cloudflare",
    "performing security verification",
    "security service to protect against malicious bots",
    "checking your browser before accessing",
    "checking if the site connection is secure",
    "verify you are human",
    "attention required!",
    "cloudflare ray id",
    "why have i been blocked?",
    "enable javascript and cookies to continue",
    "please complete the security check",
)


def looks_blocked(text: Optional[str]) -> bool:
    """True when the text is a block or bot-check page rather than a posting."""
    if not text:
        return False
    lowered = text.lower()
    # A real posting is long; a challenge page is short and says one of these.
    return any(p in lowered for p in BLOCKED_PHRASES) and len(lowered) < 6000
