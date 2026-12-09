"""Independent invariant auditor for the nor_flash_ctrl cycle trace.

The Verilog testbench emits one CSV row per beat (see sim/tb_nor.v header).
This module decodes that trace and checks the exact contract from the task:

  * playback starts at beat 0; byte j is output at beat 8 + 4*j, in order,
    with the 64 supplied prompt bytes;
  * the read-ahead FIFO never holds more than 4 bytes;
  * reads happen only while the flash is idle or erase-suspended, at 1 byte
    per beat, and addresses are the consecutive prompt addresses;
  * one erase request at the requested beat e in [0,31]; erase accumulates
    24 work beats; >=4 beats after start/resume before suspend; suspend and
    resume each last 2 beats with no reads;
  * exactly one completion receipt, after erase done and within 64 beats of
    the request;
  * an optional synchronous reset at beat R cancels the round: everything
    returns to idle and no receipt is emitted afterwards (or at all if the
    reset precedes completion).

The checker is deliberately independent of the RTL scheduling policy: it only
looks at the recorded cycle-level behaviour.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

FS_IDLE, FS_ERASE, FS_SUSW, FS_SUSP, FS_RESW, FS_DONE = range(6)
ES_IDLE, ES_WAITFILL, ES_ERASE, ES_SUSW, ES_SUSP, ES_RESW, ES_DONE = range(7)

SLOT0 = 8
SLOT_STEP = 4
AUDIO_BYTES = 64
FIFO_DEPTH = 4
ACK_DEADLINE = 64
ERASE_WORK = 24
MIN_SEG = 4
TRANS_TICKS = 2
PROMPT_BASE = 0x000000
LOG_SECTOR_BASE = 0x100000


@dataclass
class Check:
    id: str
    title: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "ok": self.ok, "detail": self.detail}


def _h(s: str) -> int:
    return int(s or "0", 16)


def parse_rows(csv_text: str) -> list[dict[str, Any]]:
    import csv
    import io

    reader = csv.DictReader(io.StringIO(csv_text))
    rows: list[dict[str, Any]] = []
    for r in reader:
        rows.append(
            {
                "cycle": int(r["cycle"]),
                "rst": int(r["rst"]),
                "start": int(r["start"]),
                "erase_req": int(r["erase_req"]),
                "ers": int(r["ers"]),
                "sus": int(r["sus"]),
                "res": int(r["res"]),
                "rd": int(r["rd"]),
                "addr": _h(r["addr"]),
                "rdata": _h(r["rdata"]),
                "fstate": int(r["fstate"]),
                "ework": int(r["ework"]),
                "segwork": int(r["segwork"]),
                "trcnt": int(r["trcnt"]),
                "edone": int(r["edone"]),
                "estatus": int(r["estatus"]),
                "fifo_level": int(r["fifo_level"]),
                "sample_data": _h(r["sample_data"]),
                "sample_valid": int(r["sample_valid"]),
                "erase_ack": int(r["erase_ack"]),
                "play_done": int(r["play_done"]),
                "underrun": int(r["underrun"]),
                "tick": int(r["tick"]),
                "rd_issue": int(r["rd_issue"]),
                "ers_addr": _h(r["ers_addr"]),
            }
        )
    return rows


def _pulse_cycles(rows: list[dict[str, Any]], col: str) -> list[int]:
    return [r["cycle"] for r in rows if r[col] == 1]


def audit(
    rows: list[dict[str, Any]],
    audio: bytes,
    erase_cycle: int,
    reset_cycle: int | None = None,
) -> dict[str, Any]:
    checks: list[Check] = []

    def add(cid: str, title: str, ok: bool, detail: str = "") -> None:
        checks.append(Check(cid, title, bool(ok), detail))

    n = len(rows)
    by_cycle = {r["cycle"]: r for r in rows}

    req_cycles = _pulse_cycles(rows, "erase_req")
    ers_cycles = _pulse_cycles(rows, "ers")
    sus_cycles = _pulse_cycles(rows, "sus")
    res_cycles = _pulse_cycles(rows, "res")
    edone_cycles = _pulse_cycles(rows, "edone")
    ack_cycles = _pulse_cycles(rows, "erase_ack")
    sample_rows = [r for r in rows if r["sample_valid"] == 1]
    read_rows = [r for r in rows if r["rd"] == 1]

    # ---- scenario inputs -------------------------------------------------
    add(
        "req_window",
        "Erase request is a single pulse at the requested beat in [0,31]",
        req_cycles == [erase_cycle] and 0 <= erase_cycle <= 31,
        f"request pulses={req_cycles}, requested={erase_cycle}",
    )
    start_cycles = _pulse_cycles(rows, "start")
    add("start_beat0", "Playback start pulse at beat 0", start_cycles == [0], f"start pulses={start_cycles}")

    # ---- output samples --------------------------------------------------
    reset_mode = reset_cycle is not None
    if not reset_mode:
        expected_cycles = [SLOT0 + SLOT_STEP * j for j in range(AUDIO_BYTES)]
        got_cycles = [r["cycle"] for r in sample_rows]
        ok_cycles = got_cycles == expected_cycles
        bad = [
            (j, expected_cycles[j], got_cycles[j] if j < len(got_cycles) else None)
            for j in range(max(len(expected_cycles), len(got_cycles)))
            if j >= len(got_cycles) or got_cycles[j] != expected_cycles[j]
        ]
        add(
            "sample_schedule",
            "64 samples at beats 8+4j (first at 8, then every 4)",
            ok_cycles and len(sample_rows) == AUDIO_BYTES,
            f"got {len(sample_rows)} samples; mismatches={bad[:5]}",
        )
        mism = [
            (r["cycle"], j, r["sample_data"], audio[j])
            for j, r in enumerate(sample_rows)
            if j < AUDIO_BYTES and r["sample_data"] != audio[j]
        ]
        add(
            "sample_data",
            "Output samples equal the supplied 64 prompt bytes in order",
            len(mism) == 0 and len(sample_rows) == AUDIO_BYTES,
            f"data mismatches={mism[:5]}",
        )
        add("play_done", "play_done asserted after the last sample",
            any(r["play_done"] == 1 for r in rows),
            f"play_done rows={_pulse_cycles(rows, 'play_done')[:3]}")
    else:
        # Reset cancels the round: only slots strictly before R may appear and
        # they must follow the fixed schedule/prefix of the audio.
        pre = [r for r in sample_rows if r["cycle"] < reset_cycle]
        post = [r for r in sample_rows if r["cycle"] >= reset_cycle]
        expected_pre = [SLOT0 + SLOT_STEP * j for j in range(AUDIO_BYTES)
                        if SLOT0 + SLOT_STEP * j < reset_cycle]
        got_pre = [r["cycle"] for r in pre]
        sched_ok = got_pre == expected_pre
        data_bad = [
            (r["cycle"], r["sample_data"], audio[j])
            for j, r in enumerate(pre)
            if j < AUDIO_BYTES and r["sample_data"] != audio[j]
        ]
        add(
            "reset_samples_canceled",
            f"Reset at beat {reset_cycle} stops playback; pre-reset samples keep the schedule",
            sched_ok and not post and not data_bad,
            f"pre-reset samples={got_pre}; post-reset samples={[r['cycle'] for r in post]}; data_bad={data_bad[:3]}",
        )

    # ---- FIFO / underrun -------------------------------------------------
    lvl_bad = [r["cycle"] for r in rows if r["fifo_level"] > FIFO_DEPTH]
    add("fifo_depth", f"Read-ahead FIFO level never exceeds {FIFO_DEPTH}",
        not lvl_bad, f"cycles above depth={lvl_bad[:10]}")
    underrun_rows = [r["cycle"] for r in rows if r["underrun"] == 1]
    add("no_underrun", "No output-slot underrun / FIFO overflow flag",
        not underrun_rows, f"underrun flag rows={underrun_rows[:10]}")

    # ---- read legality and address stream -------------------------------
    illegal_reads = [
        r["cycle"] for r in read_rows
        if r["fstate"] not in (FS_IDLE, FS_SUSP)
    ]
    add("read_state_gate", "Reads only in idle or erase-suspended flash state",
        not illegal_reads, f"illegal read beats={illegal_reads[:10]}")

    addr_seq = [r["addr"] for r in read_rows]
    expected_addr = [PROMPT_BASE + k for k in range(len(read_rows))]
    # In a reset run the reads form the consecutive prefix delivered before
    # the reset; an R=0 reset (same beat as start) legitimately yields an
    # empty prefix. Full runs must contain all 64.
    addr_ok = addr_seq == expected_addr
    if not reset_mode:
        addr_ok = addr_ok and len(read_rows) == AUDIO_BYTES
    addr_bad = [
        (r["cycle"], hex(r["addr"]), hex(PROMPT_BASE + k))
        for k, r in enumerate(read_rows)
        if r["addr"] != PROMPT_BASE + k
    ]
    add(
        "read_address_sequence",
        ("Exactly 64 consecutive prompt byte addresses 0x0..0x3f, one per read beat"
         if not reset_mode else
         "Read addresses form the consecutive prompt prefix up to the reset"),
        addr_ok,
        f"read beats={len(read_rows)}; first addrs={[hex(a) for a in addr_seq[:6]]}; bad={addr_bad[:5]}",
    )
    rdata_bad = [
        (r["cycle"], hex(r["addr"]), hex(r["rdata"]), hex(audio[r["addr"] - PROMPT_BASE]))
        for r in read_rows
        if PROMPT_BASE <= r["addr"] < PROMPT_BASE + AUDIO_BYTES
        and r["rdata"] != audio[r["addr"] - PROMPT_BASE]
    ]
    add("read_data_matches_audio", "Every read beat returns the matching flash byte",
        not rdata_bad, f"mismatches={rdata_bad[:5]}")

    # ---- erase command / status protocol --------------------------------
    add("single_ers", "Exactly one erase-start command, targeting the log sector",
        (len(ers_cycles) == 1 and all(r["ers_addr"] == LOG_SECTOR_BASE for r in rows if r["ers"] == 1))
        or (reset_mode and reset_cycle is not None and len(ers_cycles) == 0),
        f"ers cycles={ers_cycles}; addrs={[hex(r['ers_addr']) for r in rows if r['ers']]}")

    # Suspend acceptance: a sus pulse at row s is sampled at edge s+1; if the
    # model enters FS_SUSW at row s+1 then segwork recorded at row s must be
    # >= MIN_SEG (the model enforces the rule).
    sus_viol: list[int] = []
    sus_episodes: list[dict[str, Any]] = []
    for s in sus_cycles:
        nxt = by_cycle.get(s + 1)
        cur = by_cycle.get(s)
        accepted = nxt is not None and nxt["fstate"] == FS_SUSW
        if accepted and cur is not None and cur["segwork"] < MIN_SEG:
            sus_viol.append(s)
        sus_episodes.append(
            {"sus_pulse": s, "accepted": accepted, "segwork_at_pulse": cur["segwork"] if cur else None}
        )
    add("min_segment_4", "Suspend accepted only after >=4 erase beats since start/resume",
        not sus_viol, f"violations={sus_viol}; episodes={sus_episodes}")

    # Transition durations: every FS_SUSW / FS_RESW run must be exactly 2 rows.
    def runs_of(state: int) -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        start = None
        prev = None
        for r in rows:
            if r["fstate"] == state:
                if start is None:
                    start = r["cycle"]
                prev = r["cycle"]
            else:
                if start is not None:
                    out.append((start, prev))
                    start = None
        if start is not None:
            out.append((start, prev))
        return out

    susw_runs = runs_of(FS_SUSW)
    resw_runs = runs_of(FS_RESW)

    def duration_violations(state: int, successor: int, runs: list[tuple[int, int]]) -> list[tuple[int, int]]:
        bad: list[tuple[int, int]] = []
        for a, b in runs:
            nxt = by_cycle.get(b + 1)
            # Enforce the 2-beat length only for transitions that completed
            # naturally (followed by their successor state). A run cut short
            # by the synchronous reset returning the flash to IDLE is expected.
            if nxt is not None and nxt["fstate"] == successor:
                if b - a + 1 != TRANS_TICKS:
                    bad.append((a, b))
        return bad

    susw_bad = duration_violations(FS_SUSW, FS_SUSP, susw_runs)
    resw_bad = duration_violations(FS_RESW, FS_ERASE, resw_runs)
    add("suspend_resume_2beats", "Suspend and resume transitions each last exactly 2 beats",
        not susw_bad and not resw_bad,
        f"SUSW runs={susw_runs} bad={susw_bad}; RESW runs={resw_runs} bad={resw_bad}")

    # No reads inside any transition / active-erase run (covered by state gate
    # above; add explicit counts for the report).
    blocked_reads = [r["cycle"] for r in read_rows if r["fstate"] in (FS_ERASE, FS_SUSW, FS_RESW)]
    add("no_read_during_erase_transitions", "No read accepted during erase/suspend/resume",
        not blocked_reads, f"blocked-state reads={blocked_reads[:10]}")

    # Erase work accumulation: ework reaches 24 exactly at completion and is
    # monotone non-decreasing while a round is running. In a reset run the
    # synchronous reset clears the counter at R, so audit only the pre-reset
    # window for monotonicity.
    pre_rows = [r for r in rows if not reset_mode or reset_cycle is None or r["cycle"] < reset_cycle]
    ework_series = [r["ework"] for r in pre_rows]
    ework_max = max((r["ework"] for r in rows), default=0)
    ework_monotone = all(ework_series[i + 1] >= ework_series[i] for i in range(len(ework_series) - 1))
    completed = len(edone_cycles) == 1 and ework_max == ERASE_WORK
    if reset_mode and reset_cycle is not None and not any(c < reset_cycle for c in edone_cycles):
        add("erase_aborted_by_reset",
            "Erase had not completed before reset; work count stays <24 and model returns to idle",
            not completed and ework_monotone,
            f"max ework={ework_max}; edone={edone_cycles}; reset={reset_cycle}")
    else:
        add("erase_work_24", "Erase accumulates exactly 24 work beats and reaches 24 at done",
            completed and ework_monotone,
            f"max ework={ework_max}; edone cycles={edone_cycles}; monotone={ework_monotone}")

    # Each resume restarts the segment counter (segwork drops to 0 in RESW /
    # ERASE after a res pulse).
    seg_reset_bad: list[int] = []
    for rc in res_cycles:
        window = [by_cycle[c] for c in range(rc, min(n, rc + 5)) if c in by_cycle]
        if not any(r["segwork"] == 0 for r in window):
            seg_reset_bad.append(rc)
    add("seg_counter_restarts", "Segment work counter restarts after each resume",
        not seg_reset_bad, f"res pulses={res_cycles}; reset-not-seen={seg_reset_bad}")

    # ---- receipt ----------------------------------------------------------
    if reset_mode and reset_cycle is not None:
        acks_before_reset = [a for a in ack_cycles if a < reset_cycle]
        acks_after_reset = [a for a in ack_cycles if a >= reset_cycle]
        if acks_before_reset:
            add("single_ack", "Exactly one completion receipt before the late reset",
                len(ack_cycles) == 1 and not acks_after_reset, f"ack cycles={ack_cycles}")
            a = acks_before_reset[0]
            add("ack_after_done", "Receipt is raised only after erase completion",
                bool(edone_cycles) and a > edone_cycles[0],
                f"edone={edone_cycles}; ack={a}")
            add("ack_deadline_64", "Receipt within 64 beats after the request",
                1 <= a - erase_cycle <= ACK_DEADLINE,
                f"request={erase_cycle}, ack={a}, latency={a - erase_cycle} beats (limit {ACK_DEADLINE})")
        else:
            add("reset_cancels_receipt", "Reset before erase completion suppresses the receipt",
                ack_cycles == [], f"ack cycles={ack_cycles}")
    else:
        add("single_ack", "Exactly one completion receipt",
            len(ack_cycles) == 1, f"ack cycles={ack_cycles}")
        if ack_cycles:
            a = ack_cycles[0]
            latency = a - erase_cycle
            add("ack_after_done", "Receipt is raised only after erase completion",
                bool(edone_cycles) and a > edone_cycles[0],
                f"edone={edone_cycles}; ack={a}")
            add("ack_deadline_64", "Receipt within 64 beats after the request",
                1 <= latency <= ACK_DEADLINE,
                f"request={erase_cycle}, ack={a}, latency={latency} beats (limit {ACK_DEADLINE})")

    # ---- reset return-to-idle --------------------------------------------
    if reset_mode:
        r = reset_cycle  # type: ignore[assignment]
        rr = by_cycle.get(r)
        add("reset_pulse", "Reset is asserted on the requested beat row",
            rr is not None and rr["rst"] == 1, f"row {r} rst={rr['rst'] if rr else None}")
        after = [x for x in rows if x["cycle"] > r]
        idle_bad = [
            x["cycle"] for x in after
            if x["estatus"] != ES_IDLE or x["fstate"] != FS_IDLE
            or x["sample_valid"] == 1 or x["erase_ack"] == 1 or x["tick"] != 0
        ]
        add("reset_returns_idle", "After reset both playback and erase are idle and stay idle",
            not idle_bad, f"non-idle post-reset rows={idle_bad[:10]}")
        # The reset row itself must not emit a sample or ack.
        add("reset_row_clean", "Reset beat row emits no sample/ack",
            rr is not None and rr["sample_valid"] == 0 and rr["erase_ack"] == 0,
            f"row {r} sample_valid={rr['sample_valid'] if rr else None} ack={rr['erase_ack'] if rr else None}")

    passed = all(c.ok for c in checks)

    # ---- human/API-friendly event extraction -----------------------------
    transitions: list[dict[str, Any]] = []
    prev = None
    for r in rows:
        if r["fstate"] != prev:
            transitions.append({"cycle": r["cycle"], "fstate": r["fstate"],
                                "ework": r["ework"], "segwork": r["segwork"]})
            prev = r["fstate"]

    samples = [
        {"idx": j, "cycle": r["cycle"], "data": r["sample_data"], "hex": f"{r['sample_data']:02x}"}
        for j, r in enumerate(sample_rows)
    ]
    reads = [
        {"cycle": r["cycle"], "addr": r["addr"], "addr_hex": f"0x{r['addr']:06x}",
         "data": r["rdata"], "hex": f"{r['rdata']:02x}", "fstate": r["fstate"]}
        for r in read_rows
    ]

    return {
        "passed": passed,
        "checks": [c.to_dict() for c in checks],
        "summary": {
            "cycles": n,
            "samples_total": len(sample_rows),
            "reads_total": len(read_rows),
            "request_cycle": erase_cycle,
            "reset_cycle": reset_cycle,
            "ers_cycles": ers_cycles,
            "sus_cycles": sus_cycles,
            "res_cycles": res_cycles,
            "edone_cycles": edone_cycles,
            "ack_cycles": ack_cycles,
            "ack_latency": (ack_cycles[0] - erase_cycle) if ack_cycles else None,
            "fstate_transitions": transitions,
            "max_fifo_level": max((r["fifo_level"] for r in rows), default=0),
        },
        "samples": samples,
        "reads": reads,
        "trace": rows,
    }
