"""Paper-engagement settings. Auto-approval is off unless the operator opts in.

``auto_approve`` is refused at load unless both the execution mode and the
engagement are ``paper``. Slippage defaults to 300 bps and stays configurable.
Position and exit limits are not stored here: they are the ``risk`` and
``exits`` sections.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Engagement = Literal["research", "paper"]


class PaperSettings(BaseModel):
    """Operator paper flags. Defaults keep the desk on the human approval path."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    engagement: Engagement = "research"
    auto_approve: bool = False
    max_slippage_bps: int = Field(default=300, ge=1, le=10_000)
    quote_max_age_s: float = Field(default=60.0, gt=0, le=300)


def paper_auto_refusal(mode: str, engagement: str, auto_approve: bool) -> str | None:
    """Why this combination cannot auto-approve, or None when it is paper-only and opted in.

    A false ``auto_approve`` is always allowed. A true flag is allowed only when
    the mode and the engagement are both ``paper``.
    """
    if not auto_approve:
        return None
    if mode == "paper" and engagement == "paper":
        return None
    return "paper.auto_approve is refused unless mode and engagement are paper"
