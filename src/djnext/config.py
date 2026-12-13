"""The few settings the mix points and hot cues need."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Config:
    bpm_tolerance: float = 0.06  # a typical controller's default tempo range
    allow_half_double: bool = False  # groovy techno: never mix 65 into 130
    skill: str = "beginner"  # "beginner" = shorter blends (max 16 bars), "advanced" = up to 32 bars
    max_play_seconds: float = 240.0  # play roughly this much of each track before mixing out
    mix_overlap_seconds: float = 30.0
