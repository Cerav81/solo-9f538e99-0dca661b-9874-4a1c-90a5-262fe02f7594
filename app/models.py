"""Pydantic request/response schemas for the NOR flash controller service."""
from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, model_validator

# Default 64-byte prompt pattern used by the /docs "Try it out" example.
DEMO_AUDIO_HEX = (
    "404d5a6774818e9ba8b5c2cfdce9f603101d2a3744515e6b7885929facb9c6d3e0edfa07"
    "14212e3b4855626f7c8996a3b0bdcad7e4f1fe0b1825323f4c596673"
)

# --- /simulate_update demo chain -----------------------------------------
# Factory initial prompt: bytes 0x10..0x4f (easy to recognise in traces).
DEMO_INITIAL_HEX = "".join(f"{(0x10 + i) & 0xFF:02x}" for i in range(64))
# Round 1 replacement: 0xa0..0xdf, with the power cut at request+60 — that
# lands mid audio-write (erase finishes ~+25, writes run +28..+91), so the
# pre-activation cut must leave the initial prompt as the played version.
DEMO_UPDATE1_HEX = "".join(f"{(0xA0 + i) & 0xFF:02x}" for i in range(64))
# Round 2 replacement: 0x20..0x5f, no offset -> cut after the success receipt;
# the committed new version must be played after reboot.
DEMO_UPDATE2_HEX = "".join(f"{(0x20 + i) & 0xFF:02x}" for i in range(64))


def decode_audio(audio: list[int] | None, audio_hex: str | None, field: str) -> bytes:
    """Decode a 64-byte prompt from integer list or hex string (list wins)."""
    if audio is not None:
        if len(audio) != 64:
            raise ValueError(f"{field} must contain exactly 64 bytes, got {len(audio)}")
        if any(not (0 <= b <= 255) for b in audio):
            raise ValueError(f"{field} bytes must be integers in [0,255]")
        return bytes(audio)
    if not audio_hex:
        raise ValueError(f"provide either {field} as audio or {field}_hex")
    hexstr = "".join(audio_hex.split())
    if len(hexstr) != 128:
        raise ValueError(f"{field}_hex must encode exactly 64 bytes (128 hex chars), got {len(hexstr)}")
    try:
        return bytes.fromhex(hexstr)
    except ValueError as exc:
        raise ValueError(f"{field}_hex is not valid hex: {exc}") from exc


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


class UpdateRoundRequest(BaseModel):
    """One audio-replacement round.

    The 64 new prompt bytes are supplied as ``audio_hex`` (128 hex chars) or
    ``audio`` (64 integers 0..255; takes precedence). ``power_off_after_req``
    is the beat offset *after the request pulse* at which power is cut:
    ``null`` means cut only after the single success receipt (i.e. after the
    new version is activated). A non-null value may land before or after the
    commit write; the simulation and auditor determine the resulting
    reboot-selected version from the actual flash trace.
    """

    audio_hex: Annotated[
        str | None,
        Field(default=DEMO_UPDATE1_HEX, description="64 replacement prompt bytes as hex (128 chars)."),
    ] = DEMO_UPDATE1_HEX
    audio: Annotated[
        list[int] | None,
        Field(default=None, description="64 replacement byte values (0..255). Takes precedence."),
    ] = None
    power_off_after_req: Annotated[
        int | None,
        Field(
            default=None,
            ge=0,
            le=20000,
            description="Cut power at request cycle + this offset; null = cut after success receipt.",
        ),
    ] = None

    @model_validator(mode="after")
    def _decode_round_audio(self) -> "UpdateRoundRequest":
        self._audio_bytes = decode_audio(self.audio, self.audio_hex, "round audio")  # type: ignore[attr-defined]
        return self

    def audio_bytes(self) -> bytes:
        return getattr(self, "_audio_bytes")


def _demo_rounds() -> list[UpdateRoundRequest]:
    """Default two-round chain shown in /docs: abort round 1 mid-write,
    commit round 2 and cut after its receipt."""
    return [
        UpdateRoundRequest(audio_hex=DEMO_UPDATE1_HEX, power_off_after_req=60),
        UpdateRoundRequest(audio_hex=DEMO_UPDATE2_HEX, power_off_after_req=None),
    ]


class UpdateSimulationRequest(BaseModel):
    """Full 64-byte prompt replacement scenario (new `/simulate_update`).

    Receives the factory/initial-install audio and at most two replacement
    rounds. The simulation runs initial power-on version selection + trial
    playback, then each round: request -> erase target bank -> write 64 bytes
    one per beat -> program the version record (activation) -> one success
    receipt -> power cut at the requested offset (or after the receipt) ->
    power-on A/B version selection -> trial playback, chained on the same
    persisted flash content.
    """

    initial_audio_hex: Annotated[
        str | None,
        Field(default=DEMO_INITIAL_HEX,
              description="Initial-install 64 prompt bytes as hex (128 chars).",
              examples=[DEMO_INITIAL_HEX]),
    ] = DEMO_INITIAL_HEX
    initial_audio: Annotated[
        list[int] | None,
        Field(default=None, description="Initial-install 64 byte values (0..255). Takes precedence."),
    ] = None
    rounds: list[UpdateRoundRequest] = Field(
        default_factory=_demo_rounds,
        max_length=2,
        description="0..2 replacement rounds, each with its own audio and power-off offset.",
    )
    max_cycles: Annotated[
        int | None,
        Field(default=None, ge=200, le=20000,
              description="Optional hard trace cap; the runner auto-sizes a sufficient bound."),
    ] = None

    @model_validator(mode="after")
    def _decode_initial(self) -> "UpdateSimulationRequest":
        self._initial_bytes = decode_audio(
            self.initial_audio, self.initial_audio_hex, "initial_audio"
        )  # type: ignore[attr-defined]
        return self

    def initial_bytes(self) -> bytes:
        return getattr(self, "_initial_bytes")


class HealthResponse(BaseModel):
    status: str
    compiled: bool
    update_compiled: bool = False
    tools: dict[str, str]
    repo_root: str


class SelftestResponse(BaseModel):
    all_passed: bool
    report: dict
