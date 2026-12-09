"""Independent invariant auditor for the prompt-replacement update trace.

The new `POST /simulate_update` scenario runs one Icarus simulation covering
the initial power-on trial, up to two replacement rounds (each with an
optional request-relative power cut), power restoration and a trial playback
after every reboot. This module decodes `trace.csv` (see sim/tb_update.v) and
audits the contract from the task statement without trusting the RTL:

  * every trial session outputs exactly 64 bytes at local beats 8+4j in order,
    with the depth-4 read-ahead FIFO never exceeding 4 and no underrun;
  * the two 4 KiB banks (0x000000 / 0x001000) hold audio[64] @0 and a version
    record @0x40; all accesses stay inside those two sectors;
  * each round erases its inactive target with the original 24-work-beat
    timing, then programs 64 audio bytes one per beat in order and finally the
    version record (the activation/commit write);
  * flash bits only clear (NOR 1->0): the auditor replays every erase/write
    command into a software flash image and compares every read against it;
  * a power cut at request+off (or after the receipt when off is null) is
    reproduced at the exact row; completed erase/writes persist;
  * on every reboot the RTL's bank/version choice and the 64 trial samples
    equal the selection rule applied to the replayed flash image: a cut
    before commit replays the last activated complete prompt; a cut after
    commit plays the complete new version;
  * exactly one `activate` pulse and one success `update_ack` per committed
    round, strictly ordered after the commit write; rounds cut before commit
    produce neither event.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Any

# Flash model states (flash_defs.vh).
FS_IDLE, FS_ERASE, FS_SUSW, FS_SUSP, FS_RESW = 0, 1, 2, 3, 4

# Controller phases (update_defs.vh) — used only for debug sanity.
US_POR, US_SEL_A, US_SEL_AC, US_SEL_B, US_SEL_BC, US_DECIDE, US_PLAY = range(7)
US_ERASE, US_WRITE, US_COMMIT, US_COM_WAIT, US_ACT, US_DONE = range(7, 13)

SLOT0 = 8
SLOT_STEP = 4
AUDIO_BYTES = 64
FIFO_DEPTH = 4
ERASE_WORK = 24

SEC_A_BASE = 0x000000
SEC_B_BASE = 0x001000
SECTOR_SIZE = 4096
FLASH_SPAN = 2 * SECTOR_SIZE          # 0x2000: exactly two 4 KiB sectors
REC_OFF = 0x40
REC_ERASED = 0xFF
VER_INIT = 1

POWEROFF_LEN = 6
POST_ACK_CUT_DLY = 3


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


def parse_update_rows(csv_text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(csv_text))
    rows: list[dict[str, Any]] = []
    for r in reader:
        rows.append(
            {
                "cycle": int(r["cycle"]),
                "pwr": int(r["pwr"]),
                "rst": int(r["rst"]),
                "sched_phase": int(r["sched_phase"]),
                "upd_req": int(r["upd_req"]),
                "host_valid": int(r["host_valid"]),
                "host_ready": int(r["host_ready"]),
                "host_data": _h(r["host_data"]),
                "ers": int(r["ers"]),
                "ers_addr": _h(r["ers_addr"]),
                "sus": int(r["sus"]),
                "res": int(r["res"]),
                "edone": int(r["edone"]),
                "fstate": int(r["fstate"]),
                "ework": int(r["ework"]),
                "segwork": int(r["segwork"]),
                "wr": int(r["wr"]),
                "waddr": _h(r["waddr"]),
                "wdata": _h(r["wdata"]),
                "rd": int(r["rd"]),
                "addr": _h(r["addr"]),
                "rdata": _h(r["rdata"]),
                "can_rd": int(r["can_rd"]),
                "ustatus": int(r["ustatus"]),
                "sel_bank": int(r["sel_bank"]),
                "sel_gen": _h(r["sel_gen"]),
                "ready": int(r["ready"]),
                "ready_ev": int(r["ready_ev"]),
                "trial_start": int(r["trial_start"]),
                "fifo_level": int(r["fifo_level"]),
                "sample_data": _h(r["sample_data"]),
                "sample_valid": int(r["sample_valid"]),
                "play_done": int(r["play_done"]),
                "underrun": int(r["underrun"]),
                "tick": int(r["tick"]),
                "activate": int(r["activate"]),
                "update_ack": int(r["update_ack"]),
                "wr_count": int(r["wr_count"]),
            }
        )
    return rows


def _pulse_cycles(rows: list[dict[str, Any]], col: str) -> list[int]:
    return [r["cycle"] for r in rows if r[col] == 1]


def _outage_runs(rows: list[dict[str, Any]]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start = None
    prev = None
    for r in rows:
        down = r["pwr"] == 0 or r["rst"] == 1
        if down:
            if start is None:
                start = r["cycle"]
            prev = r["cycle"]
        elif start is not None:
            runs.append((start, prev))
            start = None
    if start is not None:
        runs.append((start, prev))  # type: ignore[arg-type]
    return runs


def _select_bank(mem: bytearray) -> tuple[int, int]:
    """Same selection rule as voice_update_ctrl US_DECIDE."""
    rec_a = mem[SEC_A_BASE + REC_OFF]
    rec_b = mem[SEC_B_BASE + REC_OFF]
    a_valid = rec_a != REC_ERASED
    b_valid = rec_b != REC_ERASED
    if a_valid and b_valid:
        if rec_b > rec_a:
            return 1, rec_b
        return 0, rec_a
    if b_valid:
        return 1, rec_b
    return 0, rec_a if a_valid else VER_INIT


def audit_update(
    rows: list[dict[str, Any]],
    initial_audio: bytes,
    rounds: list[tuple[bytes, int | None]],
) -> dict[str, Any]:
    checks: list[Check] = []

    def add(cid: str, title: str, ok: bool, detail: str = "") -> None:
        checks.append(Check(cid, title, bool(ok), detail))

    n_rounds = len(rounds)
    by_cycle = {r["cycle"]: r for r in rows}

    req_cycles = _pulse_cycles(rows, "upd_req")
    ers_cycles = _pulse_cycles(rows, "ers")
    edone_cycles = _pulse_cycles(rows, "edone")
    act_cycles = _pulse_cycles(rows, "activate")
    ack_cycles = _pulse_cycles(rows, "update_ack")
    ready_cycles = _pulse_cycles(rows, "ready_ev")
    trial_cycles = _pulse_cycles(rows, "trial_start")
    sample_rows = [r for r in rows if r["sample_valid"] == 1]
    read_rows = [r for r in rows if r["rd"] == 1]
    wr_rows = [r for r in rows if r["wr"] == 1]
    outages = _outage_runs(rows)

    # ------------------------------------------------------------------
    # Independent flash replay (NOR 1->0 + sector erase timing results).
    # Row convention: a command pulse visible in row w is sampled at edge
    # w+1; a write from row w is applied when processing row w+1 only if
    # that row is not a reset/power-cut row. An edone row carries the
    # sector-fill result of the completion edge.
    # ------------------------------------------------------------------
    mem = bytearray(b"\xff" * FLASH_SPAN)
    mem[0:AUDIO_BYTES] = initial_audio
    mem[SEC_A_BASE + REC_OFF] = VER_INIT

    read_checks: list[tuple[int, int, int]] = []   # (cycle, actual, expected)
    boot_snapshots: dict[int, dict[str, Any]] = {}
    last_ers_base = SEC_A_BASE
    prev_wr: tuple[int, int] | None = None

    for r in rows:
        c = r["cycle"]
        if prev_wr is not None and r["rst"] == 0:
            a, d = prev_wr
            mem[a] = mem[a] & d
        if r["edone"] == 1:
            base = last_ers_base
            mem[base:base + SECTOR_SIZE] = b"\xff" * SECTOR_SIZE
        if r["rd"] == 1:
            read_checks.append((c, r["rdata"], mem[r["addr"]]))
        if r["trial_start"] == 1:
            bank, gen = _select_bank(mem)
            boot_snapshots[c] = {
                "bank": bank,
                "gen": gen,
                "rec_a": mem[SEC_A_BASE + REC_OFF],
                "rec_b": mem[SEC_B_BASE + REC_OFF],
                "audio_a": bytes(mem[SEC_A_BASE:SEC_A_BASE + AUDIO_BYTES]),
                "audio_b": bytes(mem[SEC_B_BASE:SEC_B_BASE + AUDIO_BYTES]),
            }
        if r["ers"] == 1:
            last_ers_base = r["ers_addr"]
        prev_wr = (r["waddr"], r["wdata"]) if r["wr"] == 1 else None

    # ------------------------------------------------------------------
    # Scenario shape / power timing.
    # ------------------------------------------------------------------
    add(
        "round_count",
        "Trace contains one request pulse per supplied round (0..2)",
        len(req_cycles) == n_rounds and n_rounds <= 2,
        f"supplied rounds={n_rounds}, request pulses={req_cycles}",
    )
    add(
        "power_outage_count",
        "Every round ends in one power-outage window; initial boot has none",
        len(outages) == n_rounds,
        f"outages={outages}",
    )

    round_reports: list[dict[str, Any]] = []
    session_reports: list[dict[str, Any]] = []

    # Sessions: initial trial (trial_cycles[0]) + one after each outage.
    session_starts = trial_cycles
    add(
        "trial_count",
        "One trial playback starts at initial power-on and after every reboot",
        len(session_starts) == n_rounds + 1,
        f"trial_start cycles={session_starts}",
    )

    # ------------------------------------------------------------------
    # Per-round power timing + event windows.
    # ------------------------------------------------------------------
    for i, (audio, off) in enumerate(rounds):
        q = req_cycles[i] if i < len(req_cycles) else None
        rep: dict[str, Any] = {
            "index": i + 1,
            "audio_hex": audio.hex(),
            "power_off_after_req": off,
            "req_cycle": q,
        }
        # Match this round to its outage (start >= q; off=0 shares q).
        out = next((o for o in outages if q is not None and o[0] >= q), None)
        p_start = out[0] if out else None
        p_end = out[1] if out else None
        rep["power_off_cycle"] = p_start
        rep["power_off_end_cycle"] = p_end
        rep["power_off_length"] = (p_end - p_start + 1) if out else None
        # First row after the outage window where rst is deasserted (the
        # power-restoration / power-on-reset release cycle).
        rep["power_restore_cycle"] = (p_end + 1) if out else None

        if q is not None and off is not None:
            timing_ok = p_start == q + off
            add(
                f"power_off_offset_r{i+1}",
                f"Round {i+1}: power cut exactly at request+{off} (row {q}+{off})",
                timing_ok,
                f"req={q}, requested offset={off}, actual cut row={p_start}",
            )
        elif q is not None:
            # off is None -> cut after the success receipt.
            win_acks = [a for a in ack_cycles if q <= a and (p_start is None or a < p_start)]
            add(
                f"power_off_after_ack_r{i+1}",
                f"Round {i+1}: with no offset, power is cut only after the success receipt",
                len(win_acks) == 1 and p_start is not None and p_start > win_acks[0],
                f"acks in window={win_acks}, cut={p_start}",
            )

        if out is not None:
            len_ok = (p_end - p_start + 1) == POWEROFF_LEN
            pwr_down = all(
                by_cycle[c]["pwr"] == 0 and by_cycle[c]["rst"] == 1
                for c in range(p_start, p_end + 1) if c in by_cycle
            )
            add(
                f"outage_window_r{i+1}",
                f"Round {i+1}: outage is a {POWEROFF_LEN}-beat pwr=0/rst=1 window",
                len_ok and pwr_down,
                f"window=({p_start},{p_end}) length={p_end-p_start+1 if out else None}",
            )

        # Events inside [q, cut].
        window_end = p_start if p_start is not None else (rows[-1]["cycle"] if rows else 0)
        in_win = [r for r in rows if q is not None and q <= r["cycle"] <= window_end]
        ers_win = [r for r in in_win if r["ers"] == 1]
        edone_win = [r["cycle"] for r in in_win if r["edone"] == 1]
        act_win = [r["cycle"] for r in in_win if r["activate"] == 1]
        ack_win = [r["cycle"] for r in in_win if r["update_ack"] == 1]
        wr_win = [r for r in in_win if r["wr"] == 1]

        ers_cycle = ers_win[0]["cycle"] if ers_win else None
        ers_addr = ers_win[0]["ers_addr"] if ers_win else None
        rep["erase"] = {
            "ers_cycle": ers_cycle,
            "ers_addr_hex": f"0x{ers_addr:06x}" if ers_addr is not None else None,
            "edone_cycles": edone_win,
        }

        # Target bank is the sector erased this round.
        target_base = ers_addr if ers_addr in (SEC_A_BASE, SEC_B_BASE) else None
        rep["target_bank"] = "A" if target_base == SEC_A_BASE else ("B" if target_base == SEC_B_BASE else None)
        rep["target_base_hex"] = f"0x{target_base:06x}" if target_base is not None else None

        audio_wrs = [
            {"cycle": r["cycle"], "addr": r["waddr"], "hex": f"{r['wdata']:02x}"}
            for r in wr_win
            if target_base is not None and target_base <= r["waddr"] < target_base + AUDIO_BYTES
        ]
        commit_wrs = [
            {"cycle": r["cycle"], "addr": r["waddr"], "version": r["wdata"]}
            for r in wr_win
            if target_base is not None and r["waddr"] == target_base + REC_OFF
        ]
        rep["writes"] = audio_wrs
        rep["write_count"] = len(audio_wrs)
        rep["commit"] = commit_wrs[0] if commit_wrs else None
        rep["activate_cycle"] = act_win[0] if act_win else None
        rep["ack_cycle"] = ack_win[0] if ack_win else None

        # Classification of where the cut landed.
        cw = commit_wrs[0]["cycle"] if commit_wrs else None
        if not edone_win:
            classification = "cut_during_erase"
        elif len(audio_wrs) == 0:
            classification = "cut_after_erase_before_write"
        elif len(audio_wrs) < AUDIO_BYTES or cw is None:
            classification = "cut_during_audio_write"
        else:
            classification = "activated_before_cut" if act_win else "commit_not_yet_effective"
        rep["cut_classification"] = classification

        # Ordering / receipt checks for this round.
        rep["activation_pulsed"] = bool(act_win)
        rep["receipt_delivered"] = bool(ack_win)
        prev_gen_here = boot_snapshots[trial_cycles[i]]["gen"] if i < len(trial_cycles) else VER_INIT
        expected_ver_here = (prev_gen_here or VER_INIT) + 1
        if cw is not None and act_win and ack_win:
            a = act_win[0]
            k = ack_win[0]
            order_ok = cw < a < k and len(act_win) == 1 and len(ack_win) == 1 and (p_start is None or k < p_start)
            add(
                f"commit_activation_ack_order_r{i+1}",
                f"Round {i+1}: commit write -> activate -> exactly one ack before power cut",
                order_ok,
                f"commit={cw}, activate={a}, ack={k}, cut={p_start}",
            )
        elif act_win and not ack_win:
            # Activation pulse landed (the commit record is now persistent),
            # but the one-cycle ack is due on the very next row which is the
            # power-cut row: power loss legitimately suppresses the receipt.
            a = act_win[0]
            ack_due = a + 1
            preempted = p_start is not None and p_start <= ack_due
            next_t = trial_cycles[i + 1] if i + 1 < len(trial_cycles) else None
            snap_next = boot_snapshots.get(next_t) if next_t is not None else None
            target_sel = 1 if target_base == SEC_B_BASE else 0
            persisted_new = bool(
                snap_next and snap_next["bank"] == target_sel
                and snap_next["gen"] == expected_ver_here
            )
            add(
                f"ack_preempted_by_cut_r{i+1}",
                f"Round {i+1}: activation persisted but the ack beat coincides with the power cut",
                preempted and persisted_new,
                f"activate={a}, ack due={ack_due}, cut={p_start}; "
                f"reboot selection={None if snap_next is None else (snap_next['bank'], snap_next['gen'])}",
            )
        else:
            add(
                f"no_receipt_before_activation_r{i+1}",
                f"Round {i+1}: cut before activation completes -> no activate/ack in the round window",
                len(act_win) == 0 and len(ack_win) == 0,
                f"classification={classification}, activate={act_win}, ack={ack_win}",
            )
        round_reports.append(rep)

    # ------------------------------------------------------------------
        # Erase timing / target bank / write stream checks (per round).
    for i, (audio, off) in enumerate(rounds):
        rep = round_reports[i]
        q = rep["req_cycle"]
        p_start = rep["power_off_cycle"]
        target_base = (SEC_A_BASE if rep["target_bank"] == "A"
                       else SEC_B_BASE if rep["target_bank"] == "B" else None)
        ers_in_window = [c for c in ers_cycles
                         if q is not None and q <= c <= (p_start if p_start is not None else rows[-1]["cycle"])]

        if p_start is not None and q is not None and p_start <= q:
            # Cut on the request beat itself: the synchronous reset has
            # priority and no erase command may be issued.
            add(
                f"erase_not_started_r{i+1}",
                f"Round {i+1}: power cut at the request beat cancels before any erase",
                ers_in_window == [] and rep["erase"]["edone_cycles"] == [],
                f"ers in window={ers_in_window}, edone={rep['erase']['edone_cycles']}",
            )
        else:
            add(
                f"single_erase_r{i+1}",
                f"Round {i+1}: exactly one erase command to the inactive voice bank",
                len(ers_in_window) == 1 and ers_in_window[0] == q and target_base is not None,
                f"ers cycles in window={ers_in_window}, req={q}, target={rep['target_base_hex']}",
            )

        # 24-work-beat accumulation reaches exactly 24 at completion. Rows
        # asserted rst=1 (the cut row itself) clear the model counter, so the
        # accumulation audit only counts powered rows in the window.
        ed = rep["erase"]["edone_cycles"]
        series_end = ed[0] if ed else (p_start if p_start is not None else rows[-1]["cycle"])
        ework_series = [
            r["ework"] for r in rows
            if q is not None and q <= r["cycle"] <= series_end and r["rst"] == 0
        ]
        monotone = all(ework_series[j + 1] >= ework_series[j] for j in range(len(ework_series) - 1))
        if ed:
            add(
                f"erase_24_work_r{i+1}",
                f"Round {i+1}: erase accumulates 24 work beats and pulses edone once",
                len(ed) == 1 and max((by_cycle[c]["ework"] for c in range(q, ed[0] + 1) if c in by_cycle), default=0) == ERASE_WORK
                and monotone,
                f"edone={ed}, max ework={max(ework_series, default=0)}",
            )
        else:
            add(
                f"erase_aborted_r{i+1}",
                f"Round {i+1}: power cut aborts erase before the 24-work completion",
                max(ework_series, default=0) < ERASE_WORK and monotone,
                f"max ework before cut={max(ework_series, default=0)}",
            )

        # Audio write stream: consecutive addresses, exact bytes, one/cycle.
        aw = rep["writes"]
        full_stream = len(aw) == AUDIO_BYTES
        if full_stream:
            cycles = [w["cycle"] for w in aw]
            addrs = [w["addr"] for w in aw]
            data = [int(w["hex"], 16) for w in aw]
            expected_cycles_consec = cycles == list(range(cycles[0], cycles[0] + AUDIO_BYTES)) if cycles else False
            addr_ok = addrs == [target_base + j for j in range(AUDIO_BYTES)]
            data_ok = data == list(audio)
            add(
                f"write_stream_r{i+1}",
                f"Round {i+1}: 64 audio bytes programmed in order, consecutive beats, one byte/beat",
                expected_cycles_consec and addr_ok and data_ok,
                f"writes={len(aw)}, consecutive={expected_cycles_consec}, addr_ok={addr_ok}, data_ok={data_ok}; "
                f"first={aw[0] if aw else None}, last={aw[-1] if aw else None}",
            )
        else:
            # Partial stream after a cut: every completed write still matches
            # the requested prefix at the correct consecutive addresses.
            cycles = [w["cycle"] for w in aw]
            addrs = [w["addr"] for w in aw]
            data = [int(w["hex"], 16) for w in aw]
            prefix_ok = (
                len(aw) < AUDIO_BYTES
                and (not cycles or cycles == list(range(cycles[0], cycles[0] + len(aw))))
                and addrs == [target_base + j for j in range(len(aw))]
                and data == list(audio[:len(aw)])
            )
            add(
                f"partial_write_prefix_r{i+1}",
                f"Round {i+1}: writes completed before the cut are the correct ordered prefix",
                prefix_ok,
                f"completed writes={len(aw)}, classification={rep['cut_classification']}",
            )

        # Commit record right after the audio stream with generation+1. It is
        # required when all 64 audio bytes were programmed and the cut does not
        # preempt the commit-issue row itself.
        commit = rep["commit"]
        prev_gen = boot_snapshots[trial_cycles[i]]["gen"] if i < len(trial_cycles) else VER_INIT
        expected_ver = (prev_gen or VER_INIT) + 1
        commit_due = (aw[-1]["cycle"] + 1) if aw else None
        commit_preempted = (
            commit is None and full_stream and commit_due is not None
            and p_start is not None and p_start <= commit_due
        )
        if commit is not None:
            add(
                f"commit_record_r{i+1}",
                f"Round {i+1}: version record @0x40 written after audio with generation {expected_ver}",
                commit["addr"] == target_base + REC_OFF
                and commit["version"] == expected_ver
                and (not aw or commit["cycle"] == aw[-1]["cycle"] + 1),
                f"commit={commit}, expected version={expected_ver}, previous selected gen={prev_gen}",
            )
        elif commit_preempted:
            add(
                f"commit_preempted_r{i+1}",
                f"Round {i+1}: cut on the commit-write beat itself -> no activation record issued",
                True,
                f"last audio write={aw[-1]['cycle']}, commit due={commit_due}, cut={p_start}",
            )
        else:
            add(
                f"no_commit_when_aborted_r{i+1}",
                f"Round {i+1}: cut during audio write -> no activation record is programmed",
                commit is None,
                f"completed audio writes={len(aw)}, commit={commit}",
            )

        # Write legality: every wr row happens while the model is IDLE.
        illegal_wr = [
            r["cycle"] for r in wr_rows
            if q is not None and q <= r["cycle"] <= (rep["power_off_cycle"] or rows[-1]["cycle"])
            and r["fstate"] not in (FS_IDLE,)
        ]
        add(f"write_state_gate_r{i+1}", f"Round {i+1}: byte writes occur only in flash IDLE",
            not illegal_wr, f"non-IDLE write rows={illegal_wr[:8]}")

    # ------------------------------------------------------------------
    # Sessions / trial playback + power-fail selection semantics.
    # ------------------------------------------------------------------
    # Build session reports from trial_start cycles and boot snapshots.
    for s, t in enumerate(session_starts):
        snap = boot_snapshots.get(t, {})
        next_t = session_starts[s + 1] if s + 1 < len(session_starts) else len(rows) + 1
        grp = [r for r in sample_rows if t <= r["cycle"] < next_t]
        expected_cycles = [SLOT0 + SLOT_STEP * j for j in range(AUDIO_BYTES)]
        got_cycles = [r["cycle"] - t for r in grp]
        got_data = [r["sample_data"] for r in grp]
        expected_audio = (
            initial_audio if s == 0
            else (rounds[s - 1][0] if round_reports[s - 1]["cut_classification"] == "activated_before_cut"
                  else None)
        )
        # The emulator snapshot is the authoritative expected content; the
        # request audio comparison below cross-checks the classification.
        snap_audio = snap.get("audio_a" if snap.get("bank") == 0 else "audio_b")
        # The restore row is the first non-reset row after the corresponding
        # outage; the initial session starts at cycle 0 after the TB's
        # two-edge initial reset.
        if s == 0:
            restore_cycle = 0
        elif s - 1 < len(outages):
            restore_cycle = outages[s - 1][1] + 1
        else:
            restore_cycle = None
        sess = {
            "index": s,
            "kind": "initial_install" if s == 0 else f"after_round_{s}",
            "power_restore_cycle": restore_cycle,
            "trial_start_cycle": t,
            "ready_cycle": next((c for c in ready_cycles if abs(c - t) <= 1), t),
            "selected_bank": "A" if snap.get("bank") == 0 else "B",
            "selected_version": snap.get("gen"),
            "record_a": snap.get("rec_a"),
            "record_b": snap.get("rec_b"),
            "samples": [
                {"idx": j, "cycle": r["cycle"], "local_cycle": r["cycle"] - t,
                 "data": r["sample_data"], "hex": f"{r['sample_data']:02x}"}
                for j, r in enumerate(grp)
            ],
            "schedule_ok": got_cycles == expected_cycles and len(grp) == AUDIO_BYTES,
            "data_ok_emulator": got_data == list(snap_audio) if snap_audio is not None else False,
        }
        session_reports.append(sess)

        add(
            f"trial_schedule_s{s}",
            f"Session {s} ({sess['kind']}): 64 samples at local beats 8+4j",
            sess["schedule_ok"],
            f"got {len(grp)} samples; local cycles={got_cycles[:4]}..{got_cycles[-3:] if got_cycles else []}",
        )
        add(
            f"trial_data_s{s}",
            f"Session {s}: output equals the complete audio of the emulated selected bank",
            sess["data_ok_emulator"],
            f"selected bank={sess['selected_bank']} gen={sess['selected_version']}; "
            f"mismatches={[(j, got_data[j], snap_audio[j]) for j in range(min(len(got_data),64)) if snap_audio is not None and got_data[j] != snap_audio[j]][:5]}",
        )

        # RTL selection outputs must agree with the replay rule.
        ready_row = by_cycle.get(sess["ready_cycle"])
        sel_ok = (
            ready_row is not None
            and ready_row["sel_bank"] == snap.get("bank")
            and ready_row["sel_gen"] == snap.get("gen")
        )
        add(
            f"rtl_selection_s{s}",
            f"Session {s}: RTL sel_bank/sel_gen match the flash record selection rule",
            sel_ok,
            f"rtl bank={ready_row['sel_bank'] if ready_row else None} "
            f"gen={ready_row['sel_gen'] if ready_row else None}; "
            f"emulated bank={snap.get('bank')} gen={snap.get('gen')} "
            f"recA={snap.get('rec_a'):02x} recB={snap.get('rec_b'):02x}"
            if snap else "no snapshot",
        )

    # Initial session must be the factory initial audio on bank A gen 1.
    if session_reports:
        s0 = session_reports[0]
        add(
            "initial_install_selection",
            "Initial power-on selects bank A generation 1 and plays the supplied initial audio",
            s0["selected_bank"] == "A" and s0["selected_version"] == VER_INIT
            and s0["samples"] and [x["data"] for x in s0["samples"]] == list(initial_audio),
            f"bank={s0['selected_bank']} gen={s0['selected_version']}",
        )

    # Chain semantics: session after round i plays the NEW round audio iff the
    # round committed before the cut; otherwise the previous session's audio.
    for i, rep in enumerate(round_reports):
        if i + 1 >= len(session_reports):
            continue
        prev = session_reports[i]
        cur = session_reports[i + 1]
        new_audio = list(rounds[i][0])
        prev_audio = [x["data"] for x in prev["samples"]]
        cur_audio = [x["data"] for x in cur["samples"]]
        committed = rep["cut_classification"] == "activated_before_cut"
        if committed:
            outcome_ok = cur_audio == new_audio and cur_audio != prev_audio or cur_audio == new_audio
            outcome = "plays_new_version" if cur_audio == new_audio else "unexpected"
        else:
            outcome_ok = cur_audio == prev_audio
            outcome = "plays_previous_activated" if cur_audio == prev_audio else "unexpected"
        rep["reboot_session"] = i + 1
        rep["selected_bank"] = cur["selected_bank"]
        rep["selected_version"] = cur["selected_version"]
        rep["trial_schedule_ok"] = cur["schedule_ok"]
        rep["trial_data_ok"] = cur["data_ok_emulator"]
        rep["outcome"] = outcome
        add(
            f"powerfail_outcome_r{i+1}",
            f"Round {i+1}: {'commit before cut -> reboot plays the complete new version' if committed else 'cut before activation -> reboot replays the last activated complete prompt'}",
            outcome_ok and cur["schedule_ok"] and cur["data_ok_emulator"],
            f"classification={rep['cut_classification']}; outcome={outcome}; "
            f"sel bank={cur['selected_bank']} gen={cur['selected_version']}",
        )

    # ------------------------------------------------------------------
    # Global protocol invariants.
    # ------------------------------------------------------------------
    lvl_bad = [r["cycle"] for r in rows if r["fifo_level"] > FIFO_DEPTH]
    add("fifo_depth", f"Read-ahead FIFO level never exceeds {FIFO_DEPTH}", not lvl_bad,
        f"cycles above depth={lvl_bad[:10]}; max={max((r['fifo_level'] for r in rows), default=0)}")
    underrun_rows = _pulse_cycles(rows, "underrun")
    add("no_underrun", "No output-slot underrun flag", not underrun_rows, f"underrun rows={underrun_rows[:10]}")

    illegal_reads = [r["cycle"] for r in read_rows if r["fstate"] not in (FS_IDLE, FS_SUSP)]
    add("read_state_gate", "Reads only while flash is IDLE or erase-suspended", not illegal_reads,
        f"illegal read rows={illegal_reads[:10]}")

    outside = [
        (r["cycle"], hex(r["addr"])) for r in read_rows
        if not (SEC_A_BASE <= r["addr"] < FLASH_SPAN)
    ] + [
        (r["cycle"], hex(r["waddr"])) for r in wr_rows
        if not (SEC_A_BASE <= r["waddr"] < FLASH_SPAN)
    ] + [
        (r["cycle"], hex(r["ers_addr"])) for r in rows if r["ers"] == 1
        if not (SEC_A_BASE <= r["ers_addr"] < FLASH_SPAN)
    ]
    add("two_sector_footprint", "All prompt/selection/erase accesses stay inside two 4 KiB sectors (0x0..0x1fff)",
        not outside, f"out-of-range accesses={outside[:8]}")

    # Every read returns the replayed flash byte (persistence + model rule).
    read_mism = [(c, actual, exp) for c, actual, exp in read_checks if actual != exp]
    add("read_data_matches_replayed_flash",
        "Every read beat returns the byte of the command-replayed flash image (erase/write persistence)",
        not read_mism, f"read mismatches={[(c, hex(a), hex(e)) for c, a, e in read_mism[:8]]}; reads={len(read_checks)}")

    # Selection record read order at every boot: 0x40 then 0x1040.
    sel_read_seq = [(r["cycle"], r["addr"]) for r in read_rows if r["addr"] in (SEC_A_BASE + REC_OFF, SEC_B_BASE + REC_OFF)]
    order_bad: list[Any] = []
    for s, t in enumerate(session_starts):
        window = [(c, a) for c, a in sel_read_seq if c <= t and (s == 0 or c > session_starts[s - 1])]
        addrs = [a for _, a in window]
        if addrs != [SEC_A_BASE + REC_OFF, SEC_B_BASE + REC_OFF]:
            order_bad.append((t, [hex(a) for a in addrs]))
    add("selection_read_order", "Each boot reads bank A record (0x40) then bank B record (0x1040)",
        not order_bad, f"bad boot read sequences={order_bad[:5]}")

    # Receipt accounting: one ack per fully delivered activation; an ack is
    # always strictly after its activate. A cut on the ack beat may suppress
    # the final receipt after the version has already become effective.
    receipted_rounds = [r for r in round_reports if r.get("receipt_delivered")]
    activation_only = [r for r in round_reports if r.get("activation_pulsed") and not r.get("receipt_delivered")]
    receipt_order_ok = all(
        r["activate_cycle"] is not None and r["ack_cycle"] is not None
        and r["activate_cycle"] < r["ack_cycle"]
        for r in receipted_rounds
    )
    add(
        "receipt_accounting",
        "Exactly one success receipt per completed activation, always after the activation pulse",
        len(ack_cycles) == len(receipted_rounds) == len(set(ack_cycles))
        and len(act_cycles) >= len(ack_cycles) and receipt_order_ok,
        f"acks={ack_cycles}; activates={act_cycles}; receipted rounds={[r['index'] for r in receipted_rounds]}; "
        f"activation-only (ack lost to cut) rounds={[r['index'] for r in activation_only]}",
    )

    passed = all(c.ok for c in checks)

    # ------------------------------------------------------------------
    # API-friendly event extraction.
    # ------------------------------------------------------------------
    max_fifo = max((r["fifo_level"] for r in rows), default=0)
    flat_samples = [
        {"session": s, "idx": x["idx"], "cycle": x["cycle"],
         "local_cycle": x["local_cycle"], "data": x["data"], "hex": x["hex"]}
        for s, sess in enumerate(session_reports) for x in sess["samples"]
    ]

    return {
        "passed": passed,
        "checks": [c.to_dict() for c in checks],
        "summary": {
            "cycles": len(rows),
            "rounds_requested": n_rounds,
            "sessions": len(session_reports),
            "request_cycles": req_cycles,
            "ers_cycles": ers_cycles,
            "edone_cycles": edone_cycles,
            "activate_cycles": act_cycles,
            "ack_cycles": ack_cycles,
            "ready_cycles": ready_cycles,
            "trial_start_cycles": trial_cycles,
            "power_outages": [{"start": a, "end": b, "length": b - a + 1} for a, b in outages],
            "write_cycles": [r["cycle"] for r in wr_rows],
            "read_total": len(read_rows),
            "write_total": len(wr_rows),
            "samples_total": len(sample_rows),
            "max_fifo_level": max_fifo,
            "underrun_cycles": underrun_rows,
            "read_violations": [r["cycle"] for r in read_rows if r["fstate"] not in (FS_IDLE, FS_SUSP)],
        },
        "rounds": round_reports,
        "sessions": session_reports,
        "samples": flat_samples,
        "trace": rows,
    }
