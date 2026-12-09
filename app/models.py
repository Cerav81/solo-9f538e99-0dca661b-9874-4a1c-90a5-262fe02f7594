"""Pydantic request/response schemas for the NOR flash controller service."""
from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, model_validator

# Default 64-byte prompt pattern used by the /docs "Try it out" example.
DEMO_AUDIO_HEX = (
    "404d5a6774818e9ba8b5c2cfdce9f603101d2a3744515e6b7885929facb9c6d3e0edfa07"
    "14212e3b4855626f7c8996a3b0bdcad7e4f1fe0b1825323f4c596673"
)


class SimRequest(BaseModel):
    """One playback+erase round.

    The 64-byte prompt is supplied either as ``audio_hex`` (128 hex chars,
    case-insensitive, whitespace allowed) or as ``audio`` (64 integers 0..255).
    Playback always starts at beat 0. ``erase_req_cycle`` is the beat at which
    the single erase request is pulsed (allowed window 0..31). ``reset_cycle``
    is the optional beat of a one-cycle synchronous reset.
    """

    audio_hex: Annotated[
        str | None,
        Field(
            default=DEMO_AUDIO_HEX,
            description="64 prompt bytes as hex (128 characters). Used if `audio` is omitted.",
            examples=[DEMO_AUDIO_HEX],
        ),
    ] = DEMO_AUDIO_HEX
    audio: Annotated[
        list[int] | None,
        Field(default=None, description="64 prompt byte values (0..255). Takes precedence over audio_hex."),
    ] = None
    erase_req_cycle: Annotated[
        int, Field(ge=0, le=31, description="Beat (0..31) of the single erase request.")
    ] = 12
    reset_cycle: Annotated[
        int | None, Field(default=None, ge=0, le=1000, description="Optional one-cycle sync reset beat.")
    ] = None
    max_cycles: Annotated[
        int, Field(default=320, ge=64, le=2000, description="Last cycle row to simulate/dump.")
    ] = 320

    @model_validator(mode="after")
    def _decode_audio(self) -> "SimRequest":
        if self.audio is not None:
            if len(self.audio) != 64:
                raise ValueError(f"audio must contain exactly 64 bytes, got {len(self.audio)}")
            if any(not (0 <= b <= 255) for b in self.audio):
                raise ValueError("audio bytes must be integers in [0,255]")
            self._audio_bytes = bytes(self.audio)  # type: ignore[attr-defined]
        else:
            if not self.audio_hex:
                raise ValueError("provide either audio or audio_hex")
            hexstr = "".join(self.audio_hex.split())
            if len(hexstr) != 128:
                raise ValueError(f"audio_hex must encode exactly 64 bytes (128 hex chars), got {len(hexstr)}")
            try:
                raw = bytes.fromhex(hexstr)
            except ValueError as exc:
                raise ValueError(f"audio_hex is not valid hex: {exc}") from exc
            self._audio_bytes = raw  # type: ignore[attr-defined]
        if self.reset_cycle is not None and self.reset_cycle > self.max_cycles:
            raise ValueError("reset_cycle must be <= max_cycles")
        return self

    def audio_bytes(self) -> bytes:
        return getattr(self, "_audio_bytes")


class HealthResponse(BaseModel):
    status: str
    compiled: bool
    tools: dict[str, str]
    repo_root: str


class SelftestResponse(BaseModel):
    all_passed: bool
    report: dict
