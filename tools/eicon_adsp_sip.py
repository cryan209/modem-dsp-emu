#!/usr/bin/env python3
"""Minimal G.711 SIP/RTP endpoint backed by the emulated Eicon ADSP modem.

This deliberately implements only the small SIP subset needed for direct test
calls: UDP INVITE/ACK/BYE, one PCMU/8000 or PCMA/8000 media stream, and configurable RTP packet durations.
There is no PRI/BRI, CAPI/IDI, MIPS call object, audio device, transcoder, PLC,
VAD, echo canceller, gain control, or resampler in the path.

Example:
    python3 tools/eicon_adsp_sip.py --bind 0.0.0.0 --sip-port 5060

Then direct an INVITE containing PCMA (static payload type 8) to this host.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import math
import random
import re
import selectors
import signal
import socket
import struct
import threading
import time
import os
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import dial_tikrnl_drive as dsp_drive
from dial_tikrnl_drive import ADSP, Card, FIRMWARE_SETS, select_firmware_set
from logcap import emit
from v90_engine_frame_adapter import (Engine as V90EngineFrameAdapter,
                                       DigitalPhase3ProcessEngine,
                                       Phase3ProcessEngine,
                                       ProcessEngine as V90ProcessEngine)

_REMOVED_V90_SIDEBAND = (
    'EICON_V90A_DATA_SIDEBAND', 'EICON_V90D_DATA_SIDEBAND',
    'EICON_V90A_SIDEBAND_BITS_PER_FRAME')
for _name in _REMOVED_V90_SIDEBAND:
    if os.environ.get(_name, '0') not in ('', '0'):
        raise RuntimeError(
            f'{_name} was removed: embedding V.42 data in PCMU codeword bits '
            'bypassed the modem data pump and produced false V.90 successes')

# Fixed DSP quantum; RTP packet size is configured separately per endpoint.
SAMPLES_PER_PACKET = 160
REACTIVE_ENGINE_BINARY = os.environ.get('EICON_REACTIVE_ENGINE', '')
# Opt-in coupled analogue Phase-3 source.  This is deliberately separate from
# the full sibling wire-peer adapter: it consumes the live Eicon downstream
# and returns only the sibling V.90A Phase-3 waveform.
PHASE3_ENGINE_BINARY = os.environ.get('EICON_V90A_PHASE3_ENGINE', '')
# Opt-in stateful digital V.90D event bridge.  Unlike the analogue source
# above, this consumes the caller's live downstream and generates V90D TX.
DIGITAL_PHASE3_ENGINE_BINARY = os.environ.get('EICON_V90D_PHASE3_ENGINE', '')
REACTIVE_ENGINE_AFTER_OVERLAY = frozenset(
    # Keep the sibling engine clocked from call setup, but do not replace the
    # Eicon wire until the listed resident V.90 overlay is active. This keeps
    # V.8/INFO admission native while probing a phase-specific peer bridge.
    int(field, 0) & 0xFFFF
    for field in os.environ.get('EICON_REACTIVE_ENGINE_AFTER_OVERLAY', '').split(',')
    if field.strip())
# Diagnostic-only alternative gate for the sibling wire-peer adapter.  When
# set, replacement begins at the local V.90 outer state and remains enabled
# for later states.  This keeps the Eicon V.8/INFO and early Phase-3 source
# native while testing whether a reactive analogue-side source can drive the
# live V90D receiver past the b3/c0 exchange.
REACTIVE_ENGINE_AFTER_STATE = frozenset(
    int(field, 0) & 0xFFFF
    for field in os.environ.get('EICON_REACTIVE_ENGINE_AFTER_STATE', '').split(',')
    if field.strip())
# Opt-in history mode for a gated sibling peer.  The peer may need to consume
# V.8/INFO before the local V.90 overlay, but its output must remain discarded
# until the local modem reaches the requested activation gate.  This is kept
# separate from the default deferred mode because a sibling frame can be
# expensive on a constrained host.
REACTIVE_ENGINE_CLOCK_BEFORE_ACTIVE = (
    os.environ.get('EICON_REACTIVE_ENGINE_CLOCK_BEFORE_ACTIVE', '0') != '0')
# A stateful Phase-3 peer owns the late wire once it has been admitted.  The
# observable Eicon page may briefly fall back to INFO while that peer is still
# completing a standards-valid exchange; using the page gate continuously
# tears the peer off the wire at exactly that moment.  Keep this opt-in because
# one-shot waveform probes still need the old gate-following behaviour.
REACTIVE_ENGINE_LATCH_ACTIVE = (
    os.environ.get('EICON_REACTIVE_ENGINE_LATCH_ACTIVE', '0') != '0')


def decode_class1_n_data(frame: bytes):
    """Decode the trailer on one Class 1 N_DATA indication.

    The indication type is the final byte. HDLC frames put an additional flag
    count before it, and valid/invalid HDLC frames also carry their two-byte
    FCS.  The terminal result follows Diva fax1Recv(): a flushed raw receive
    is loss of carrier, valid HDLC completes with OK, and bad/flushed HDLC
    completes with ERROR. Aborted HDLC is deliberately silent.
    """
    if not frame:
        return None
    kind = frame[-1]
    trailer = {0: 1, 1: 1, 2: 4, 3: 2, 4: 4, 5: 2}.get(kind)
    if trailer is None or len(frame) < trailer:
        return None
    payload = frame[:-trailer]
    if kind == 0:
        return payload, False, None
    if kind == 1:
        return payload, True, 'NO CARRIER'
    if kind == 2:
        return payload, True, 'OK'
    if kind in (4, 5):
        return payload, True, 'ERROR'
    return None
# Diagnostic-only upper bound for a phase-specific bridge.  The sibling
# engine remains frame-clocked after this state, but its TX no longer replaces
# the native Eicon TX.  This is useful for a Phase-3 source whose Phase-4
# response must be generated by the Analog109 firmware itself.
try:
    REACTIVE_ENGINE_UNTIL_STATE = int(
        os.environ.get('EICON_REACTIVE_ENGINE_UNTIL_STATE', ''), 0) & 0xFFFF
except ValueError:
    REACTIVE_ENGINE_UNTIL_STATE = None
# Optional role for the sibling engine only.  The adapter scopes this setting
# to the sibling library's initialization so it cannot alter the Eicon card's
# own modem-role selection in this process.
REACTIVE_ENGINE_ROLE = os.environ.get('EICON_REACTIVE_ENGINE_ROLE', '')
REACTIVE_ENGINE_SUBPROCESS = (
    os.environ.get('EICON_REACTIVE_ENGINE_SUBPROCESS', '0') != '0')
try:
    REACTIVE_ENGINE_TX_GAIN = float(
        os.environ.get('EICON_REACTIVE_ENGINE_TX_GAIN', '1.0'))
except ValueError:
    REACTIVE_ENGINE_TX_GAIN = 1.0
if not math.isfinite(REACTIVE_ENGINE_TX_GAIN) or REACTIVE_ENGINE_TX_GAIN < 0:
    REACTIVE_ENGINE_TX_GAIN = 1.0
# The rms of a signal at 0 dBm0 in G.711 linear units: a full-scale sine is
# +3.17 dBm0 by definition, and its rms is 32124/sqrt(2).
DBM0_RMS = (32124 / math.sqrt(2)) / (10 ** (3.17 / 20))
# One-way delay to hold in the receive path, in ms. The media loop is built to
# give latency back -- the drain below exists for exactly that -- and measured
# on the loopback rig the resulting round trip is 0.00 ms in both directions,
# in realtime mode as well as under --no-realtime. That is right for an
# emulated digital end against a real analogue modem, where added delay is pure
# loss, and wrong for two emulated ends: V.34 Phase 2 is ranging, RTDEa/RTDEc
# are defined as a measured interval minus 40 ms (V.34 11.2.1.1.4, 11.2.1.2.4),
# and the Phase 3 recovery timers are all specified as "plus a round trip
# delay". A modem cannot range a line with no length. Holding the queue at this
# depth makes the consumer trail the producer permanently, which is a delay
# line rather than a jitter margin. 0 keeps the historical behaviour.
RX_LAG_MS = int(os.environ.get("EICON_RX_LAG_MS", "0"), 0)
# EICON_DUMP_PM=<lo>:<hi>:<path> writes PM once, the first time an overlay named
# by EICON_WATCH_OVERLAY becomes resident. The two backends stage the DSP by
# different routes -- the tower lets the MIPS firmware perform the downloads,
# the direct backend layers extracted directories -- and the page-14 record
# streams exist on one and not the other, so the comparison that settles it is
# the same range dumped from both at the same moment.
#
# **A trailing `:<seconds>` delays the dump past residency, and for reading code
# it is not optional.** Residency is the *switch* instant, and the core's own
# note says the pages "are swapped into the same PM by download, not selected by
# PMOVLAY" -- so a dump on that trigger can photograph an image the download has
# not finished writing. Session 251 lost a lead to this: `PM 0x3537` dumped as
# `I4 = $2448` while the exec watch reported `CNTR = 0x0010` executing at the
# same address with `pmovlay = 0`, and 3,330 of 10,433 words in the dumped range
# disagreed with the overlay file. Give it a second.
DUMP_PM = os.environ.get('EICON_DUMP_PM', '')
# EICON_DUMP_DM=<lo>:<hi>:<path> is the same instrument for data memory, on the
# same trigger. The V90A record stream is in DM -- the unpacker's own read at
# PM 0x33e0 is a DAG2 *data* read -- so the PM dump above cannot see the memory
# the state machine actually walks. Note DM below 0x2000 is banked on DMOVLAY
# and this writes the base bank, which is the bank every observed read of that
# range reports (`ov=0`).
DUMP_DM = os.environ.get('EICON_DUMP_DM', '')
# Both specs are re-read once per *sample* by the media loop's arming checks, so
# split them here rather than 8,000 times a second. A dump is a one-shot and the
# parse is not, which is the wrong way round for a rig whose pacing is already
# the thing every timing-sensitive result depends on.
DUMP_PM_FIELDS = DUMP_PM.split(':') if DUMP_PM else []
DUMP_DM_FIELDS = DUMP_DM.split(':') if DUMP_DM else []
# EICON_RX_PRIME=<ulaw-file>:<start_s>:<end_s>:<file_offset_s>: during the call
# window [start_s, end_s) (call.samples at 8 kHz), substitute the modem's
# received codeword with the file's, aligned so file_offset_s lands at start_s.
# This is a stand-in -- it feeds the modem audio a real *reactive* peer would
# have sent -- built to break the symmetric V.90A Phase-3 deadlock: the caller
# parks at 0x0092 waiting for its detector to go quiet on a segment gap, and the
# loopback answerer's stalled 0x00b0 probe is gapless white noise. Feeding a real
# digital downstream (run48.ulaw) with true segment gaps lets the caller's
# detector discriminate and walk on; its own transmit still reaches the real
# answerer, so the question the prime answers is whether breaking the caller out
# makes the answerer follow to data mode natively.
def _parse_rx_prime(spec: str):
    if not spec:
        return None
    path, start_s, end_s, off_s = spec.split(':')
    data = Path(path).read_bytes()
    return (data, int(float(start_s) * 8000), int(float(end_s) * 8000),
            int(float(off_s) * 8000))


RX_PRIME = _parse_rx_prime(os.environ.get('EICON_RX_PRIME', ''))
# Diagnostic only: bypass the resident firmware G.711 block encoder for a
# PCMU bearer and use the reference scalar encoder.  The live path normally
# uses the card's PM 0x1810 encoder; this switch isolates a possible codec/DAA
# serialization mismatch without changing the modem's signed-linear samples.
HOST_PCMU_ENCODER = os.environ.get('EICON_HOST_PCMU_ENCODER', '0') != '0'
# Diagnostic-only page-14 codec A/B.  The whole-call host encoder changes V.8
# and INFO timing, so it cannot isolate the weak V90D downstream.  When set,
# retain the recovered firmware compander until the endpoint reaches the named
# outer training state, then use the scalar PCMU encoder for subsequent RTP.
try:
    HOST_PCMU_ENCODER_AFTER_STATE = int(
        os.environ.get('EICON_HOST_PCMU_ENCODER_AFTER_STATE', ''), 0)
except ValueError:
    HOST_PCMU_ENCODER_AFTER_STATE = None
# EICON_RX_PRIME_SYNC=<ulaw>:<start_s>:<end_s>:<init_offset_s>:<map>: like
# RX_PRIME, but re-anchor the recording's read cursor whenever the caller's
# TrnProgress DM(0x3FC2) first reaches a milestone in <map>. This closes the
# fixed-offset drift: a real downstream (run65.ulaw, which reaches data mode)
# leads the caller through Phase 3, but the caller's per-gate dwell differs from
# the recording's, so a single offset falls out of alignment after a few gates.
# The caller and a real V.90D share the late milestones (0x00b0/0x00c0/0x00d0),
# so <map> pins each to the recording second it occurs at there --
# "00b0@17.96,00c0@23.14,00d0@27.5" -- and the cursor jumps to that second the
# moment the caller enters the state, re-presenting that gate's downstream in
# alignment no matter how long the previous gate took.
#
# A milestone may also be a *window*, "00b3@18.54-23.06", and that is the one
# reactive thing a replay can honestly do.  A recording runs on regardless of
# what the receiver is doing; a real peer holds its Phase-3 segment until the
# far end responds.  The single-point form reproduces the first, so a state the
# caller dwells in longer than the gold call did runs off the end of its segment
# and trains the caller's equaliser on whatever comes next -- measured, that is
# what makes the LMS at PM 0x0B5A diverge (docs/analysis/06, Session 263: 22 of
# 216 taps against the rail, cured by anchoring 0x00b3).  With a window the
# cursor *loops inside the segment* for as long as the caller stays in the
# state, so the caller sees that segment sustained rather than abandoned, which
# is what the segment is for.
#
# It is a segment-holding replay, not a modem.  It reacts to the caller's state
# and to nothing else: it cannot answer a handshake, cannot change rate, and
# cannot produce anything the recording does not already contain.  The
# bidirectional gates -- 0x00c0 onward -- still need a peer that computes.
def _parse_rx_prime_sync(spec: str):
    if not spec:
        return None
    path, start_s, end_s, off_s, mapping = spec.split(':')
    data = Path(path).read_bytes()
    milestones = {}
    for item in mapping.split(','):
        state, _, window = item.partition('@')
        first, _, last = window.partition('-')
        milestones[int(state, 16)] = (
            int(float(first) * 8000),
            int(float(last) * 8000) if last else None)
    return (data, int(float(start_s) * 8000), int(float(end_s) * 8000),
            int(float(off_s) * 8000), milestones)


RX_PRIME_SYNC = _parse_rx_prime_sync(os.environ.get('EICON_RX_PRIME_SYNC', ''))
# Diagnostic-only counterpart to TX_PRIME_SYNC_PEER_STATE_FILE. When present,
# RX_PRIME_SYNC milestones are selected from the far V90D state exported by the
# loopback peer, rather than the local V90A state. A real modem receives the
# peer's segment transition over the line; this file only makes that feedback
# explicit for replay-control experiments.
RX_PRIME_SYNC_PEER_STATE_FILE = os.environ.get(
    'EICON_RX_PRIME_SYNC_PEER_STATE_FILE', '')

# EICON_RX_SWEEP=<f0>:<f1>:<start_s>:<end_s>[:<amp>][:<step_s>]: replace the
# caller's received codeword with a *stepped* tone sweep -- f0 held for
# <step_s>, then the next step, up to f1 -- so a detector that wants one input
# frequency says so by firing in one step and not its neighbours.
#
# This is the question RX_PRIME cannot ask.  A recording presents whatever the
# gold peer sent; when the detector reads the wrong pattern off it, that is
# consistent both with "the peer's tone is right and our sample rate is wrong"
# and with "we are looking at the wrong tone", and the recording cannot separate
# them.  A sweep does: it names the frequency this build's detector is actually
# built for, which is then compared against the peer's.  It runs after the prime
# blocks, so it overrides them for its window and leaves the walk into the state
# under test to them.
def _parse_rx_sweep(spec: str):
    if not spec:
        return None
    fields = spec.split(':')
    f0 = float(fields[0])
    f1 = float(fields[1])
    start = int(float(fields[2]) * 8000)
    end = int(float(fields[3]) * 8000)
    # <amp> is a level, or "a0-a1" ramped across the steps alongside the
    # frequency, because the two gates this probes -- a sign pattern and a
    # magnitude floor -- move in opposite directions with level, and one run
    # that varies only frequency cannot separate them.
    amp_field = fields[4] if len(fields) > 4 and fields[4] else '8000'
    if '-' in amp_field.lstrip('-'):
        _a0, _, _a1 = amp_field.partition('-')
        amp = (float(_a0), float(_a1))
    else:
        amp = (float(amp_field), float(amp_field))
    step = float(fields[5]) if len(fields) > 5 and fields[5] else 0.25
    # <duty> is the fraction of each step that is tone; the rest passes whatever
    # the prime blocks put in the slot.  A continuous tone starves the outer
    # state machine -- it abandons within a few seconds of losing the real
    # downstream, taking the state under test with it -- so the probe has to be
    # a burst inside a live call, not a replacement for one.  The six-word
    # buffer refills in about 36 line samples, so a duty of 0.2 at 0.25 s steps
    # gives the detector 50 ms of tone, ten times what it needs to read.
    duty = float(fields[6]) if len(fields) > 6 and fields[6] else 1.0
    # <flip_ms> reverses the tone's phase by pi every that many milliseconds.
    # PM 0x2FD1 is a phase-reversal detector, not a tone detector: it counts a
    # *stable* sign pattern for at least 32 evaluations (PM 0x2FFA..0x2FFD) and
    # then returns success only when the pattern *changes*.  A steady tone
    # cannot satisfy it however long it is held -- the count runs away and the
    # comparison at PM 0x2FF4 never differs -- so a probe for this detector has
    # to reverse.  At 1336 evaluations a second, 32 of them is 24 ms, so the
    # flip interval has to be comfortably above that.
    flip = float(fields[7]) if len(fields) > 7 and fields[7] else 0.0
    return (f0, f1, start, end, amp, max(1, int(step * 8000)),
            min(1.0, max(0.0, duty)), int(flip * 8))


RX_SWEEP = _parse_rx_sweep(os.environ.get('EICON_RX_SWEEP', ''))

# EICON_RX_PRIME_LEVEL=auto|<rms>: scale a primed recording to the level the
# receiver is already tracking, instead of splicing it in at whatever level it
# happens to have been recorded at.
#
# Why this is a fix and not another knob.  The V.90A page's receive gain is
# DM(0x3FC8), and it is *frozen* for the whole page: a write-watch gated on
# overlay 0x026B catches **zero** writes to it, because the AGC that sets it
# (PM 0x3964 on the earlier page) runs before this one is loaded.  A real call
# is level-continuous across that boundary, so a gain trained in V.8/INFO is
# still right in Phase 3.  `EICON_RX_PRIME` breaks exactly that continuity: it
# substitutes a recording whose level has nothing to do with the signal the AGC
# trained on, and everything downstream -- the 179-tap front end, the matched
# filter at PM 0x0B5A with its fixed x4, the six-word ring at DM(0x0E48) -- then
# runs at the wrong operating point.  Measured, the gold run65 downstream is
# about 14x below where the frozen gain wants it, and pushing it up by hand
# instead overdrives the front end into saturation.  So the mismatch is an
# artefact this instrument introduces, and this is where it belongs.
#
# `auto` measures the live received signal's RMS and scales the recording to
# match it.  It measures over the most recent *non-silent* block before the
# splice rather than the block immediately before it: in this rig the prime
# opens at 12.4 s and the answerer transmits nothing between about 11 s and
# 14.6 s, so the second before the splice is digital silence and a naive
# reading of it returns a target of zero.  A number sets the target RMS
# directly, which is the form to use when the level wanted is known.
def _parse_rx_prime_level(spec: str):
    if not spec:
        return None
    if spec.strip().lower() == 'auto':
        return ('auto', 0.0)
    return ('fixed', float(spec))


RX_PRIME_LEVEL = _parse_rx_prime_level(os.environ.get('EICON_RX_PRIME_LEVEL', ''))
# How long a window either side the level match is measured over.
PRIME_LEVEL_WINDOW = 8000
# A block whose RMS is below this is silence, not a level to match.
PRIME_LEVEL_FLOOR = 16.0


def _encode_ulaw(sample: int) -> int:
    """Linear 16-bit to u-law, the inverse of Capture.decode_ulaw above."""
    sign = 0x80 if sample < 0 else 0x00
    magnitude = min(abs(int(sample)), 32635) + 0x84
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (magnitude & mask):
        mask >>= 1
        exponent -= 1
    mantissa = (magnitude >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF
# EICON_RX_REACT=<hold_ms>[:<overlay_hex>][:<state_dm_hex>]: a *reactive* stand-in
# for the digital peer's Phase-3 segment gaps, the one thing RX_PRIME's static
# replay cannot supply. Where RX_PRIME plays a fixed recording on a wall clock,
# this watches the receiving modem's own outer state word (DM(0x20F9) on the
# V.90A caller, overlay 0x026B) and gates the far end's downstream on/off by how
# that state advances. The physics the park exposes: at outer state 0x0092 the
# inner self-loop needs the received magnitude below DM(0x20F7)=0x02bc for ~40
# consecutive ticks (its detector must go *quiet* on a segment gap), but the
# loopback answerer's stalled 0x00b0 probe is gapless white noise (RMS 403), so
# event never clears and the caller parks. A state that instead needs the
# detector to *fire* is already served by that same white noise. So two stimuli
# cover the whole walk -- pass-through (energy) and mute (gap) -- and which one a
# state needs is discovered, not assumed: start each new outer state on
# pass-through; if it has not advanced within hold_ms, flip. Successive stalls
# keep flipping, so an inner fire-then-quiet sequence gets both in turn. This is
# a stand-in -- it manufactures the gaps a real reacting V.90D would, keyed off
# the near end's state rather than the far end's silence -- but unlike a fixed
# recording it stays aligned to the caller no matter how the timing drifts, so it
# can lead past the first gate where the static prime re-deadlocked.
#
# MEASURED OUTCOME (do not re-run expecting the 0x0092 gate to break): this feeds
# the substituted codeword into the same receive slot RX_PRIME uses, and that slot
# is NOT what the V.90A caller's 0x0092 phase-coherence detector reads. Muting or
# gapping it here leaves the detector's DM(0x10F3) latch untouched (verified with
# EICON_RX_REACT_CLEAR and a sticky latch). The 0x0092 gate is input-independent
# -- see the EICON_TX_TONE note -- so this stays useful for state-reactive
# experiments on other overlays/states, but it cannot advance 0x0092.
def _parse_rx_react(spec: str):
    if not spec:
        return None
    fields = spec.split(':')
    hold_ms = float(fields[0])
    overlay = int(fields[1], 16) if len(fields) > 1 and fields[1] else 0x026B
    state_dm = int(fields[2], 16) if len(fields) > 2 and fields[2] else 0x20F9
    return (int(hold_ms * 8), overlay, state_dm)  # hold in 8 kHz samples


RX_REACT = _parse_rx_react(os.environ.get('EICON_RX_REACT', ''))
# EICON_RX_REACT_LATCH=1: once a state stalls, hold the mute instead of flipping
# back to pass-through -- gives unlimited consecutive quiet, to test whether a
# gap alone advances a state (fire-states then stay muted, so this is a probe,
# not the walk policy).
RX_REACT_LATCH = os.environ.get('EICON_RX_REACT_LATCH', '0') != '0'
# EICON_RX_REACT_CLEAR=1: while muted, also clear the receive detector latch
# DM(0x10F3). At a self-loop state the page stops re-sampling the line, so a
# latch set while the peer was loud never clears on the quiet the mute now feeds;
# clearing it is what the firmware's own gap handler does. See the mute block.
RX_REACT_CLEAR = os.environ.get('EICON_RX_REACT_CLEAR', '0') != '0'
# EICON_TX_MUTE=<start_s>:<end_s>: force this end's produced transmit to zero
# over [start_s, end_s) in 8 kHz sample time. Diagnostic: applied on the
# answerer, it asks whether silencing the v90d downstream at the source makes the
# caller's Phase-3 detector go quiet -- i.e. whether the caller is actually
# listening to the wire at its 0x0092 self-loop, or reading some other producer.
def _parse_tx_mute(spec: str):
    if not spec:
        return None
    start_s, end_s = spec.split(':')
    return (int(float(start_s) * 8000), int(float(end_s) * 8000))


TX_MUTE = _parse_tx_mute(os.environ.get('EICON_TX_MUTE', ''))
# EICON_TX_TONE=<freq_hz>:<start_s>:<end_s>[:<amp>]: replace this end's produced
# transmit with a pure sine over [start_s, end_s). Diagnostic for the caller's
# 0x0092 phase-coherence detector: sweep freq to find which tone the caller reads
# as "not my target" and goes quiet on -- i.e. what a spectrally-correct v90d
# Phase-3 signal would have to look like at the caller's detector.
#
# MEASURED RESULT: there is no such tone. Sweeping the answerer's transmit over
# 400/1000/1800/2400/3200 Hz (amp 8000), plus silence (EICON_TX_MUTE) and the
# native white-noise probe, the caller's detector flag DM(0x10F3) is identical in
# every case -- it fires ~82% with a longest consecutive-quiet run of exactly 3
# samples, against the ~40 the inner 0x20 self-loop at 0x0092 needs. The run of 3
# is the clear-handler's own period; the input has no effect on it. The received
# tone does reach RXSAMPLE (DM 0x3F30) but ~30x attenuated (8000 -> ~+/-238) and
# is swamped by the detector's CORDIC (PM 0x0d07), which returns a near-constant
# coherent angle regardless of input magnitude. CONCLUSION: the 0x0092 park is a
# caller-side (V.90A) receive/detector defect, independent of the digital peer's
# signal. No v90d transmit -- silence, tone, spectrally shaped, or louder -- can
# make v90a go quiet and advance. The fix is caller-side (receive attenuation
# and/or the CORDIC magnitude), not in v90d. See docs/analog_rxsample_correction.md.
def _parse_tx_tone(spec: str):
    if not spec:
        return None
    fields = spec.split(':')
    freq = float(fields[0])
    start_s = int(float(fields[1]) * 8000)
    end_s = int(float(fields[2]) * 8000)
    amp = int(fields[3]) if len(fields) > 3 and fields[3] else 8000
    return (freq, start_s, end_s, amp)


TX_TONE = _parse_tx_tone(os.environ.get('EICON_TX_TONE', ''))
# EICON_TX_FILE=<ulaw>:<start_s>:<end_s>:<offset_s>: replace this end's produced
# transmit with a u-law file's decoded samples over [start_s, end_s), aligned so
# offset_s of the file lands at start_s. On the answerer this makes the v90d
# downstream be a real gold recording (run48.ulaw) sent over the *real wire*
# through the caller's own receive chain -- the faithful counterpart to feeding
# it straight into the caller's receive slot with EICON_RX_PRIME. Answers "does a
# spectrally-correct v90d transmit advance the caller?" without splicing the
# caller's own receive.
def _parse_tx_file(spec: str):
    if not spec:
        return None
    fields = spec.split(':')
    path, start_s, end_s, off_s = fields[:4]
    scale = float(fields[4]) if len(fields) > 4 and fields[4] else 1.0
    data = Path(path).read_bytes()
    return (data, int(float(start_s) * 8000), int(float(end_s) * 8000),
            int(float(off_s) * 8000), scale)


TX_FILE = _parse_tx_file(os.environ.get('EICON_TX_FILE', ''))
# EICON_TX_FILE_STATE=<ulaw>:<overlay>:<state_dm>:<state>@<start>-<end>,...
# serves a reference V.90D segment selected by the answerer's *live* state and
# loops inside that segment while the state is held.  Unlike EICON_TX_FILE,
# this does not assume that the peer reaches each state at the same wall-clock
# sample as the reference call.  It is diagnostic until the generated segment
# source is replaced by a protocol-computed one; the state feedback is genuine
# firmware state, while the segment bytes are reference media.
def _parse_tx_file_state(spec: str):
    if not spec:
        return None
    path, overlay, state_dm, mapping = spec.split(':', 3)
    data = Path(path).read_bytes()
    segments = {}
    for item in mapping.split(','):
        state, _, window = item.partition('@')
        first, _, last = window.partition('-')
        if not last:
            raise ValueError('TX_FILE_STATE segments require start-end')
        segments[int(state, 0)] = (int(float(first) * 8000),
                                   int(float(last) * 8000))
    if not segments:
        return None
    return (data, int(overlay, 0), int(state_dm, 0), segments)


TX_FILE_STATE = _parse_tx_file_state(
    os.environ.get('EICON_TX_FILE_STATE', ''))
# Diagnostic only: preserve the selected TX_FILE_STATE bytes on the RTP wire
# instead of decoding and re-encoding them through the local DSP/PCMU path.
# This isolates a codec-codepoint representation difference from the
# state-feedback waveform itself.
TX_FILE_STATE_RAW = (os.environ.get('EICON_TX_FILE_STATE_RAW', '0') != '0')
# EICON_ANALOG_TX_GAIN_AFTER_STATE=<state_hex>:<db>: apply a diagnostic DAC
# level correction only after the modem reaches the named terminal state. This
# keeps V.8/INFO untouched while testing whether a Phase-3 level mismatch is
# responsible for a poor peer result.
def _parse_tx_gain_after_state(spec: str):
    if not spec:
        return None
    state, db = spec.split(':', 1)
    return int(state, 0), 10 ** (float(db) / 20.0)


TX_GAIN_AFTER_STATE = _parse_tx_gain_after_state(
    os.environ.get('EICON_ANALOG_TX_GAIN_AFTER_STATE', ''))
# Diagnostic only: hold the V.90D terminal result words after the direct
# answerer reaches Phase 3. This separates a weak result estimator from a
# broken result-to-downstream modulator without affecting the default path.
def _parse_v90d_result_override(spec: str):
    if not spec:
        return None
    lo, hi = spec.split('/', 1)
    return int(lo, 0), int(hi, 0)


V90D_RESULT_OVERRIDE = _parse_v90d_result_override(
    os.environ.get('EICON_V90D_RESULT_OVERRIDE', ''))
# Diagnostic only: scale the PRI SPORT receive word after V.90D enters its
# page-14 training states. The gate avoids changing V.8/INFO calibration.
def _parse_v90d_rx_gain(spec: str):
    if not spec:
        return None
    state, db = spec.split(':', 1)
    return int(state, 0), 10 ** (float(db) / 20.0)


V90D_RX_GAIN = _parse_v90d_rx_gain(
    os.environ.get('EICON_V90D_RX_GAIN_DB', ''))
V90A_RX_GAIN = _parse_v90d_rx_gain(
    os.environ.get('EICON_V90A_RX_GAIN_DB', ''))
# EICON_TX_PRIME_SYNC=<ulaw>:<start_s>:<end_s>:<offset_s>:<state@first-last,...>
# is the transmit-side counterpart to RX_PRIME_SYNC.  It is intentionally
# opt-in: hold a recorded downstream segment while the *answerer's* own V.90D
# state remains in that segment, rather than letting wall-clock replay run past
# the segment while the caller is still responding.  This is a diagnostic
# surrogate for a reactive peer, not a firmware path.
def _parse_tx_prime_sync(spec: str):
    if not spec:
        return None
    path, start_s, end_s, off_s, mapping = spec.split(':', 4)
    data = Path(path).read_bytes()
    milestones = {}
    for item in mapping.split(','):
        state, _, window = item.partition('@')
        first, _, last = window.partition('-')
        milestones[int(state, 16)] = (
            int(float(first) * 8000),
            int(float(last) * 8000) if last else None)
    return (data, int(float(start_s) * 8000), int(float(end_s) * 8000),
            int(float(off_s) * 8000), milestones)


TX_PRIME_SYNC = _parse_tx_prime_sync(
    os.environ.get('EICON_TX_PRIME_SYNC', ''))
# Diagnostic only: follow the far end's state instead of the replaying
# modem's lagging state. A real peer does this through its demodulator; this
# file bridge only tests whether the segment must be held until the caller has
# answered it.
TX_PRIME_SYNC_PEER_STATE_FILE = os.environ.get(
    'EICON_TX_PRIME_SYNC_PEER_STATE_FILE', '')
PUBLISH_TRN_STATE_FILE = os.environ.get('EICON_PUBLISH_TRN_STATE_FILE', '')
# EICON_TX_GAP=<on_ms>:<off_ms>:<start_s>:<end_s>: cyclically pass this end's own
# produced transmit for on_ms then zero it for off_ms, over [start_s, end_s). On
# the answerer this inserts V.90D Phase-3 *segment gaps* into its own generated
# probe (whatever the modulator emits) without substituting a recording -- the
# question being whether the caller's 0x0092 detector needs the gap structure the
# stalled probe lacks, which would make gap insertion a real v90d generation fix.
def _parse_tx_gap(spec: str):
    if not spec:
        return None
    on_ms, off_ms, start_s, end_s = spec.split(':')
    return (int(float(on_ms) * 8), int(float(off_ms) * 8),
            int(float(start_s) * 8000), int(float(end_s) * 8000))


TX_GAP = _parse_tx_gap(os.environ.get('EICON_TX_GAP', ''))
# EICON_EVENT_LOG=<period_samples>[:<overlay_hex>]: on the given overlay (default
# the V.90A caller 0x026B) log the receive detector flag DM(0x10F3) and its
# threshold DM(0x20F7) every <period> samples, so a flag that changes while the
# outer state does not (the 0x0092 self-loop) is still visible.
def _parse_event_log(spec: str):
    if not spec:
        return None
    fields = spec.split(':')
    period = int(fields[0])  # 0 = log on every flag change and report run length
    overlay = int(fields[1], 16) if len(fields) > 1 and fields[1] else 0x026B
    return (period, overlay)


EVENT_LOG = _parse_event_log(os.environ.get('EICON_EVENT_LOG', ''))

# EICON_DM_SAMPLE=<addr>[,<addr>...]:<period_samples>[:<overlay_hex>]: log a set
# of DM words every <period> line samples while one overlay is resident.  This
# is the generalisation EICON_EVENT_LOG's fixed detector-flag list wanted: the
# open question at the end of docs/analysis/06 is a *rate* -- how fast
# DM(0x2182) fills against what PM 0x0DD0 drains -- and a rate needs the same
# words sampled on a fixed clock, not a write-watch that reports only the
# storing PC.  Values print signed as well as hex because the queue depths are
# compared against small literals (`- 9`, `- 2`, `- 1`).
def _parse_dm_sample(spec: str):
    if not spec:
        return None
    fields = spec.split(':')
    addrs = tuple(int(f, 0) for f in fields[0].split(',') if f.strip())
    if not addrs:
        return None
    period = int(fields[1]) if len(fields) > 1 and fields[1] else 1
    overlay = int(fields[2], 16) if len(fields) > 2 and fields[2] else None
    # A per-line-sample rate needs period 1, and period 1 over a whole call is
    # 8000 lines a second.  <after_s> and <budget> bound it to one window, which
    # is what separates a rate measurement from a log flood.
    after = float(fields[3]) if len(fields) > 3 and fields[3] else 0.0
    budget = int(fields[4]) if len(fields) > 4 and fields[4] else 0
    return (addrs, max(1, period), overlay, int(after * 8000), budget)


DM_SAMPLE = _parse_dm_sample(os.environ.get('EICON_DM_SAMPLE', ''))
# EICON_ANALOG_TX_MUTE_OVERLAY=<id>[,<id>]: hold the Analog caller's transmit at
# silence for exactly as long as one overlay is resident. V.90 9.3.2.4 has the
# analogue modem terminate Ja and transmit silence in the middle of Phase 3, and
# the digital end's state 0x0060 waits on a detector that reads the line then;
# ours transmits continuously. A wall-clock window cannot test that -- these runs
# are host-bound and the same seconds land in a different phase each time -- so
# the gate is the page. It is a stand-in: it makes the far end see a line the
# near end did not produce, and says what the answerer would do, not what the
# caller does.
MUTE_OVERLAY = tuple(int(f, 0)
                     for f in os.environ.get('EICON_ANALOG_TX_MUTE_OVERLAY',
                                             '').split(',') if f.strip())
# Overlay ids that gate watch arming on this backend; see _arm_watches.
WATCH_OVERLAY = tuple(int(f, 0)
                      for f in os.environ.get('EICON_WATCH_OVERLAY', '').split(',')
                      if f.strip())
# EICON_WATCH_AFTER=<seconds> holds overlay-gated arming until the call has
# also run this long, and it is the companion the overlay gate needed.
#
# Residency is not the same thing as a page having anything to look at.  On the
# V.90A caller the page becomes resident at ~9.4 s and the answerer transmits
# *nothing* until ~14.6 s, so a budgeted watch armed on residency alone spends
# its whole budget on five seconds of silence and reports the received sample as
# a constant.  Sessions 249-251 read six commits' worth of downstream findings
# -- "RXSAMPLE is zero all call", "the source ring is zero", "the demodulator's
# input is the constant 4" -- off exactly that window; every one of them is a
# photograph of a silent line, and all of them dissolve when the same watch is
# armed after the wire comes up.  This is the same trap EICON_DUMP_PM's
# trailing `:<seconds>` exists for, one level up.
WATCH_AFTER = float(os.environ.get('EICON_WATCH_AFTER', '0') or 0)
TICK_SECONDS = SAMPLES_PER_PACKET / 8000
LAW_INFO = {'pcmu': (0, 0xFF, 'PCMU'), 'pcma': (8, 0xD5, 'PCMA')}
# Every page in the bootpage table at DM(0x31D5), which
# `dial_tikrnl_drive.py --bootpage-table` prints. A page missing from here is
# reported as "no valid overlay page", and 5, 9 and 17 were all missing while
# their overlays loaded perfectly well -- page 5 in particular served
# 0x026F HV34.F34 on every pass and still read as an unsupported page, which
# is a log line that invents a blocker. Take the names from the table, not
# from what a page is assumed to do.
PAGE_NAMES = {0: 'DIAL', 1: 'V.22', 2: 'V.32', 3: 'FSK', 4: 'FAX',
              5: 'HV.34', 6: 'V.8', 7: 'INFO (V.34/V.90 phase 2)', 8: 'V.34',
              9: 'DIAL', 10: 'protocol', 11: 'AT offline', 12: 'AT online',
              13: 'V.90 APCM', 14: 'V.90 DPCM', 15: 'fax protocol',
              16: 'low-level/FAX partial', 17: 'DIAL'}


def status_block_is_scratch(dm) -> bool:
    """Is DM 0x3fb0..0x3fca currently somebody else's buffer?

    The status block is only the outer state machine's while that machine is
    running.  When it stops, the INFO overlay's bit-reversing block copy at
    PM 0x3b24..0x3b27 takes the same DM over as scratch and rewrites every
    word of it -- thousands of times per call -- so `bootpage`, `TrnProgress`
    and both Rstatus words go on reading as though the modem were doing
    something, and are not.  Session 136.

    `TrnProgress` is the discriminator.  Every legitimate write of DM(0x3fc2)
    is a small state number: 300,000 consecutive writes were logged and the
    high byte was zero in all of them, across every page.  A nonzero high byte
    therefore means the block is not being published by its owner.
    """
    return bool(dm[0x3FC2] & 0xFF00)


RSTATUS_CH_BITS = {15: 'change_h', 13: 'speed_tx', 12: 'ratechange',
                   11: 'speed_rx', 10: 'CTS', 9: 'DSR', 8: 'DCD',
                   7: 'change_l', 4: 'sq_alarm', 3: 'dial_pending',
                   2: 'sec_tx_request', 1: 'sec_rx_present', 0: 'sec_rx_data'}
RSTATUS_BITS = {13: 'CI', 12: 'online', 11: 'ring_valid', 10: 'core',
                9: 'autodial_done', 8: 'boot_request', 7: 'flow_blocked',
                6: 'booting', 5: 'test', 4: 'loop2', 3: 'ring',
                2: '1300Hz', 1: 'energy', 0: 'zero_cross'}
DI_CONTROL_BITS = {15: 'tx_request', 14: 'rx1_valid', 13: 'rx0_valid',
                   11: 'codec_clocking', 10: 'slave', 9: 'sync'}
CHANGE_BITS = {15: 'rstatus_ch', 14: 'rstatus', 13: 'trnprogress'}
WSTATUS_BITS = {15: 'secondary_tx_present', 14: 'secondary_tx_data',
                13: 'change_wdb', 12: 'boot_finished', 4: 'txdog_changed'}


def flag_names(value: int, definitions: dict[int, str]) -> str:
    names = [name for bit, name in definitions.items() if value & (1 << bit)]
    return '|'.join(names) if names else '-'


def parse_sip(data: bytes) -> tuple[str, dict[str, str], str]:
    text = data.decode('latin1', errors='replace')
    head, _, body = text.partition('\r\n\r\n')
    lines = head.split('\r\n')
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ':' in line:
            name, value = line.split(':', 1)
            key = name.strip().lower()
            headers[key] = headers.get(key, '') + (',' if key in headers else '') + value.strip()
    return lines[0], headers, body


def sip_tagged_to(value: str, tag: str) -> str:
    return value if re.search(r'(?:^|;)\s*tag=', value, re.I) else f'{value};tag={tag}'


def local_address_for(peer: tuple[str, int], bound: str, advertised: str | None) -> str:
    if advertised:
        return advertised
    if bound not in ('0.0.0.0', '::'):
        return bound
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(peer)
        return probe.getsockname()[0]
    finally:
        probe.close()


def parse_g711_sdp(body: str, sip_peer: tuple[str, int], payload_type: int) -> tuple[str, int] | None:
    address = sip_peer[0]
    session_c = re.search(r'(?im)^c=IN IP4\s+([^\s]+)', body)
    if session_c:
        address = session_c.group(1)
    media = re.search(r'(?im)^m=audio\s+(\d+)\s+RTP/AVP\s+([^\r\n]+)', body)
    if not media:
        return None
    payloads = {int(x) for x in re.findall(r'\d+', media.group(2))}
    if payload_type not in payloads:
        return None
    media_tail = body[media.end():]
    media_c = re.search(r'(?im)^c=IN IP4\s+([^\s]+)', media_tail)
    if media_c:
        address = media_c.group(1)
    return address, int(media.group(1))


def rtp_payload(packet: bytes, payload_type: int) -> tuple[int, int, bytes] | None:
    if len(packet) < 12 or packet[0] >> 6 != 2:
        return None
    cc = packet[0] & 0x0F
    offset = 12 + 4 * cc
    if len(packet) < offset:
        return None
    if packet[0] & 0x10:
        if len(packet) < offset + 4:
            return None
        words = struct.unpack_from('!H', packet, offset + 2)[0]
        offset += 4 + 4 * words
    if len(packet) < offset:
        return None
    end = len(packet)
    if packet[0] & 0x20:
        padding = packet[-1]
        if not padding or padding > end - offset:
            return None
        end -= padding
    pt = packet[1] & 0x7F
    seq, timestamp = struct.unpack_from('!HI', packet, 2)
    return seq, timestamp, packet[offset:end] if pt == payload_type else b''


def contact_uri(contact: str, fallback: str) -> str:
    """The remote target from a Contact header, or `fallback` if unusable.

    Contact is `<sip:user@host:port>;expires=...` or a bare URI, and the
    angle-bracket form is the one that carries parameters belonging to the
    header rather than the URI -- so taking everything up to the first `;`
    without looking for brackets first gets the common case wrong.
    """
    inner = re.search(r'<([^>]+)>', contact)
    if inner:
        return inner.group(1).strip()
    bare = contact.split(';')[0].strip()
    return bare if bare.startswith('sip:') else fallback


def build_inbound_bye(*, target: str, via_host: str, via_port: int,
                      branch: str, from_header: str, local_tag: str,
                      to_header: str, call_id: str, cseq: int) -> str:
    """The BYE that ends a call this endpoint answered.

    Kept apart from the socket so the message can be asserted directly: the
    role swap is the part that is easy to get wrong and impossible to see in
    a log that only shows what we sent being ignored.
    """
    if 'tag=' not in from_header:
        from_header = f'{from_header};tag={local_tag}'
    return '\r\n'.join([
        f'BYE {target} SIP/2.0',
        f'Via: SIP/2.0/UDP {via_host}:{via_port};branch=z9hG4bK{branch};rport',
        'Max-Forwards: 70',
        f'From: {from_header}',
        f'To: {to_header}',
        f'Call-ID: {call_id}',
        f'CSeq: {cseq} BYE',
        'Content-Length: 0', '', ''])


@dataclass
class Call:
    sip_peer: tuple[str, int]
    rtp_peer: tuple[str, int]
    call_id: str
    local_tag: str
    card: Card
    analog_line: object | None = None
    reactive_engine: object | None = None
    v34_mailbox: object | None = None
    analog_digits_reported: int = 0
    # Enough of the inbound dialog to hang up on the caller. A UAS BYE swaps
    # the roles the INVITE established: our To becomes the From and carries
    # our tag, the caller's From becomes the To with its own tag, and the
    # request goes to the remote target from Contact rather than to the AOR.
    # Without these the endpoint can only ever wait to be hung up on, which
    # leaves the far end holding a call the emulator has already forgotten.
    remote_from: str = ''
    local_to: str = ''
    target: str = ''
    cseq: int = 0
    rx: collections.deque[int] = field(default_factory=collections.deque)
    tx_seq: int = field(default_factory=lambda: random.randrange(65536))
    tx_timestamp: int = field(default_factory=lambda: random.randrange(2**32))
    ssrc: int = field(default_factory=lambda: random.randrange(2**32))
    next_tick: float = field(default_factory=time.monotonic)
    packets: int = 0
    samples: int = 0
    bootpage: int = -1
    trn_progress: int = -1
    rstatus_ch: int = -1
    rstatus: int = -1
    logged_overlay_switches: int = 0
    logged_l1l2_injections: int = 0
    di_control: int = -1
    baud_info: int = -1
    info_mode_selector: int = -1
    info_variant: int = -1
    v90d_state_key: tuple[int, ...] | None = None
    v90d_detect_peak: int = 0
    v90a_state_key: tuple[int, ...] | None = None
    # EICON_RX_REACT state: the last outer state word seen, the sample it was
    # first seen at, and the current stimulus (0 = pass-through, 1 = mute).
    react_state: int = -1
    react_since: int = 0
    react_mode: int = 0
    react_flips: int = 0
    # EICON_RX_PRIME_SYNC: the running file-cursor offset (in file samples,
    # relative to the window start) and the set of milestones already anchored.
    prime_sync_offset: int | None = None
    prime_sync_seen: set = field(default_factory=set)
    # Windowed milestones: the state whose segment is currently being held, and
    # the sample it was entered at, so the cursor can loop inside the segment.
    prime_hold_state: int = -1
    prime_hold_since: int = 0
    prime_peer_state: int = -1
    prime_peer_read_sample: int = -160
    # EICON_TX_FILE_STATE: live answerer state and the sample at which its
    # selected reference segment became active.
    tx_state_key: int = -1
    tx_state_since: int = 0
    # EICON_TX_PRIME_SYNC: answerer-side state-held downstream recording.
    tx_prime_hold_state: int = -1
    tx_prime_hold_since: int = 0
    tx_prime_peer_state: int = -1
    tx_prime_peer_read_sample: int = -160
    # EICON_EVENT_LOG book-keeping: last detector flag seen and the sample it
    # last changed at, so quiet-run lengths can be read off directly.
    event_last_flag: int = -1
    event_last_change: int = 0
    # EICON_RX_PRIME_LEVEL: running sum of squares of the *live* received
    # sample (the one the AGC trained on), the scale finally chosen, and the
    # recording's own measured RMS.
    prime_live_sq: float = 0.0
    prime_live_n: int = 0
    prime_live_rms: float = 0.0    # the most recent non-silent block's RMS
    prime_scale: float | None = None
    # EICON_DM_SAMPLE: lines emitted so far, against the spec's budget.
    dm_sample_lines: int = 0
    # EICON_RX_SWEEP: the step index currently being held, and the running
    # phase, kept continuous within a step so each step is a clean tone.
    rx_sweep_step: int = -1
    rx_sweep_phase: float = 0.0
    # True while the current step is inside its tone burst, so a DM sample can
    # be attributed to the tone rather than to the primed signal between bursts.
    rx_sweep_on: bool = False
    # Low-rate V.34 and V.90 both reach data and then leave it. Keep one
    # second of low-cost 20 ms receiver snapshots so the local retrain marker
    # can dump what led to it instead of only showing the restarted page.
    retrain_history: collections.deque[tuple[int, ...]] = field(
        default_factory=lambda: collections.deque(maxlen=50))
    retrain_reason: int = -1
    retrain_trn: int = -1
    status_block_scratch: bool = False
    # Media pacing. The modem's clock is virtual, so RX jitter is absorbed as
    # latency (hold the clock until the packet lands) rather than as silence
    # substituted into the sequence the far modem is measuring.
    rx_started: bool = False
    # Samples of bearer time served before this end's modem was on the line.
    # See Endpoint.setup_gap_samples: the bearer is up and carrying idle PCM
    # while the far end is still dialling, ringing or waiting to be answered.
    gap_samples: int = 0
    rx_hold_until: float | None = None
    # True after one starvation episode has exhausted its grace period. Keep
    # using the normal silence/recovery path until RTP refills the queue;
    # otherwise every recovered quantum would start a fresh hold and the
    # virtual modem would advance only once per grace period.
    rx_starvation_exhausted: bool = False
    # Absolute deadline shared by repeated starvation episodes. A periodic
    # packet refill must not restart the starvation grace indefinitely.
    rx_starvation_deadline: float | None = None
    # When to look again after a clock hold. Separate from next_tick so that
    # waiting for a late packet does not move the media schedule.
    rx_retry_at: float = 0.0
    rx_holds: int = 0
    # Last received RTP quantum, used only by the opt-in continuity mode when
    # the peer's packet stream briefly starves.
    rx_last_codes: list[int] | None = None
    # Number of consecutive data-mode quanta concealed with rx_last_codes.
    # Repeating a modem symbol stream indefinitely preserves the carrier clock
    # but eventually destroys LAPM framing; after a short grace the normal
    # jitter hold/silence recovery must decide how to advance.
    rx_repeat_count: int = 0
    # Produced quanta waiting for their turn on the wire, and the wire clock
    # that hands them out. The emulator fills this as fast as received audio
    # lets it; `next_send` is a strict 20 ms schedule that never moves except
    # on an underrun. See EiconSipEndpoint.service_transmit.
    tx_queue: collections.deque[bytes] = field(
        default_factory=collections.deque)
    tx_pending: bytearray = field(default_factory=bytearray)
    tx_last_payload: bytes | None = None
    tx_repeat_count: int = 0
    next_send: float = 0.0
    tx_underruns: int = 0
    media_trace: object = None
    producer_profile: object = None
    data_rx_resume: object = None
    tx_queue_low: int = 1 << 30
    tx_sends: int = 0
    tx_thread: object = None
    tx_stop: object = None
    tx_wake: threading.Event = field(default_factory=threading.Event)
    # The level of what the modem is handed, accumulated per sample and
    # reported per second. See EiconSipEndpoint.receive_health.
    rx_energy: float = 0.0
    rx_energy_samples: int = 0
    rx_peak_high: int = 0
    rx_peak_low: int = 0
    reported_rx_second: int = -1
    rx_substituted: int = 0
    rx_dropped: int = 0
    hold_time: float = 0.0
    # Warned once that this run is host-bound and its cycle counts are not
    # comparable with an unloaded one. See the check in the media report.
    host_bound_warned: bool = False
    catchup_deferrals: int = 0
    over_budget_ticks: int = 0
    worst_tick: float = 0.0
    # Where a 20 ms quantum's wall time goes: the data pump and everything
    # else in the sample loop, the G.711 encode and sendto, and the V.42/PPP
    # service. Their sum is `tick_seconds`, and 20 ms minus its mean is the
    # headroom this rig has to give back after a stall.
    tick_seconds: float = 0.0
    tick_count: int = 0
    pump_seconds: float = 0.0
    send_seconds: float = 0.0
    link_seconds: float = 0.0
    diag_seconds: float = 0.0
    tick_histogram: list[int] = field(default_factory=lambda: [0] * 21)
    reported_second: int = -1
    reported_counters: tuple[int, ...] = ()
    dil_reported: bool = False
    at_connected: bool = False


class CrashSafeWave:
    """Streaming PCM WAV whose header and payload survive an abrupt exit."""

    def __init__(self, path: Path):
        self.file = path.open('w+b', buffering=0)
        self.data_bytes = 0
        self.writes = 0
        self._patch_header()

    def _patch_header(self) -> None:
        self.file.seek(0)
        self.file.write(struct.pack('<4sI4s4sIHHIIHH4sI',
                                    b'RIFF', 36 + self.data_bytes, b'WAVE',
                                    b'fmt ', 16, 1, 1, 8000, 16000, 2, 16,
                                    b'data', self.data_bytes))
        self.file.seek(0, 2)

    def write(self, pcm: bytes) -> None:
        self.file.write(pcm)
        self.data_bytes += len(pcm)
        self.writes += 1
        # Patch once per second. At worst an unclean exit leaves a valid WAV
        # header one second short; the raw PCM remains present after it.
        if self.writes % 50 == 0:
            self._patch_header()

    def close(self) -> None:
        self._patch_header()
        self.file.close()


class RtpCapture:
    """Write both RTP directions as PCAP, raw G.711, and listenable WAV."""

    def __init__(self, prefix: Path, law: str):
        prefix.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.pcap = prefix.with_suffix('.rtp.pcap').open('wb', buffering=0)
        self.pcap.write(struct.pack('<IHHIIII', 0xA1B2C3D4, 2, 4, 0, 0,
                                    65535, 101))  # LINKTYPE_RAW
        law_suffix = '.ulaw' if law == 'pcmu' else '.alaw'
        self.alaw = prefix.with_suffix(law_suffix).open('wb', buffering=0)
        self.wav = CrashSafeWave(prefix.with_suffix('.wav'))
        self.rx_alaw = prefix.with_suffix('.rx' + law_suffix).open('wb', buffering=0)
        self.rx_wav = CrashSafeWave(prefix.with_suffix('.rx.wav'))
        self.law_suffix = law_suffix
        # `.rx<law>` is the stream as it arrived off the wire, written from the
        # RTP reader. It is *not* what the modem is handed: between the two sit
        # the jitter queue, the rx guard's silence substitution and the setup
        # gap. Session 249 could not tell whether that difference is why a live
        # caller loses the CM its own recording produces in replay, because
        # nothing recorded the handover point. `EICON_DUMP_FED_RX=1` does:
        # `.fed<law>` is one codeword per sample in the order frame_fast saw
        # them, so `cmp` against `.rx<law>` is the whole comparison, and
        # `.fed.word.bin` is the int16 line_rx_word() actually passed, for the
        # case where the codewords agree and the words do not.
        self.fed = None
        self.fed_word = None
        if os.environ.get('EICON_DUMP_FED_RX', '0') not in ('0', ''):
            self.fed = prefix.with_suffix('.fed' + law_suffix).open('wb')
            self.fed_word = prefix.with_suffix('.fed.word.bin').open('wb')
            print(f'[capture] dumping the samples handed to frame_fast to '
                  f'{prefix.name}.fed{law_suffix} and {prefix.name}.fed.word.bin')
        self.diag = prefix.with_suffix('.adsp.csv').open('w', buffering=1)
        self.diag_dm = prefix.with_suffix('.adsp-dm.bin').open('wb', buffering=0)
        # V2 retains the complete 256-word memory-mapped data-pump interface:
        # write database 0x3EE0-0x3F5F followed by read database
        # 0x3F60-0x3FDF (ADDSP guide §§5.3 and 6.5).
        self.diag_dm.write(b'EADSPDM2')  # uint64 sample + 256 uint16 LE per record
        self.diag_scc = prefix.with_suffix('.adsp-scc.bin').open('wb', buffering=0)
        # Per record: sample, SCC ptr, 0x50 SCC words, then 16 x (ptr, 64 words).
        self.diag_scc.write(b'EADSPSCC1')
        self.diag.write('sample,seconds,bootpage,overlay,trnprogress,rstatus_ch,rstatus,'
                        'change_flags,dbs_rstatus_ch,dbs_rstatus,dbs_trnprogress,'
                        'eye0,eye1,eye2,info_rx_event,info_rx_complete,info_rx_parser,'
                        'v8_result,v8_line_result,v8_pending_page,v8_tx_complete,v8_handoff_count,'
                        'event_struct_ptr,data_struct_ptr,dce_scc_struct_ptr,'
                        'info_timer_hi,info_timer_lo,info_internal_progress,info_state_vector,'
                        'info_test0,info_test1,info_test2,info_test3,info_test4,'
                        'rx_ptr,rx_value,tx_ptr,tx_value,'
                        'datagram_rate,gen_control,di_control,rxd0,rxd1,baud_info,'
                        'info_mode_selector,info_variant,info_fft_span,info_fft_count,'
                        'info_fft_stride,info_result_ptr,info_sequence_reset,'
                        'detector_bit,detector_event,detector_word,detector_count,'
                        'detector_parser,wstatus,'
                        'v90d_outer_ptr,v90d_outer_state,v90d_outer_dwell,'
                        'v90d_outer_next0,v90d_outer_next1,v90d_outer_next2,v90d_outer_next3,'
                        'v90d_outer_test0,v90d_outer_test1,v90d_outer_test2,v90d_outer_test3,'
                        'v90d_outer_pretest,v90d_inner_ptr,v90d_inner_state,v90d_inner_dwell,'
                        'v90d_outer_mode,v90d_inner_flag,v90d_flag_source,'
                        'v90d_flag_input,v90d_flag_scale,v90d_flag_decoded,'
                        'v90d_result_lo,v90d_result_hi,v90d_global_countdown,'
                        # DM(0x3F87) is the guide's RTDelay, round trip delay
                        # in 10 ms units -- not a DIL counter, which is what
                        # this column was called from Session 87 until 207.
                        # docs/addsp_database.md trap 2. DM(0x3F8B)/DM(0x3F8E)
                        # fall in a reserved run and keep their local names.
                        'dil_flag,rtdelay,dil_measure,'
                        # The read database quality block; see
                        # docs/addsp_database.md for the addressing, and read
                        # it before adding another location here. The eye
                        # samples are already above as eye0/eye1/eye2 at
                        # DM(0x3F9C..0x3F9E) -- they were briefly duplicated
                        # here at 0x3F1C, which is what you get by feeding
                        # guide 6.6's read-relative "location 3C" into the
                        # write-side formula. It reads zero, and looks exactly
                        # like an eye that is not being generated.
                        #
                        # SNRatio is 10log(average signal power / average
                        # squared error) off the received phase-point diagram,
                        # in half dB from 8 dB at 0x00 -- the same quantity
                        # slmodemd prints as its own SNR. INR is V.32 only.
                        #
                        # The rest of the quality block, added after a whole-
                        # window diff of a V.32 and a V.34/V.90 call showed all
                        # five moving and none of them recorded. They are the
                        # measurements a receiver makes about the line it is
                        # being handed, which is the open question on V.32:
                        # slmodemd scores our transmit at 8 dB while our own
                        # SNRatio reads 29-40 dB on the same G.711 path.
                        # FarEchoPhaseRoll is measured on V.34 only.
                        'snratio,inr,signalquality,'
                        'freqoffset,timoffset,phasejit,peakphaserr,'
                        'farechophaseroll,symbolrate,rxlevel,'
                        # The echo and line-probe block, added in Session 207.
                        # Every one of these reads a constant 0x0000 across all
                        # 28 archived captures, whole call, both modulations,
                        # while FarEchoPhaseRoll, Signalquality and RTDelay
                        # vary in the same records -- which is the positive
                        # control that says the read half is live and these
                        # four are never written. SNRPROB is the projected
                        # slicer SNR, the same quantity the INFO1d projected
                        # rate is built from.
                        'eclevel,nearectlevel,farectlevel,snrprob,'
                        # The V.90 upstream rate ladder, added because the
                        # rates it settles on are quantised and nothing was
                        # recording the word that quantises them. DM(0x0FCF)
                        # is the quality the ceiling DM(0x20BA) is derived
                        # from, and across the archive that ceiling follows
                        # 100/sqrt(quality) closely enough to predict every
                        # observed rate. What is missing is any quality
                        # between 0x5c and 0xd1, or between 0xe9 and 0x196 --
                        # exactly the bands that would select 19200, 21600,
                        # 24000 and 14400, which is why no call has ever used
                        # them. One value per call, sampled when the rate word
                        # changed, cannot say whether that is the metric or
                        # the sampling; a per-tick series can. The two masks
                        # are here to stay honest about the alternative: they
                        # have permitted every rate from 4800 up on every call
                        # measured, so nothing is locked out by a mask.
                        'upstream_quality,upstream_ceiling,'
                        'upstream_peer_mask,upstream_local_mask,'
                        # One-frame local retrain reason markers. Runtime
                        # page-14 PM 0x2f49/0x2f47 selects 0x5678/0x5679,
                        # PM 0x2f4a publishes it, and PM 0x2f4e sets controller
                        # word DM(0x2111)=7. CSV cadence can miss the marker, so
                        # --trace-retrain also checks it every sample.
                        'retrain_reason,retrain_controller,retrain_data_exit_input,'
                        # The line-side receive path is intentionally scalar,
                        # unlike the transmit resampler's 20-word ring. In
                        # pointer mode, runtime TIKRNL PM 0x070b..0x070c stores
                        # each selected SPORT sample through ShellInptr before
                        # calling Core8kRoutine at PM 0x0771. ShellInptr starts
                        # at DM(0x2B00); V.22FC later points it at DM(0x3763).
                        # V.34 queues samples internally through the pointers
                        # at DM(0x228F/0x2290), with count DM(0x2291). V90D's
                        # DIL path has a 20-word filtered-sample ring whose
                        # read/write pointers are DM(0x25B9/0x25BA), followed
                        # by a 36-word delay-alignment ring at DM(0x2062).
                        # Record both boundaries so a stopped internal consumer
                        # is distinguishable from a missing SPORT publication.
                        'page_rx_sample,kernel_rx_buffer,'
                        'v34_rx_read_ptr,v34_rx_write_ptr,v34_rx_count,'
                        'v90d_filter_read_ptr,v90d_filter_write_ptr,'
                        'v90d_alignment_ptr,'
                        'page_tx_count,page_tx_write_ptr,page_tx_read_ptr\n')
        self.ip_id = 0
        self.prefix = prefix
        self.law = law

    @staticmethod
    def ip_checksum(header: bytes) -> int:
        total = sum(struct.unpack(f'!{len(header) // 2}H', header))
        total = (total & 0xFFFF) + (total >> 16)
        total = (total & 0xFFFF) + (total >> 16)
        return (~total) & 0xFFFF

    @staticmethod
    def decode_alaw(code: int) -> int:
        value = code ^ 0x55
        sample = (value & 0x0F) << 4
        segment = (value & 0x70) >> 4
        if segment == 0:
            sample += 8
        elif segment == 1:
            sample += 0x108
        else:
            sample = (sample + 0x108) << (segment - 1)
        return sample if value & 0x80 else -sample

    @staticmethod
    def decode_ulaw(code: int) -> int:
        value = (~code) & 0xFF
        sample = (((value & 0x0F) << 3) + 0x84) << ((value & 0x70) >> 4)
        sample -= 0x84
        return -sample if value & 0x80 else sample

    def write(self, rtp: bytes, payload: bytes, source: tuple[str, int],
              destination: tuple[str, int], outbound: bool, *, wall_ns: int | None = None) -> None:
        if wall_ns is None:
            wall_ns = time.time_ns()
        # The transmit direction is written by the wire-clock thread and the
        # receive direction by the main loop, into the same pcap and the same
        # ip_id counter. Interleaved records would be a capture that is not
        # what went on the wire, which is the one thing this file has to be.
        with self.lock:
            self._write(rtp, payload, source, destination, outbound, wall_ns)

    def _write(self, rtp: bytes, payload: bytes, source: tuple[str, int],
               destination: tuple[str, int], outbound: bool, wall_ns: int) -> None:
        udp_len = 8 + len(rtp)
        ip_len = 20 + udp_len
        ip = struct.pack('!BBHHHBBH4s4s', 0x45, 0, ip_len, self.ip_id,
                         0, 64, socket.IPPROTO_UDP, 0,
                         socket.inet_aton(source[0]),
                         socket.inet_aton(destination[0]))
        checksum = self.ip_checksum(ip)
        ip = ip[:10] + struct.pack('!H', checksum) + ip[12:]
        udp = struct.pack('!HHHH', source[1], destination[1], udp_len, 0)
        packet = ip + udp + rtp
        sec, usec = divmod(wall_ns // 1000, 1_000_000)
        record = struct.pack('<IIII', sec, usec, len(packet), len(packet)) + packet
        self.pcap.write(record)
        alaw = self.alaw if outbound else self.rx_alaw
        wav = self.wav if outbound else self.rx_wav
        alaw.write(payload)
        decode = self.decode_ulaw if self.law == 'pcmu' else self.decode_alaw
        pcm = b''.join(struct.pack('<h', decode(code)) for code in payload)
        wav.write(pcm)
        self.ip_id = (self.ip_id + 1) & 0xFFFF

    def write_diag(self, sample: int, card: Card) -> None:
        # Same files as write(), from the main loop only, but the pcap's
        # neighbours are shared and the diagnostic writes are large.
        with self.lock:
            self._write_diag(sample, card)

    def _write_diag(self, sample: int, card: Card) -> None:
        dm = card.dm
        values = (sample, sample / 8000, dm[0x3FB0], card.resident,
                  dm[0x3FC2], dm[0x3FC0], dm[0x3FC1], dm[0x3FA2],
                  dm[0x3FA3], dm[0x3FA4], dm[0x3FA5],
                  dm[0x3F9C], dm[0x3F9D], dm[0x3F9E],
                  dm[0x0685], dm[0x0686], dm[0x16BD],
                  dm[0x3EAA], dm[0x3FC4], dm[0x0491], dm[0x075B], dm[0x06B3],
                  dm[0x3F70], dm[0x3F71], dm[0x3F76],
                  dm[0x1647], dm[0x1650], dm[0x1652], dm[0x1679],
                  dm[0x1696], dm[0x1697], dm[0x1698], dm[0x1699], dm[0x169A],
                  dm[0x3F0F], dm[dm[0x3F0F] & 0x3fff] if dm[0x3F0F] else 0,
                  dm[0x3FB4], dm[dm[0x3FB4] & 0x3fff] if dm[0x3FB4] else 0,
                  dm[0x3F60], dm[0x3F9F], dm[0x3FAD], dm[0x3FAE], dm[0x3FAF],
                  dm[0x3FBB], dm[0x3F94], dm[0x16B6], dm[0x16C5], dm[0x16C6],
                  dm[0x16C7], dm[0x15F3], dm[0x0E4C], dm[0x060F], dm[0x198E],
                  dm[0x198F], dm[0x19CD], dm[0x19CF], dm[0x3EEE],
                  dm[0x120F], dm[0x1FF7], dm[0x1FF6],
                  dm[0x1FF8], dm[0x1FF9], dm[0x1FFA], dm[0x1FFB],
                  dm[0x1FFC], dm[0x1FFD], dm[0x1FFE], dm[0x1FFF], dm[0x2000],
                  dm[0x204A], dm[0x2008], dm[0x2007],
                  dm[0x1FE9], dm[0x2004], dm[0x0AD5], dm[0x0DD7], dm[0x0ACF],
                  dm[0x0A56], dm[0x206D], dm[0x206E], dm[0x20E0],
                  dm[0x3F8B], dm[0x3F87], dm[0x3F8E],
                  dm[0x3F7D], dm[0x3F84], dm[0x3F86],
                  dm[0x3F7E], dm[0x3F7F], dm[0x3F82], dm[0x3F83],
                  dm[0x3F7C], dm[0x3F65], dm[0x3F78],
                  dm[0x3F79], dm[0x3F7A], dm[0x3F7B], dm[0x3F85],
                  dm[0x0FCF], dm[0x20BA], dm[0x1E3F], dm[0x210B],
                  dm[0x3F8A], dm[0x2111], dm[0x20B8],
                  dm[0x3763], dm[0x2B00],
                  dm[0x228F], dm[0x2290], dm[0x2291],
                  dm[0x25B9], dm[0x25BA], dm[0x2062],
                  dm[0x3761], dm[0x3765], dm[0x3768])
        self.diag.write(f'{values[0]},{values[1]:.6f},' +
                        ','.join(f'0x{value:04x}' for value in values[2:]) + '\n')
        # Preserve every defined, reserved and spare word in the complete
        # memory-mapped interface.  Reserved words are especially useful when
        # reverse-engineering firmware because they are undocumented but live;
        # spare words establish that no hidden state was present.
        snapshot = [dm[0x3EE0 + offset] for offset in range(256)]
        self.diag_dm.write(struct.pack('<Q256H', sample, *snapshot))
        scc_ptr = dm[0x3F76] & 0x3fff
        valid_scc = scc_ptr != 0 and scc_ptr + 0x50 <= 0x4000
        scc = ([dm[scc_ptr + offset] for offset in range(0x50)]
               if valid_scc else [0] * 0x50)
        record = bytearray(struct.pack('<QH80H', sample, scc_ptr, *scc))
        descriptor_offsets = ([0x06 + 3 * i for i in range(8)] +
                              [0x1E + 3 * i for i in range(8)])
        for descriptor in descriptor_offsets:
            pointer = scc[descriptor + 2] & 0x3fff if valid_scc else 0
            data = ([dm[pointer + i] if pointer + i < 0x4000 else 0
                     for i in range(64)] if pointer else [0] * 64)
            record.extend(struct.pack('<H64H', pointer, *data))
        self.diag_scc.write(record)

    def write_fed(self, code: int, line_word: int) -> None:
        """Record one sample at the point it is handed to the modem.

        Called from the media loop only, and buffered: this is one byte and one
        word a sample against a 20 ms budget the pump already spends 5 ms of.
        """
        if self.fed is None:
            return
        self.fed.write(bytes((code & 0xFF,)))
        word = line_word & 0xFFFF
        self.fed_word.write(struct.pack('<h', word - 0x10000 if word >= 0x8000
                                        else word))

    def close(self) -> None:
        if self.fed is not None:
            self.fed.close()
            self.fed_word.close()
        self.pcap.close()
        self.alaw.close()
        self.rx_alaw.close()
        self.wav.close()
        self.rx_wav.close()
        self.diag.close()
        self.diag_dm.close()
        self.diag_scc.close()
        print(f'[capture] wrote {self.prefix}.rtp.pcap/.adsp.csv/.adsp-dm.bin/'
              f'.adsp-scc.bin, TX '
              f'{self.law_suffix}/.wav and RX .rx{self.law_suffix}/.rx.wav')


class PppFileUploader:
    """Reliable block upload over the PPP IP path for live modem tests."""

    MAGIC = b'E5MB'
    HEADER = struct.Struct('!4sIIII')
    ACK = struct.Struct('!4sII')
    BLOCK = 1400
    # Keep the application window below the modem's reverse-data cushion.
    # A large burst can fill that cushion with UDP payloads and leave LAPM
    # alive but unable to make forward progress on the ACK path.
    WINDOW = 15
    SEND_INTERVAL = 0.05
    RETRY_SECONDS = 5.0

    def __init__(self, path: Path, host: str, port: int):
        from usernet import build_ipv4, build_udp, parse_ipv4
        self.build_ipv4 = build_ipv4
        self.build_udp = build_udp
        self.parse_ipv4 = parse_ipv4
        self.path = Path(path)
        self.file = self.path.open('rb')
        self.size = self.path.stat().st_size
        self.total = (self.size + self.BLOCK - 1) // self.BLOCK
        self.transfer = random.randrange(1, 2**32)
        self.host = bytes(int(part) for part in host.split('.'))
        self.port = port
        self.source_port = 40000 + random.randrange(20000)
        try:
            self.window = max(1, int(os.environ.get(
                'EICON_PPP_FILE_WINDOW', str(self.WINDOW)), 0))
        except ValueError:
            self.window = self.WINDOW
        self.next_sequence = 0
        self.outstanding: dict[int, tuple[bytes, float]] = {}
        self.acked: set[int] = set()
        self.started = False
        self.finished = False
        self.logged = False
        self.hash = hashlib.sha256()
        self.next_send_at = 0.0

    def _packet(self, peer, sequence: int, data: bytes) -> bytes:
        header = self.HEADER.pack(self.MAGIC, self.transfer, sequence,
                                  self.total, len(data))
        source = bytes(int(part) for part in peer.ipcp.local_address.split('.'))
        udp = self.build_udp(source, self.host, self.source_port, self.port,
                             header + data)
        return self.build_ipv4(source, self.host, 17, udp)

    def _send(self, peer, sequence: int) -> None:
        offset = sequence * self.BLOCK
        self.file.seek(offset)
        data = self.file.read(min(self.BLOCK, self.size - offset))
        peer.send_ip(self._packet(peer, sequence, data))
        self.outstanding[sequence] = (data, time.monotonic())

    def pump(self, peer) -> None:
        if not peer.up or self.finished:
            return
        now = time.monotonic()
        if not self.started:
            self.started = True
            print(f'[file] upload started path={self.path} bytes={self.size} '
                  f'blocks={self.total} window={self.window}', flush=True)
        for packet in peer.rx_ip:
            parsed = self.parse_ipv4(packet)
            if parsed is None or parsed[2] != 17:
                continue
            payload = parsed[3]
            if len(payload) < 8:
                continue
            _sport, dport, length, _checksum = struct.unpack('!HHHH',
                                                               payload[:8])
            if dport != self.source_port or length < 8 + self.ACK.size:
                continue
            body = payload[8:length]
            if body[:4] != self.MAGIC or len(body) != self.ACK.size:
                continue
            magic, transfer, sequence = self.ACK.unpack(body)
            if magic == self.MAGIC and transfer == self.transfer:
                self.outstanding.pop(sequence, None)
                self.acked.add(sequence)
                if (len(self.acked) == 1
                        or len(self.acked) == self.total
                        or len(self.acked) % 64 == 0):
                    print(f'[file] ack sequence={sequence} '
                          f'acked={len(self.acked)}/{self.total}', flush=True)
        peer.rx_ip[:] = [packet for packet in peer.rx_ip
                          if not (self.parse_ipv4(packet) is not None
                                  and self.parse_ipv4(packet)[2] == 17
                                  and len(self.parse_ipv4(packet)[3]) >= 8
                                  and struct.unpack('!HH',
                                      self.parse_ipv4(packet)[3][:4])[1]
                                  == self.source_port)]
        for sequence, (_data, sent) in list(self.outstanding.items()):
            if now - sent >= self.RETRY_SECONDS:
                self._send(peer, sequence)
        if (len(self.outstanding) < self.window
                and self.next_sequence < self.total
                and now >= self.next_send_at):
            self._send(peer, self.next_sequence)
            self.next_sequence += 1
            self.next_send_at = now + self.SEND_INTERVAL
        if len(self.acked) == self.total:
            self.finished = True
            self.file.seek(0)
            for chunk in iter(lambda: self.file.read(1 << 20), b''):
                self.hash.update(chunk)
            print(f'[file] upload complete bytes={self.size} '
                  f'sha256={self.hash.hexdigest()}', flush=True)
            self.file.close()

    def close(self) -> None:
        if not self.file.closed:
            self.file.close()


class PppTcpUploader:
    """Upload one file through a real TCP flow carried by PPP."""

    # Keep the IP frame small enough that the emulated LAPM/data-sideband path
    # carries it without crossing its long-frame failure boundary.
    # IPv4 + TCP headers are 40 bytes; with N401=128 the payload must stay at
    # or below 88 bytes to remain one LAPM information frame.
    MSS = 80
    # Keep a modest in-flight set so the V.42/LAPM window stays busy while
    # reverse ACKs cross the sideband path, without creating a large burst.
    # The reverse V.90 sideband carries TCP ACKs serially.  Eight 80-byte
    # segments leave the forward sideband idle while those ACKs cross the
    # link, so keep a bandwidth-delay-sized transport window.  This is still
    # one TCP connection and one logical file buffer; it is not application
    # chunking.
    WINDOW = 32
    RETRY_SECONDS = 4.0

    def __init__(self, path: Path, host: str, port: int):
        from usernet import (ACK, FIN, PSH, SYN, PROTO_TCP, build_ipv4,
                             build_tcp, parse_ipv4, parse_tcp)
        self.ACK, self.FIN, self.PSH, self.SYN = ACK, FIN, PSH, SYN
        self.PROTO_TCP = PROTO_TCP
        self.build_ipv4, self.build_tcp = build_ipv4, build_tcp
        self.parse_ipv4, self.parse_tcp = parse_ipv4, parse_tcp
        self.path = Path(path)
        self.file = self.path.open('rb')
        # The caller supplies one logical payload. Keep it as one buffer for
        # the lifetime of this TCP flow; slicing below is only transport MSS
        # segmentation, never application-level file chunking or a second
        # transfer.
        self.payload = self.file.read()
        self.size = len(self.payload)
        self.host = bytes(int(part) for part in host.split('.'))
        self.port = port
        self.source_port = 40000 + random.randrange(20000)
        self.iss = random.randrange(1 << 32)
        self.seq = self.iss
        self.ack = 0
        self.next_offset = 0
        self.unacked: dict[int, tuple[int, float]] = {}
        try:
            self.window = max(1, int(os.environ.get(
                'EICON_PPP_TCP_WINDOW', str(self.WINDOW)), 0))
        except ValueError:
            self.window = self.WINDOW
        self.state = 'syn'
        self.started = False
        self.finished = False
        self.fin_sent = False
        self.last_send = 0.0
        self.handshake_ack_pending = False
        self.total_sent = 0
        self.total_acked = 0

    def _packet(self, peer, flags: int, payload=b'', seq=None, ack=None):
        source = bytes(int(part) for part in peer.ipcp.local_address.split('.'))
        segment = self.build_tcp(source, self.host, self.source_port, self.port,
                                 self.seq if seq is None else seq,
                                 self.ack if ack is None else ack, flags,
                                 self.MSS * self.window, payload)
        return self.build_ipv4(source, self.host, self.PROTO_TCP, segment)

    def _send(self, peer, flags, payload=b'', seq=None, ack=None):
        peer.send_ip(self._packet(peer, flags, payload, seq, ack))
        self.last_send = time.monotonic()

    def _send_data(self, peer):
        while (self.state == 'established'
               and len(self.unacked) < self.window
               and self.next_offset < self.size):
            data = self.payload[
                self.next_offset:self.next_offset + self.MSS]
            seq = self.seq
            self._send(peer, self.PSH | self.ACK, data, seq=seq)
            end = (seq + len(data)) & 0xFFFFFFFF
            self.unacked[seq] = (end, time.monotonic())
            self.seq = end
            self.next_offset += len(data)
            self.total_sent += len(data)
            # Progress is diagnostic only.  Do not log while the single
            # transfer is in flight: every synchronous flush competes with
            # the modem pump and can turn a narrow V.90 reverse path into a
            # V.42 timeout.  The start and completion records are enough.

    def pump(self, peer) -> None:
        if not peer.up or self.finished:
            return
        now = time.monotonic()
        if not self.started:
            self.started = True
            self._send(peer, self.SYN, seq=self.iss, ack=0)
            self.seq = (self.iss + 1) & 0xFFFFFFFF
            print(f'[tcp-file] connection started path={self.path} '
                  f'bytes={self.size} window={self.window} '
                  f'host={".".join(map(str, self.host))}:{self.port}',
                  flush=True)
        keep = []
        for packet in peer.rx_ip:
            parsed = self.parse_ipv4(packet)
            if parsed is None or parsed[2] != self.PROTO_TCP:
                keep.append(packet)
                continue
            tcp = self.parse_tcp(parsed[3])
            if tcp is None or tcp['dport'] != self.source_port:
                keep.append(packet)
                continue
            flags = tcp['flags']
            if flags & self.SYN and flags & self.ACK and self.state == 'syn':
                self.ack = (tcp['seq'] + 1) & 0xFFFFFFFF
                self._send(peer, self.ACK)
                self.state = 'established'
                self.handshake_ack_pending = True
            if flags & self.ACK and self.state in ('established', 'closing'):
                acknowledged = tcp['ack']
                for start, (end, _sent) in list(self.unacked.items()):
                    if ((acknowledged - end) & 0xFFFFFFFF) < 0x80000000:
                        self.unacked.pop(start, None)
                        self.total_acked += (end - start) & 0xFFFFFFFF
                if self.fin_sent and tcp['ack'] == self.seq:
                    self.state = 'closing'
            if flags & self.FIN:
                self.ack = (tcp['seq'] + 1) & 0xFFFFFFFF
                self._send(peer, self.ACK)
                self.finished = True
                print(f'[tcp-file] upload complete bytes={self.size}', flush=True)
            if tcp['payload']:
                self.ack = (tcp['seq'] + len(tcp['payload'])) & 0xFFFFFFFF
                self._send(peer, self.ACK)
        peer.rx_ip[:] = keep
        if self.state == 'syn' and now - self.last_send >= self.RETRY_SECONDS:
            self._send(peer, self.SYN, seq=self.iss, ack=0)
        if self.state == 'established':
            if self.handshake_ack_pending:
                # Let the pure ACK cross LAPM before putting the first data
                # segment behind it. This keeps the TCP handshake boundary
                # from being coalesced with application payload by a single
                # PPP service turn.
                self.handshake_ack_pending = False
                return
            for start, (_end, sent) in list(self.unacked.items()):
                if now - sent >= self.RETRY_SECONDS:
                    self._send(peer, self.PSH | self.ACK,
                               self._read_at(start), seq=start)
                    self.unacked[start] = (self.unacked[start][0], now)
                    break
            self._send_data(peer)
            if self.next_offset == self.size and not self.unacked and not self.fin_sent:
                self._send(peer, self.FIN | self.ACK)
                self.seq = (self.seq + 1) & 0xFFFFFFFF
                self.fin_sent = True
                self.state = 'closing'

    def _read_at(self, sequence: int) -> bytes:
        offset = sequence - self.iss - 1
        return self.payload[max(0, offset):max(0, offset) + self.MSS]

    def close(self) -> None:
        if self.started and not self.finished:
            print(f'[tcp-file] flow closed before completion '
                  f'sent={self.total_sent} acked={self.total_acked} '
                  f'offset={self.next_offset}/{self.size}', flush=True)
        if not self.file.closed:
            self.file.close()


class EiconSipEndpoint:
    rtp_packet_ms = 20
    rtp_packet_samples = 160
    rtp_packet_seconds = 0.020

    def __init__(self, bind: str, sip_port: int, rtp_port: int,
                 advertised: str | None, verbose: bool = False,
                 capture_prefix: Path | None = None, law: str = 'pcmu',
                 registrar: str | None = None, username: str | None = None,
                 password: str = '', rx_guard_ms: int = 1000,
                 force_info_after_v8: bool = False,
                 kernel_dispatch: bool = False,
                 init_info_detector_at_24: bool = False,
                 watch_exec: tuple[tuple[int, int], ...] = (),
                 watch_dm: tuple[tuple[int, int], ...] = (),
                 assert_dm_clean: tuple[int, int] | None = None,
                 pc_histogram: Path | None = None,
                 pc_histogram_from: int | None = None,
                 info_actions: dict[int, int] | None = None,
                 db_words: dict[int, int] | None = None,
                 native_mips: bool = False,
                 tx_prbs: bool = False,
                 tx_v42: bool = False,
                 tx_v42bis: bool = False,
                 tx_v44: bool = False,
                 mips_kernel: Path | None = None,
                 mips_tikrnl: Path | None = None,
                 mips_image: Path = Path('docs/firmware/te_dmlt.pm'),
                 mips_combifile: Path = Path('docs/firmware/dspdload.bin'),
                 trace_v90d_state: bool = False,
                 trace_v90a_state: bool = False,
                 trace_retrain: bool = False,
                 prime_v90d_bulk_cursor: bool = False,
                 native_bearer_activation: bool = False,
                 trace_file: Path | None = None,
                 rx_jitter_ms: int = 40, rx_hold_ms: int = 60,
                 rx_depth_ms: int = 500, catchup_quanta: int = 2,
                 tick_budget_ms: float = 18.0, tx_buffer_ms: int = 160,
                 mips_interval: int = 160,
                 realtime: bool = False,
                 v42_pty: bool = False, at_terminal: bool = False,
                 ppp_config=None, ppp_pool=None, ppp_network=None,
                 ppp_ping: str | None = None, ppp_ping_count: int = 4,
                 media_trace_dir: Path | None = None,
                 ppp_qualify: Path | None = None,
                 ppp_file_upload: Path | None = None,
                 ppp_file_host: str = '127.0.0.1',
                 ppp_file_port: int = 47900,
                 ppp_tcp_upload: Path | None = None,
                 ppp_tcp_host: str = '127.0.0.1',
                 ppp_tcp_port: int = 47901,
                 data_tx_buffer_ms: int = 0,
                 ring_seconds: float = 2.0,
                 modem_role: str = 'answer',
                 originate_line_ready: bool | None = None,
                 originate_v8: bool | None = None,
                 dial_number: str = '', dial_target: str = '',
                 preboot: bool = False,
                 pc_histogram_state: int | None = None,
                 setup_gap_ms: float = 0.0,
                 watch_dm_writes: tuple[tuple[int, int], ...] = (),
                 analog_codec_rate: int = 8000,
                 rtp_packet_ms: int = 20,
                 bri_kernel_dispatch: bool = False):
        if not isinstance(rtp_packet_ms, int) or not 1 <= rtp_packet_ms <= 200:
            raise ValueError("rtp_packet_ms must be an integer from 1 to 200")
        self.rtp_packet_ms = rtp_packet_ms
        self.rtp_packet_samples = rtp_packet_ms * 8
        self.rtp_packet_seconds = rtp_packet_ms / 1000
        self.bind = bind
        self.advertised = advertised
        self.law = law
        self.payload_type, self.silence, self.codec_name = LAW_INFO[law]
        self.other_rtp_payload_types: set[int] = set()
        self.registrar = registrar
        self.username = username
        self.password = password
        self.register_cseq = 0
        self.register_call_id = f'eicon-{random.randrange(2**64):016x}'
        # Keep one binding for the lifetime of the endpoint. Hardware batches
        # run long enough to approach the old one-hour expiry, and restarting
        # the process between calls churns the Asterisk contact and its qualify
        # state. Refresh a short lease instead; deregistration remains a
        # shutdown-only operation.
        self.register_expires = 300
        self.register_refresh_at: float | None = None
        self.register_request_expires = self.register_expires
        self.rx_guard_samples = max(0, rx_guard_ms * 8)
        # This end's modem is not on the line for the first N ms of the bearer.
        # On a real call the calling modem is running -- dialling, and then
        # waiting through call setup -- before the answering one is connected to
        # anything, so the two modems' clocks do not start together. Serving
        # them together is what put the answerer's first ANSam phase reversal
        # 20 ms ahead of the caller's V.8 deadline (Session 182), a margin
        # smaller than one RTP packet. During the gap the bearer carries idle
        # PCM and this end's card is not clocked at all.
        self.setup_gap_samples = max(0, int(setup_gap_ms * 8))
        self.force_info_after_v8 = force_info_after_v8
        self.kernel_dispatch = kernel_dispatch
        self.bri_kernel_dispatch = bri_kernel_dispatch
        # V.8 asks for Samplerate code 4 = 9600 Hz (PM 0x3655); the
        # bearer is 8000. See analog_kernel_dispatch.AnalogKernelModem.
        self.analog_codec_rate = analog_codec_rate
        self.init_info_detector_at_24 = init_info_detector_at_24
        self.watch_exec = watch_exec
        self.watch_dm = watch_dm
        # Write-only watches, for a pointer a hung loop rereads. DM(0x2F29) and
        # DM(0x2F2B) are read 43 million times across a 0x00b3 stall (Session
        # 120) and written a handful of times; a read-and-write watch spends
        # its whole limit on the loop and never reaches the write that set it.
        self.watch_dm_writes = watch_dm_writes
        # Range asserted to take no DM writes for the life of the call.  A
        # bound on where a runaway pointer marches is not a fix and cannot be
        # verified by checking one table inside it (Session 114z); this checks
        # every word.
        self.assert_dm_clean = assert_dm_clean
        self.assert_dm_armed = False
        self.pc_histogram = pc_histogram
        # Zero the per-PC counters the moment this overlay becomes resident, so
        # the dump covers one page's residency instead of the whole call.
        self.pc_histogram_from = pc_histogram_from
        self.pc_histogram_started = False
        # Gate the histogram on a TrnProgress value rather than an overlay.
        # An overlay is resident for the whole call on page 14, so a dump keyed
        # to it covers everything and answers nothing about one state (Session
        # 118). Counters are cleared on entry to the state and read out on exit,
        # so what is dumped is the sum over that state's residency alone, and a
        # state entered several times contributes each visit.
        self.pc_histogram_state = pc_histogram_state
        self.pc_state_active = False
        self.pc_state_totals: dict[int, int] = {}
        self.pc_state_visits = 0
        self.pc_state_samples = 0
        self.pc_state_entry = 0
        self.pc_state_last_sample = 0
        self.info_actions = dict(info_actions or {})
        self.db_words = dict(db_words or {})
        self.native_mips = native_mips
        # Which side of the modem handshake this instance takes. The
        # signalling role is always answer; see build_card().
        self.modem_role = modem_role
        # None means "let the backend decide": the native MIPS backend defaults
        # to EICON_ORIGINATE_LINE_READY, which pins DM(0x0554) for the calling
        # side so the dial page does not wait on a tone detector a PRI never
        # arms (Sessions 95-96). The CLI flag overrides the env var for A/B.
        self.originate_line_ready = originate_line_ready
        self.originate_v8 = originate_v8
        self.outgoing: dict | None = None
        self.dial_number = dial_number
        self.dial_target = dial_target
        self.tx_prbs = tx_prbs
        self.tx_v42 = tx_v42
        self.tx_v42bis = tx_v42bis
        self.tx_v44 = tx_v44
        # Allocated at startup rather than on answer: the point of printing the
        # path is that a terminal can already be attached when the call lands.
        self.pty = None
        self.at = None
        # Pending incoming INVITE that is ringing, not yet answered. The
        # answerer sends 180 Ringing and presents RING to the terminal, then
        # either auto-answers after `ring_seconds` (S0 >= 1) or waits for ATA
        # (S0 = 0 or 255). None when no call is ringing.
        self.pending_invite = None
        self.ring_seconds = ring_seconds
        if v42_pty:
            # The PTY is the terminal a user attaches to. With --tx-v42 it is
            # also the data link (LAPM I frames); without --tx-v42 it is an
            # AT command console only -- call control (ATD/ATA/ATH) with no
            # error-correcting data path underneath, which is what the calling
            # side of a loopback needs to dial.
            from v42_pty import PtyLink
            if at_terminal:
                from eicon_at import AtParser
                self.at = AtParser()
                # S0=1: auto-answer after one ring cadence. The endpoint no
                # longer answers the INVITE synchronously -- it rings first --
                # so S0=1 means "ring once, then answer" rather than "answer
                # before the terminal sees RING". S0=0 (set with ATS0=0 on the
                # terminal) leaves the call ringing until ATA.
                self.at.registers[0] = 1
            self.pty = PtyLink(at_parser=self.at,
                               on_action=self.on_at_action)
        # PPP is per call, not per endpoint: each caller gets a fresh peer, so
        # one client's failed authentication or half-closed link cannot be
        # inherited by the next.  Only the configuration lives up here.
        self.ppp_config = ppp_config
        self.ppp = None
        self.ppp_address = None
        # The pool outlives the call, which is the whole point: it is what
        # stops the second caller of a run being handed the first one's
        # address while that one is still on the line.
        self.ppp_pool = ppp_pool
        # The tun outlives calls for the same reason the pool does: creating
        # one per call would add and remove a system interface and its route
        # on every INVITE.
        self.ppp_network = ppp_network
        # The ping instrument, and its per-call state. Sequence numbers restart
        # with the call so a second call's replies cannot be matched against
        # the first one's requests.
        self.ppp_ping = ppp_ping
        self.ppp_ping_count = ppp_ping_count
        self.ppp_ping_seq = 0
        self.ppp_ping_due = 0.0
        self.ppp_ping_sent: dict[int, float] = {}
        self.ppp_ping_replies = 0
        from v34_payload import Client as QualificationClient
        self.ppp_qualify = QualificationClient(ppp_qualify) if ppp_qualify else None
        self.ppp_file_upload = (
            PppFileUploader(ppp_file_upload, ppp_file_host, ppp_file_port)
            if ppp_file_upload is not None else None)
        self.ppp_tcp_upload = (
            PppTcpUploader(ppp_tcp_upload, ppp_tcp_host, ppp_tcp_port)
            if ppp_tcp_upload is not None else None)
        # Reported and acted on once per call, not once per datagram.
        self.link_failure_reported = False
        self.mips_kernel = mips_kernel
        self.mips_tikrnl = mips_tikrnl
        self.mips_image = mips_image
        self.mips_combifile = mips_combifile
        self.trace_v90d_state = trace_v90d_state
        self.pending_watch_cpu = None
        self.dumped_pm = False
        self.dump_pm_resident_at = None
        self.dumped_dm = False
        self.trace_v90a_state = trace_v90a_state
        self.media_trace_dir = media_trace_dir
        self.media_trace_calls = 0
        self.trace_retrain = trace_retrain
        self.prime_v90d_bulk_cursor = prime_v90d_bulk_cursor
        self.native_bearer_activation = native_bearer_activation
        # Page 14 changes the V90D trace from a few lines per call to one per
        # 3200-Hz symbol. Formatting and writing that costs about 0.5 ms of the
        # 20 ms media budget locally, but a terminal over ssh is not a
        # measurable consumer, so keep the option of a buffered file.
        self.trace_stream = (trace_file.open('w', buffering=1 << 16)
                             if trace_file else None)
        self.rx_prefill_samples = max(0, rx_jitter_ms * 8)
        # The maintained delay line. Unlike the prefill, which is only a
        # threshold for starting, this is a floor the queue is never consumed
        # below, so it survives steady state instead of collapsing to zero.
        self.rx_lag_samples = max(0, RX_LAG_MS * 8)
        if self.rx_lag_samples:
            print(f'[media] holding {RX_LAG_MS} ms of one-way receive delay '
                  f'({self.rx_lag_samples} samples)')
        # Above this the queue is backlog, not jitter margin, and is drained
        # ahead of the wall clock. Kept clear of the delay line, or the drain
        # would immediately give back what the delay line is holding.
        self.rx_drain_samples = (self.rx_prefill_samples + self.rx_lag_samples
                                 + SAMPLES_PER_PACKET)
        self.rx_hold_seconds = max(0.0, rx_hold_ms / 1000)
        self.rx_depth_samples = max(SAMPLES_PER_PACKET, rx_depth_ms * 8)
        # Decoding a G.711 code is a table lookup, and the receive level is
        # measured on every sample, so build the table once rather than call
        # the decoder 8,000 times a second.
        decode = (RtpCapture.decode_ulaw if law == 'pcmu'
                  else RtpCapture.decode_alaw)
        self.linear_table = [decode(code) for code in range(256)]
        self.catchup_quanta = max(1, catchup_quanta)
        # Produced quanta held between the emulator and the wire. This is not
        # added delay: the same audio was being held one stage earlier in the
        # receive jitter buffer, and the emulator now takes it from there as
        # fast as it arrives. What it buys is that a 70 ms emulator stall stops
        # being a 70 ms hole in what the far modem is demodulating.
        # Legacy *_quanta names now count complete RTP packets. Round up
        # so a requested cushion never shrinks when packet duration changes.
        self.tx_target_quanta = max(
            0, (tx_buffer_ms + rtp_packet_ms - 1) // rtp_packet_ms)
        if self.tx_target_quanta:
            print(f'[media] transmit buffer: {self.tx_target_quanta} packets '
                  f'({self.tx_target_quanta * self.rtp_packet_ms} ms), wire clock decoupled '
                  f'from the data pump')
        else:
            print('[media] transmit buffer disabled; complete packets go out as '
                  'it is produced')
        self.data_tx_buffer_quanta = max(
            self.tx_target_quanta,
            (data_tx_buffer_ms + rtp_packet_ms - 1) // rtp_packet_ms)
        self.data_buffer_promoted = False
        self.data_mode = False
        # A short host stall must not create a hole in the modem's RTP clock.
        # This is opt-in because repeating PCM is preferable to a missing
        # quantum for a carrier, but it is not a substitute for fresh audio.
        self.repeat_tx_underrun = (
            os.environ.get('EICON_MEDIA_REPEAT_UNDERRUN', '0') != '0')
        self.repeat_after_data = (
            os.environ.get('EICON_MEDIA_REPEAT_AFTER_DATA', '1') != '0')
        try:
            self.max_tx_repeats = max(0, int(os.environ.get(
                'EICON_MEDIA_MAX_REPEAT_UNDERRUN', '2'), 0))
        except ValueError:
            self.max_tx_repeats = 2
        try:
            self.max_rx_repeats = max(0, int(os.environ.get(
                'EICON_MEDIA_MAX_RX_REPEAT', '2'), 0))
        except ValueError:
            self.max_rx_repeats = 2
        try:
            recovery_ms = int(os.environ.get(
                'EICON_MEDIA_RECOVERY_BUFFER_MS', '500'), 0)
        except ValueError:
            recovery_ms = 500
        self.recovery_buffer_quanta = max(
            self.tx_target_quanta,
            (recovery_ms + rtp_packet_ms - 1) // rtp_packet_ms)
        # A second, deeper cushion is only armed after the call has already
        # survived the V.90 transition and has accumulated a sustained run of
        # underruns.  Making this the startup cushion destabilises Phase 3;
        # applying it late gives the media pump room to recover from a long
        # host scheduling excursion without changing modem negotiation.
        try:
            deep_recovery_ms = int(os.environ.get(
                'EICON_MEDIA_DEEP_RECOVERY_BUFFER_MS', '1000'), 0)
        except ValueError:
            deep_recovery_ms = 1000
        self.deep_recovery_buffer_quanta = max(
            self.recovery_buffer_quanta,
            (deep_recovery_ms + rtp_packet_ms - 1) // rtp_packet_ms)
        self.repeat_rx_underrun = (
            os.environ.get(
                'EICON_MEDIA_REPEAT_RX_UNDERRUN',
                '1' if self.repeat_tx_underrun else '0') != '0')
        self.hold_rx_starvation = (
            os.environ.get(
                'EICON_MEDIA_HOLD_ON_STARVATION',
                '0') != '0')
        try:
            max_starvation_hold_ms = int(os.environ.get(
                'EICON_MEDIA_MAX_STARVATION_HOLD_MS', '5000'), 0)
        except ValueError:
            max_starvation_hold_ms = 5000
        self.max_starvation_hold_seconds = max(
            0.0, max_starvation_hold_ms / 1000)
        if self.repeat_tx_underrun:
            print('[media] underrun continuity enabled: repeat last quantum')
        if self.repeat_rx_underrun:
            print('[media] receive underrun continuity enabled: repeat last RTP quantum')
        if self.hold_rx_starvation:
            print('[media] starvation hold enabled: pause modem clock until RTP resumes')
        self.realtime = realtime
        self.tick_budget = tick_budget_ms / 1000
        self.mips_interval = mips_interval
        self.native_card = None
        # Card booted at dial time, waiting for the 200 OK. See dial().
        self.dialed_card = None
        # Its DAA, attached at the same moment, because the originating tower
        # tests the line before it will accept CALL_REQ. See dial().
        self.pending_analog_line = None
        # Card booted before any call arrives, so the several seconds of
        # firmware entry and bearer attachment are paid while idle instead of
        # inside the answer path. One card per call still: this is consumed by
        # the call that takes it and a fresh one is booted afterwards, so no
        # firmware state crosses a call boundary. See preboot().
        self.preboot_enabled = preboot
        self.preboot_card = None
        self.verbose = verbose
        self.sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sip.bind((bind, sip_port))
        self.sip.setblocking(False)
        self.rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rtp.bind((bind, rtp_port))
        self.rtp.setblocking(False)
        self.sip_port = self.sip.getsockname()[1]
        self.rtp_port = self.rtp.getsockname()[1]
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.sip, selectors.EVENT_READ, self.on_sip)
        self.selector.register(self.rtp, selectors.EVENT_READ, self.on_rtp)
        self.call: Call | None = None
        self.running = True
        self.capture = RtpCapture(capture_prefix, law) if capture_prefix else None

        # Keep firmware companding on an independent ADSP core. PM 0x1810
        # uses DAG registers, while a real SPORT compander would not alter the
        # modem task's register state.
        self.codec = Card()
        self.codec.boot()
        self.codec.configure_g711_law(law)
        if native_mips:
            if mips_kernel is None or mips_tikrnl is None:
                raise ValueError('--native-mips requires kernel and TIKRNL paths')
            # Do not fabricate and connect the firmware-side incoming call at
            # server startup. The SIP INVITE is the network SETUP event; run
            # the synchronous firmware entry/assignment then, and send 200 OK
            # only after the modem task and bearer have finished attaching.
            print('[native-mips] card firmware will start on incoming INVITE')
        if registrar and username:
            self.send_register()

    def send_register(self, challenge: dict[str, str] | None = None,
                      expires: int | None = None) -> None:
        if expires is None:
            expires = self.register_request_expires
        else:
            self.register_request_expires = expires
        host, _, port_text = self.registrar.partition(':')
        peer = (socket.gethostbyname(host), int(port_text or 5060))
        local_ip = local_address_for(peer, self.bind, self.advertised)
        self.register_cseq += 1
        uri = f'sip:{self.registrar}'
        branch = f'z9hG4bK{random.randrange(2**48):012x}'
        lines = [f'REGISTER {uri} SIP/2.0',
                 f'Via: SIP/2.0/UDP {local_ip}:{self.sip_port};branch={branch};rport',
                 f'From: <sip:{self.username}@{self.registrar}>;tag=eicon',
                 f'To: <sip:{self.username}@{self.registrar}>',
                 f'Call-ID: {self.register_call_id}',
                 f'CSeq: {self.register_cseq} REGISTER',
                 f'Contact: <sip:{self.username}@{local_ip}:{self.sip_port}>',
                 f'Expires: {expires}']
        if challenge:
            realm, nonce = challenge['realm'], challenge['nonce']
            cnonce = f'{random.randrange(2**64):016x}'
            nc = '00000001'
            ha1 = hashlib.md5(f'{self.username}:{realm}:{self.password}'.encode()).hexdigest()
            ha2 = hashlib.md5(f'REGISTER:{uri}'.encode()).hexdigest()
            if challenge.get('qop'):
                digest = hashlib.md5(f'{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}'.encode()).hexdigest()
                auth = (f'Digest username="{self.username}", realm="{realm}", '
                        f'nonce="{nonce}", uri="{uri}", response="{digest}", '
                        f'algorithm=MD5, qop=auth, nc={nc}, cnonce="{cnonce}"')
            else:
                digest = hashlib.md5(f'{ha1}:{nonce}:{ha2}'.encode()).hexdigest()
                auth = (f'Digest username="{self.username}", realm="{realm}", '
                        f'nonce="{nonce}", uri="{uri}", response="{digest}", algorithm=MD5')
            if challenge.get('opaque'):
                auth += f', opaque="{challenge["opaque"]}"'
            lines.append('Authorization: ' + auth)
        lines.extend(['Content-Length: 0', '', ''])
        self.sip.sendto('\r\n'.join(lines).encode(), peer)
        # Retry if no final response arrives. A successful response below
        # replaces this with the normal refresh point.
        if expires:
            self.register_refresh_at = time.monotonic() + 30.0

    def deregister(self, timeout: float = 2.0) -> None:
        """Drop the registration on the way out.

        Without this the binding survives the process for the whole `Expires`
        hour, and the registrar goes on qualifying a contact that nothing is
        listening on. Asterisk marks such a contact `Unavail`, and
        `PJSIP_DIAL_CONTACTS()` expands only to available ones -- so a later
        run can register successfully, be running, answer OPTIONS, and still
        receive no INVITE, because the endpoint is still carrying the failed
        qualify from the previous run's corpse. That is a slow, confusing
        failure and it costs one packet to avoid.

        Driven synchronously: the selector loop has already stopped by the
        time this runs, so the 401 has to be answered here. Best effort with a
        short deadline -- a registrar that does not answer is not a reason to
        hang up the shutdown.
        """
        if not (self.registrar and self.username):
            return
        try:
            self.send_register(expires=0)
            deadline = time.monotonic() + timeout
            challenged = False
            while time.monotonic() < deadline:
                try:
                    data, _ = self.sip.recvfrom(65535)
                except (BlockingIOError, OSError):
                    time.sleep(0.02)
                    continue
                first, headers, _ = parse_sip(data)
                if not first.startswith('SIP/2.0'):
                    continue
                if not headers.get('cseq', '').upper().endswith('REGISTER'):
                    continue
                status = first.split()[1] if len(first.split()) > 1 else ''
                if status in ('401', '407') and not challenged:
                    challenge = self.digest_challenge(
                        headers.get('www-authenticate')
                        or headers.get('proxy-authenticate', ''))
                    if not (challenge.get('realm') and challenge.get('nonce')):
                        break
                    challenged = True
                    self.send_register(challenge, expires=0)
                    continue
                if status == '200':
                    print(f'[sip] deregistered {self.username}@{self.registrar}')
                    return
                break
            print(f'[sip] deregister not confirmed for '
                  f'{self.username}@{self.registrar}; the binding will lapse '
                  'on its own')
        except OSError as exc:
            print(f'[sip] deregister failed: {exc}')

    @staticmethod
    def digest_challenge(value: str) -> dict[str, str]:
        result = {}
        for key, quoted, bare in re.findall(
                r'(\w+)=(?:"([^"]*)"|([^,\s]+))', value):
            result[key.lower()] = quoted or bare
        return result

    def response(self, code: int, reason: str, headers: dict[str, str],
                 peer: tuple[str, int], body: str = '', extra: list[str] | None = None,
                 tag: str | None = None) -> None:
        lines = [f'SIP/2.0 {code} {reason}']
        for name in ('via', 'from'):
            if headers.get(name):
                lines.append(f'{name.title()}: {headers[name]}')
        if headers.get('to'):
            to = sip_tagged_to(headers['to'], tag) if tag else headers['to']
            lines.append(f'To: {to}')
        for name in ('call-id', 'cseq'):
            if headers.get(name):
                lines.append(f'{name.title()}: {headers[name]}')
        if extra:
            lines.extend(extra)
        payload = body.encode('ascii')
        lines.append(f'Content-Length: {len(payload)}')
        wire = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii') + payload
        self.sip.sendto(wire, peer)

    def on_sip(self) -> None:
        data, peer = self.sip.recvfrom(65535)
        first, headers, body = parse_sip(data)
        parts = first.split()
        if not parts:
            return
        if first.startswith('SIP/2.0'):
            parts = first.split()
            cseq = headers.get('cseq', '')
            if len(parts) > 1 and cseq.upper().endswith('REGISTER'):
                if parts[1] in ('401', '407'):
                    value = headers.get('www-authenticate') or headers.get('proxy-authenticate', '')
                    challenge = self.digest_challenge(value)
                    if challenge.get('realm') and challenge.get('nonce'):
                        self.send_register(
                            challenge, expires=self.register_request_expires)
                elif parts[1] == '200':
                    expires = self.register_request_expires
                    if expires:
                        self.register_refresh_at = (
                            time.monotonic() + max(30.0, expires * 0.75))
                        print(f'[sip] registered {self.username}@{self.registrar}; '
                              f'refresh in {max(30, int(expires * 0.75))}s')
                    else:
                        self.register_refresh_at = None
                return
            if len(parts) > 1 and cseq.upper().endswith('INVITE'):
                try:
                    status = int(parts[1])
                except ValueError:
                    return
                self.on_invite_response(status, headers, body, peer)
            return
        method = parts[0].upper()
        if self.verbose:
            print(f'[sip] {method} from {peer[0]}:{peer[1]}')

        if method == 'OPTIONS':
            self.response(200, 'OK', headers, peer, extra=['Allow: INVITE, ACK, BYE, OPTIONS'])
            return
        if method == 'INVITE':
            offered = []
            for match in re.finditer(
                    r'(?im)^a=rtpmap:(\d+)\s+([^\s/]+)(?:/\d+)?', body):
                offered.append(f'{match.group(1)}={match.group(2)}')
            media_line = re.search(r'(?im)^m=audio[^\r\n]*', body)
            print('[sip] INVITE media offer: '
                  + (media_line.group(0) if media_line else 'no m=audio')
                  + ('; ' + ', '.join(offered) if offered else ''))
            media = parse_g711_sdp(body, peer, self.payload_type)
            if media is None:
                self.response(488, 'Not Acceptable Here', headers, peer,
                              extra=['Accept: application/sdp'])
                return
            call_id = headers.get('call-id', '')
            if self.call and self.call.call_id != call_id:
                self.response(486, 'Busy Here', headers, peer)
                return
            if self.call:
                # Retransmission of an INVITE we already answered.
                local_ip = local_address_for(peer, self.bind, self.advertised)
                sdp = self.local_sdp(local_ip)
                self.response(200, 'OK', headers, peer, sdp,
                              [f'Contact: <sip:eicon@{local_ip}:{self.sip_port}>',
                               'Content-Type: application/sdp'],
                              self.call.local_tag)
                return
            if self.pending_invite and self.pending_invite['call_id'] == call_id:
                # Retransmission while still ringing: resend 180 Ringing.
                self.response(180, 'Ringing', headers, peer)
                return
            if self.pending_invite:
                self.response(486, 'Busy Here', headers, peer)
                return
            # A new incoming call: ring first, answer after a cadence (or
            # on ATA). 100 Trying keeps the caller from retransmitting before
            # the 180 lands; 180 Ringing is the SIP progress the caller's
            # terminal sees while the answerer rings.
            self.response(100, 'Trying', headers, peer)
            self.response(180, 'Ringing', headers, peer)
            caller = headers.get('from', '')
            if self.at is not None and self.pty is not None:
                self.at_apply_options()
                self.pty.write_terminal(self.at.ring(caller))
                self.pty.dispatch_actions()
            # S0 controls auto-answer: 1..254 = answer after N rings. One
            # ring is `ring_seconds`; for the loopback that is 2 s by default.
            # S0=0 or 255 = wait for ATA.
            s0 = self.at.registers[0] if self.at is not None else 1
            answer_at = (time.monotonic() + self.ring_seconds
                         if 1 <= s0 <= 254 else None)
            self.pending_invite = {
                'headers': headers, 'peer': peer, 'media': media,
                'call_id': call_id, 'answer_at': answer_at,
            }
            print(f'[call] ringing from {caller.strip()} ({peer[0]}:{peer[1]})'
                  f"; {'auto-answer in %.1fs' % self.ring_seconds if answer_at else 'waiting for ATA'}")
            return
        if method in ('BYE', 'CANCEL'):
            tag = self.call.local_tag if self.call else None
            self.response(200, 'OK', headers, peer, tag=tag)
            # CANCEL of a ringing call before it was answered.
            if self.pending_invite is not None:
                self.pending_invite = None
                print(f'[call] cancelled while ringing')
                if self.at is not None and self.pty is not None:
                    self.pty.write_terminal(self.at.no_carrier())
                return
            if self.call:
                tx_stats = ''
                if hasattr(self.call.card, 'tx_requests'):
                    tx_stats = (f'; TX datagrams {self.call.card.tx_accepted}/'
                                f'{self.call.card.tx_requests} accepted/requested')
                    payload = getattr(self.call.card, 'tx_payload_datagrams', 0)
                    fill = getattr(self.call.card, 'tx_fill_datagrams', 0)
                    if payload or fill:
                        # Fill on a live data connection is silence injected
                        # into a working link, not idle: the DSP transmits
                        # every datagram whether or not the in_sync gate here
                        # let the LAPM stream through.
                        tx_stats += (f', {payload} payload / {fill} mark fill')
                print(f'[call] ended after {self.call.packets} RTP packets, '
                      f'{self.call.samples} samples{tx_stats}')
                # This is the teardown a BYE actually takes -- run42 ended here
                # and never reached `end_call()`, so a census reported only
                # from there is a census that does not report.
                census = getattr(self.call.card, 'tx_scale_census', None)
                if census is not None:
                    line = census()
                    if line:
                        print(f'[adsp] {line}')
                self._dump_pc_histogram(self.call.card)
                downstream = getattr(
                    self.call.card, 'negotiated_downstream_bps', None)
                upstream = getattr(
                    self.call.card, 'negotiated_upstream_bps', None)
                if downstream is not None or upstream is not None:
                    print(f'[v90] final negotiated rates: downstream '
                          f'{downstream or "?"} bit/s, upstream '
                          f'{upstream or "?"} bit/s')
                lapm = getattr(self.call.card, 'lapm', None)
                if lapm is not None:
                    state = ('connected' if lapm.connected else
                             f'down ({lapm.failed})' if lapm.failed else 'down')
                    print(f'[v42] totals: state={state}, '
                          f'links={lapm.generation}, '
                          f're-establishments={lapm.stats.reestablish}, '
                          f'line disturbances={lapm.stats.suspensions}, '
                          f'discarded while establishing='
                          f'{lapm.stats.discarded_in_establishment}, '
                          f'HDLC good/bad/abort={lapm.decoder.good}/'
                          f'{lapm.decoder.bad_fcs}/{lapm.decoder.aborts}, '
                          f'XID rx/tx={lapm.stats.xid_rx}/{lapm.stats.xid_tx}, '
                          f'SABME rx/tx={lapm.stats.sabme_rx}/'
                          f'{lapm.stats.sabme_tx}, UA tx={lapm.stats.ua_tx}, '
                          f'I rx={lapm.stats.i_rx}, RR tx={lapm.stats.rr_tx}, '
                          f'I tx/retx={lapm.stats.i_tx}/{lapm.stats.i_retx}, '
                          f'REJ rx={lapm.stats.rej_rx}, '
                          f'RNR rx={lapm.stats.rnr_rx}, '
                          f'polls={lapm.stats.poll_tx}, '
                          f'out-of-seq={lapm.stats.out_of_seq}, '
                          f'unacked={lapm.outstanding}, '
                          f'unsent={len(lapm.tx_stream)}, '
                          f'undrained rx bytes={len(lapm.rx_data)}')
                if getattr(self.call.card, 'nl_data_mode', False):
                    card = self.call.card
                    # Acceptance is the return-code count, not the number of
                    # requests submitted: the two were conflated before the
                    # bridge tracked outstanding requests at all.
                    print(f'[nl] N_DATA totals: '
                          f'{card._nl_accepted}/{card._nl_posted} '
                          f'accepted/submitted, rejected={card._nl_rejected}, '
                          f'tx={card._nl_tx_octets} octets, '
                          f'rx={card._nl_rx_octets} octets, '
                          f'elastic store={len(card._nl_tx_bits) // 8} octets, '
                          f'queued={len(card.nl_data_queue)}, '
                          f'busy={card._nl_busy}, fc={card._nl_fc}, '
                          f'bearer={"open" if card.nl_connected else "closed"}')
                self.stop_transmit_clock(self.call)
                self.report_media_totals(self.call)
                # The wire clock was stopped before reporting final counters;
                # it must not retain this Call across the next INVITE.
                self.call = None
                self.outgoing = None
                self.close_ppp()
                if self.at is not None and self.pty is not None:
                    self.pty.write_terminal(self.at.no_carrier())
                print('[call] teardown complete', flush=True)
            return
        if method == 'ACK':
            return
        self.response(405, 'Method Not Allowed', headers, peer,
                      extra=['Allow: INVITE, ACK, BYE, OPTIONS'])

    def on_rtp(self) -> None:
        """Drain the RTP socket before returning to the media scheduler.

        A selector readiness notification only promises one datagram.  The
        old one-read handler therefore left the rest of a burst queued while
        the next modem tick ran.  A slow DSP tick could then consume the
        receive queue before the selector got another chance to read, turning
        a host scheduling delay into missing modem samples and LAPM T401
        resets.
        """
        # During V.90 handover the bridge can deliver a deliberately large
        # burst whose ordering is part of the training exchange; draining it
        # completely preserves that timing.  Once LAPM is data-ready, an
        # unbounded drain can monopolise the event loop when the UDP socket
        # has accumulated a burst, starving the modem clock and causing T401.
        # After LAPM is up, drain only a small batch: one packet cannot catch
        # up after a host stall, while an unbounded burst moves data into
        # ``call.rx`` faster than the modem can consume it and causes loss.
        lapm = getattr(self.call.card, 'lapm', None) if self.call else None
        # A data-ready endpoint can accumulate a short RTP burst while the
        # emulator is inside a modem quantum.  Four packets is too small for
        # that burst: the socket remains readable, but repeatedly returning to
        # the scheduler lets the receive queue starve between drains.  Keep a
        # finite bound so a pathological backlog cannot monopolise the event
        # loop, while allowing a normal burst to be absorbed in one callback.
        if lapm is not None and lapm.data_ready:
            try:
                data_limit = max(4, int(os.environ.get(
                    'EICON_RTP_DATA_DRAIN_LIMIT', '16'), 0))
            except ValueError:
                data_limit = 16
        else:
            data_limit = None
        drained = 0
        while data_limit is None or drained < data_limit:
            try:
                packet, peer = self.rtp.recvfrom(65535)
            except BlockingIOError:
                return
            self._on_rtp_packet(packet, peer)
            drained += 1

    def _on_rtp_packet(self, packet: bytes, peer) -> None:
        call = self.call
        if not call:
            return
        parsed = rtp_payload(packet, self.payload_type)
        if parsed is None:
            if len(packet) >= 2 and packet[0] >> 6 == 2:
                payload_type = packet[1] & 0x7F
                if payload_type not in self.other_rtp_payload_types:
                    self.other_rtp_payload_types.add(payload_type)
                    print(f'[rtp] ignoring first payload type {payload_type} '
                          f'from {peer[0]}:{peer[1]} (audio is '
                          f'PT {self.payload_type})')
            return
        _, _, payload = parsed
        if not payload:
            return
        # NAT symmetric-RTP: reply to the address that actually sent media.
        call.rtp_peer = peer
        if self.capture:
            destination_ip = local_address_for(call.sip_peer, self.bind,
                                                self.advertised)
            self.capture.write(packet, payload, peer,
                               (destination_ip, self.rtp_port), False)
        if not call.rx_started and self.rx_lag_samples:
            # Pad once, before the first real sample. Holding the queue deeper
            # does not delay anything the modem can measure: the consumer still
            # takes the peer's sample n on its own tick n, so a deeper queue
            # only moves when that happens in wall time. What ranging needs is
            # a shift in the sample correspondence, which is padding.
            call.rx.extend([self.silence] * self.rx_lag_samples)
        call.rx_started = True
        if len(call.rx) < self.rx_depth_samples:
            call.rx.extend(payload)
            if call.media_trace is not None:
                call.media_trace.record('rx_arrival', call)
        else:
            # The queue only reaches this depth if the media thread has stopped
            # keeping up; discarding is corruption of the received sequence, so
            # count it rather than hiding it.
            call.rx_dropped += len(payload)
            if call.media_trace is not None:
                call.media_trace.record('rx_drop', call)

    def trace(self, line: str) -> None:
        if self.trace_stream is not None:
            self.trace_stream.write(line + '\n')
        else:
            print(line)

    def _dump_pm_ready(self, call: Call, fields: list = None) -> bool:
        """Has the optional `EICON_DUMP_PM`/`EICON_DUMP_DM` delay elapsed?

        Residency is the switch instant and the download writes the page into
        PM after it, so a dump taken on residency alone can be a photograph of
        a half-written image -- which is what cost Session 251 a lead. With no
        trailing `:<seconds>` this is the old behaviour, unconditionally true.

        DM needs the same settling for the same reason -- the page's own data
        blocks are downloaded alongside its code -- so the spec is a parameter
        rather than `DUMP_PM` alone.  The residency instant is shared: both
        dumps are triggered off the same first-residency sample.
        """
        fields = DUMP_PM_FIELDS if fields is None else fields
        if self.dump_pm_resident_at is None:
            self.dump_pm_resident_at = call.samples
        if len(fields) < 4 or not fields[3]:
            return True
        return (call.samples - self.dump_pm_resident_at
                >= float(fields[3]) * 8000)

    def _prime_level_scale(self, call: Call, data, index: int) -> float:
        """The factor that puts a primed recording at the live signal's level.

        Measured once, at the first substituted sample: the most recent
        non-silent live block before the splice against the recording's own RMS
        from the cursor the splice starts at, both over PRIME_LEVEL_WINDOW
        samples of the decoded linear sample. The ratio is the gain the
        recording needs to arrive where the receiver's frozen AGC expects it.
        """
        target = RX_PRIME_LEVEL[1]
        if RX_PRIME_LEVEL[0] == 'auto':
            target = call.prime_live_rms
            if target <= 0:
                self.trace('[prime-level] the line was silent for every block '
                           'before the splice, so there is no live level to '
                           'match; leaving the recording unscaled. Give '
                           'EICON_RX_PRIME_LEVEL a number instead.')
                return 1.0
        window = data[index:index + PRIME_LEVEL_WINDOW]
        if not window:
            return 1.0
        total = 0.0
        for byte in window:
            value = self.linear_table[byte]
            total += float(value) * value
        source = math.sqrt(total / len(window))
        if source <= 0 or target <= 0:
            self.trace(f'[prime-level] target {target:.0f} / recording '
                       f'{source:.0f}: one of them is silent, leaving it '
                       'unscaled')
            return 1.0
        scale = target / source
        self.trace(f'[prime-level] live RMS {target:.0f}, recording RMS '
                   f'{source:.0f} at cursor {index} -> scaling the recording '
                   f'by {scale:.3f}')
        return scale

    def _track_retrain(self, call: Call) -> None:
        """Preserve receiver state before a locally initiated retrain.

        The marker at DM(0x3F8A) can live for one 8 kHz frame, much shorter
        than the capture CSV's 20 ms period. Poll only the marker and published
        state each sample; the larger snapshot is taken every 160 samples.
        Dumping happens after the decision, so its log volume cannot cause it.
        """
        dm = call.card.dm
        reason = int(dm[0x3F8A])
        trn = int(dm[0x3FC2])
        marker = reason in (0x5678, 0x5679) and reason != call.retrain_reason
        data_exit = call.retrain_trn >= 0x00D0 and trn < 0x00D0
        # Include the exact event frame even when it falls between the regular
        # 20 ms snapshots.
        if call.samples % 160 == 0 or marker or data_exit:
            call.retrain_history.append((
                call.samples, int(call.card.resident), trn,
                reason, int(dm[0x2111]), int(dm[0x20B8]),
                int(dm[0x3FC0]), int(dm[0x3FC1]),
                int(dm[0x3F7D]), int(dm[0x3F84]), int(dm[0x3F86]),
                int(dm[0x3F7E]), int(dm[0x3F7F]), int(dm[0x3F82]),
                int(dm[0x3F83]), int(dm[0x3F7C]), int(dm[0x3F85]),
                int(dm[0x0FCF]),
                int(dm[0x20BA]), int(dm[0x3F87]), int(dm[0x3FC9]),
                int(dm[0x3FCB]), int(dm[0x228F]), int(dm[0x2290]),
                int(dm[0x2291]), int(dm[0x25B9]), int(dm[0x25BA]),
                int(dm[0x2062]),
                getattr(call, "rx_substituted", 0),
                getattr(call, "rx_dropped", 0),
                getattr(call, "rx_holds", 0),
                len(getattr(call, "rx", ())),
                getattr(call, "tx_underruns", 0),
                getattr(call, "tx_repeat_count", 0),
                getattr(call, "rx_repeat_count", 0),
                # V90D's data-state tests are resolved through DM(0x05E0),
                # not the V34/V90A table at 0x064B. Preserve their live
                # inputs and resolved handlers before a record replaces them.
                int(dm[0x120F]), int(dm[0x1FF7]), int(dm[0x1FF6]),
                int(dm[0x2117]), int(dm[0x0E11]), int(dm[0x0A9A]),
                int(dm[0x3EE2]), int(dm[0x3EE6]),
                *(int(dm[a]) for a in range(0x20A4, 0x20AD))))
        if marker or data_exit:
            cause = (f'marker=0x{reason:04x}' if marker
                     else f'data-exit 0x{call.retrain_trn:04x}->0x{trn:04x}')
            self.trace(f'[retrain] sample {call.samples} '
                       f'({call.samples / 8000:.6f}s) {cause}; '
                       f'wall={time.time():.6f}; '
                       'history columns: sample/overlay/trn/reason/control/'
                       'data_exit_input/rstatus_ch/rstatus/snr/inr/signalq/freq/tim/'
                       'phasejit/peakphase/farechoroll/symbolrate/'
                       'upquality/ceiling/'
                       'rtdelay/elapsed/addend/v34r/v34w/v34count/'
                       'v90fr/v90fw/v90align/'
                       'rx_substituted/rx_dropped/rx_holds/rx_queue/'
                       'tx_underruns/tx_repeat_count/rx_repeat_count/'
                       'v90d_outer_ptr/v90d_outer_state/v90d_outer_dwell/'
                       'v90d_rate_estimate/v90d_e11/v90d_a9a/gen_setup2/'
                       'gen_setup6/v90d_next0/v90d_next1/v90d_next2/'
                       'v90d_next3/v90d_test0/v90d_test1/v90d_test2/'
                       'v90d_test3/v90d_pretest')
            for snapshot in call.retrain_history:
                self.trace('[retrain-history] ' + '/'.join(
                    f'{value:04x}' if index else str(value)
                    for index, value in enumerate(snapshot)))
        call.retrain_reason = reason
        call.retrain_trn = trn

    def rx_ready(self, call: Call, now: float) -> bool:
        ready = EiconSipEndpoint._rx_ready(self, call, now)
        if call.media_trace is not None:
            call.media_trace.record('rx_wait_end' if ready else 'rx_wait_begin', call)
        return ready

    def _rx_ready(self, call: Call, now: float) -> bool:
        """Hold the virtual modem clock instead of feeding it invented silence.

        RTP arrives on the peer's clock and is consumed on ours, and there was
        no jitter buffer between the two: a queue that ran empty for one tick
        put 20 ms of silence into the middle of whatever the far modem was
        measuring. Phase 3 DIL is where that is fatal -- the analogue modem is
        learning the digital impairments from a known sequence, and the way it
        answers a hole in that sequence is to ask for the sequence again. The
        modem's clock here is virtual, so waiting is available and costs bounded
        one-way latency; silence substitution is not recoverable.
        """
        if not call.rx_started or call.samples < self.rx_guard_samples:
            call.rx_hold_until = None
            call.rx_starvation_exhausted = False
            call.rx_starvation_deadline = None
            return True
        # Once PPP has promoted the call into steady-state data mode, a short
        # RTP receive gap must not stop this endpoint's transmitter.  Holding
        # the virtual modem clock here creates a feedback deadlock: this end
        # stops producing RTP, the peer's transmit cushion underruns, and its
        # V.42 link resets before the missing packet can be recovered.  The
        # last complete quantum preserves the carrier clock; training keeps
        # the stricter fresh-audio hold below because stale Phase-3 symbols
        # are not safe there.
        if (getattr(self, 'data_mode', False)
                and self.repeat_rx_underrun
                and call.rx_last_codes is not None):
            if len(call.rx) >= SAMPLES_PER_PACKET:
                call.rx_repeat_count = 0
                call.rx_hold_until = None
                call.rx_starvation_exhausted = False
                call.rx_starvation_deadline = None
                return True
            if call.rx_repeat_count < self.max_rx_repeats:
                call.rx_repeat_count += 1
                call.rx_hold_until = None
                call.rx_starvation_exhausted = False
                call.rx_starvation_deadline = None
                return True
        # Hysteresis: one packet is enough to keep going, but once the queue has
        # actually run dry, wait for the full jitter margin before resuming --
        # otherwise every tick from then on holds for another late packet.
        needed = (self.rx_prefill_samples
                  if call.packets == 0 or call.rx_hold_until is not None
                  else SAMPLES_PER_PACKET)
        if getattr(call, 'rx_starvation_exhausted', False):
            # One late packet is not recovery: accepting it and immediately
            # re-arming the hold loop recreates the same deadlock under a
            # periodic RTP gap. Stay on the forward-progress path for this
            # call; a new call gets a fresh starvation budget.
            return True
        # Use the measured cumulative wait as the final bound as well as the
        # wall-clock deadline. Scheduler retries can revisit the queue-ready
        # branch between hold slices, so an absolute episode deadline alone
        # must not be able to re-arm starvation forever.
        if (getattr(self, 'hold_rx_starvation', False)
                and call.hold_time >= getattr(
                    self, 'max_starvation_hold_seconds', 5.0)):
            call.rx_starvation_exhausted = True
            call.rx_hold_until = None
            return True
        # Experimental, localhost-only V.34 control: never repeat input or
        # waive a deadline. Read current native state, not cached progress or
        # data_mode (the latter is a TX-buffer-promotion flag).
        experiment = getattr(call, 'data_rx_resume', None)
        if (experiment is not None and getattr(self, 'experimental_data_rx_resume', False)
                and self.realtime and self.call is call
                and not self.repeat_rx_underrun and call.packets > 0
                and call.rx_hold_until is not None and needed == 320
                and SAMPLES_PER_PACKET <= len(call.rx) < needed):
            dm = getattr(call.card, 'dm', None)
            peer = getattr(getattr(self, 'ppp', None), 'peer', None)
            lapm = getattr(call.card, 'lapm', None)
            if experiment.decide(call, now, current_trn=int(dm[0x3fc2]) if dm is not None else None,
                                 ppp_up=getattr(peer, 'up', False),
                                 lapm_ready=getattr(lapm, 'data_ready', False)):
                needed = SAMPLES_PER_PACKET
                if call.media_trace is not None:
                    call.media_trace.record('data_rx_resume', call, now)
        if len(call.rx) >= needed:
            call.rx_repeat_count = 0
            call.rx_hold_until = None
            return True
        if call.rx_hold_until is None:
            call.rx_hold_until = now + self.rx_hold_seconds
            if (getattr(self, 'hold_rx_starvation', False)
                    and call.rx_starvation_deadline is None):
                call.rx_starvation_deadline = (
                    call.rx_hold_until + self.max_starvation_hold_seconds)
        if now < call.rx_hold_until:
            call.rx_holds += 1
            # Retry soon, but *not* by moving the media schedule. Writing
            # `next_tick = now + 0.002` here discarded however far behind the
            # schedule already was, so every hold quietly forgave the deficit
            # instead of making the loop work it off -- 27 holds on one live
            # call, against an 84 ms residual deficit the catch-up had
            # otherwise recovered 84% of. The quanta are owed either way: the
            # samples behind them are real received audio that has arrived,
            # and running them late is what the drain above exists to undo.
            call.rx_retry_at = now + 0.002
            call.hold_time += 0.002
            return False
        if getattr(self, 'hold_rx_starvation', False):
            # Do not hand the modem a fabricated quantum after the jitter
            # margin expires.  The wire clock continues independently, while
            # the virtual modem waits for fresh RTP and avoids turning a
            # transient host stall into an ever-growing CPU catch-up loop.
            # A persistent loss must nevertheless have a bound: holding
            # forever leaves TCP/LAPM alive-looking but permanently unable to
            # make progress.  After the bounded grace, advance once using
            # the existing silence/recovery path so the modem can either
            # recover or declare the link failed normally.
            starvation_deadline = getattr(call, 'rx_starvation_deadline', None)
            if (starvation_deadline is not None
                    and now < starvation_deadline):
                call.rx_holds += 1
                call.rx_retry_at = now + 0.002
                call.hold_time += 0.002
                return False
            call.rx_starvation_exhausted = True
        # Waited out the whole hold: the peer has genuinely stopped sending, so
        # run the quantum on silence rather than stalling the call.
        call.rx_hold_until = None
        return True

    def receive_health(self, call: Call) -> None:
        """Report the level of what the modem is being handed, and its verdict.

        The upstream rate a call settles on is set by DM(0x0FCF), and across
        the archive that word only ever lands in five bands. The receiver's own
        SNRatio says why, and says it far more sharply than a level alone
        would: over one call's 21,454 data-state records, DM(0x3F78) moving
        from 0x22 to 0x29 -- seven units -- took SNRatio from 36.5 dB to
        13.5 dB. Twenty-three decibels for seven is not what adding noise to a
        signal does, and it is the shape of something in the receive chain
        rather than something on the line.

        Both halves are printed together because neither is worth much alone:
        the measured level says what arrived, and SNRatio says what the
        receiver made of it.
        """
        second = call.samples // 8000
        if second == call.reported_rx_second or not call.rx_energy_samples:
            return
        if second % 10 and call.reported_rx_second >= 0:
            return
        call.reported_rx_second = second
        mean_square = call.rx_energy / call.rx_energy_samples
        rms = math.sqrt(mean_square) or 1e-9
        peak = max(call.rx_peak_high, -call.rx_peak_low) or 1
        call.rx_energy = call.rx_energy_samples = 0
        call.rx_peak_high = call.rx_peak_low = 0
        dm = getattr(call.card, 'dm', None)
        verdict = ''
        if dm is not None:
            # SNRatio is half-dB steps from 8 dB at 0x00; RxLevel and
            # Signalquality are the receiver's own words for the same call.
            verdict = (f', SNRatio {8 + dm[0x3F7D] / 2:.1f} dB '
                       f'(0x{dm[0x3F7D]:02x}), RxLevel 0x{dm[0x3F78]:02x}, '
                       f'Signalquality 0x{dm[0x3F86]:04x}, '
                       f'upstream quality 0x{dm[0x0FCF]:04x} '
                       f'ceiling {dm[0x20BA] * 2400} bit/s')
        print(f'[rx] {second} s: level {20 * math.log10(rms / DBM0_RMS):.1f} '
              f'dBm0, peak {20 * math.log10(peak / 32124):.1f} dBFS{verdict}')

    def transmit_health(self, call: Call) -> str:
        """How close the cushion came to running out.

        The low-water mark is the figure that matters: a buffer that never
        drops below its target was never tested, and one that reaches zero is
        letting emulator stalls back onto the wire. `rtp_pcap_timing.py` on the
        capture is the confirmation, but this says it during the call.
        """
        if not self.tx_target_quanta:
            return 'tx buffer off'
        low = (call.tx_queue_low if call.tx_queue_low <= self.tx_target_quanta
               else self.tx_target_quanta)
        wire = ('up' if call.tx_thread is not None
                and call.tx_thread.is_alive() else 'down')
        return (f'tx buffer {len(call.tx_queue)}/{self.tx_target_quanta} '
                f'(low {low}, {call.tx_underruns} underruns, '
                f'wire {wire}, sent {call.tx_sends})')

    @staticmethod
    def tick_cost(call: Call) -> str:
        """What a 20 ms quantum costs, and what that leaves to recover with.

        This is the pacing story in one clause. The transmit stream of a live
        call measured -1240 ppm against a receive stream at -5, and the wire
        said why: after a stall the loop runs quanta back to back, and those
        recovery quanta came out at a median 17.3 ms apiece. 20 ms of media for
        17 ms of real time is 3 ms of headroom, so a 73 ms stall takes half a
        second to repay and the next one lands first. Nothing was reporting it:
        a worst-tick figure and a count over an 18 ms budget cannot tell 3 ms
        of headroom from 15, and the median sat just under the alarm.
        """
        if not call.tick_count:
            return 'tick cost n/a'
        mean = call.tick_seconds / call.tick_count
        # The bucket the 95th percentile falls in, from the 2 ms histogram.
        target = call.tick_count * 0.95
        seen = 0
        p95 = len(call.tick_histogram) - 1
        for index, count in enumerate(call.tick_histogram):
            seen += count
            if seen >= target:
                p95 = index
                break
        share = (f'{call.pump_seconds / call.tick_seconds * 100:.0f}% pump/'
                 f'{call.diag_seconds / call.tick_seconds * 100:.0f}% capture/'
                 f'{call.send_seconds / call.tick_seconds * 100:.0f}% rtp/'
                 f'{call.link_seconds / call.tick_seconds * 100:.0f}% v42+ppp'
                 if call.tick_seconds else '')
        # Truncated frames are reported once by the card, which cannot tell one
        # truncated frame from every frame being truncated -- and the two have
        # completely different costs. A task that never returns burns the whole
        # frame budget every sample, which is what a rig running at 0.01x real
        # time looks like from the outside, so the running count belongs in the
        # pacing line next to the tick cost it explains.
        truncated = getattr(call.card, 'truncated_frames', 0)
        return (f'tick cost mean {mean * 1000:.1f} ms p95 <{(p95 + 1) * 2} ms '
                f'({(TICK_SECONDS - mean) * 1000:.1f} ms headroom, {share}), '
                f'truncated frames {truncated}')

    def report_media(self, call: Call) -> None:
        second = call.samples // 8000
        # Force a report every 10s even if counters haven't changed, so the
        # pacing ratio is visible throughout the call.
        force = second % 10 == 0 and second != call.reported_second
        if second == call.reported_second:
            return
        call.reported_second = second
        # This is diagnostic telemetry, not a pacing input.  Counters such as
        # clock holds change on nearly every tick during a stressed call; do
        # not turn that into one synchronous print per second.  The ten-second
        # heartbeat is enough to monitor a long transfer without stealing time
        # from the media pump.
        if not force:
            return
        if call.v34_mailbox is not None:
            mailbox = call.v34_mailbox
            print(f'[v34-mailbox] {second}s: TX accepted/requested '
                  f'{mailbox.tx_accepted}/{mailbox.tx_requests}, '
                  f'RX {mailbox.rx_datagrams}, active={mailbox.active}; '
                  f'{mailbox.lapm.detection_summary()}')
            link = mailbox.lapm
            stats = link.stats
            print(f'[lapm] {second}s: connected={link.connected} '
                  f'V(S/A/R)={link.vs}/{link.va}/{link.vr} '
                  f'outstanding={link.outstanding} peer_busy={link.peer_busy} '
                  f'I rx/tx/retx={stats.i_rx}/{stats.i_tx}/{stats.i_retx} '
                  f'REJ rx/tx={stats.rej_rx}/{stats.rej_tx} '
                  f'RNR={stats.rnr_rx} polls={stats.poll_tx} '
                  f'HDLC good/bad/abort={link.decoder.good}/'
                  f'{link.decoder.bad_fcs}/{link.decoder.aborts} '
                  f'queued_bits={len(link.tx)} app_tx={len(link.tx_stream)} '
                  f'app_rx={len(link.rx_data)}')
        # Include wall time so the pacing ratio is visible.
        if not hasattr(call, '_wall_start'):
            call._wall_start = time.monotonic()
        wall = time.monotonic() - call._wall_start
        counters = (call.rx_substituted, call.rx_dropped, call.rx_holds,
                    call.over_budget_ticks, call.catchup_deferrals)
        call.reported_counters = counters
        print(f'[media] {second} s: rx queue {len(call.rx)}, substituted '
              f'{call.rx_substituted}, dropped {call.rx_dropped}, clock holds '
              f'{call.rx_holds} ({call.hold_time * 1000:.0f} ms waiting), '
              f'ticks over {self.tick_budget * 1000:.0f} ms '
              f'{call.over_budget_ticks} (worst {call.worst_tick * 1000:.1f} ms), '
              f'catch-up deferrals {call.catchup_deferrals}, '
              f'{self.tick_cost(call)}, {self.transmit_health(call)}, '
              f'wall {wall:.1f}s (ratio {second / wall:.2f}x)')
        # The rig is wall-clock paced, so host speed feeds back into the
        # emulated sample timeline: an unloaded run spends most of its time
        # holding the clock, and one that cannot keep up never holds at all and
        # sees a different timeline. Session 188s measured the difference --
        # --watch-dm-writes on a hot address moved the V.32 stall by 1.8 M
        # cycles purely through log volume, and 188o's frame count was taken
        # under exactly that. Say so, once, rather than let it be silent.
        if second >= 5 and call.rx_holds < second * 10 and not call.host_bound_warned:
            call.host_bound_warned = True
            print(f'[media] WARNING: host-bound -- only {call.rx_holds} clock '
                  f'holds in {second} s, so the emulated timeline is being set '
                  f'by how fast this machine runs, not by the 8 kHz clock. '
                  f'Cycle counts and frame counts from this run are not '
                  f'comparable with an unloaded one. Usually log volume: gate '
                  f'watches with EICON_WATCH_OVERLAY and avoid watching hot '
                  f'addresses.')

    def pump_pty(self) -> None:
        """Service the terminal, whether or not a call is up.

        The data link is whatever the current call has; with no call there is
        none, which ``PtyLink.pump`` handles -- in command mode it reads
        regardless of the window, so an idle terminal still gets its AT
        commands answered.
        """
        call = self.call
        lapm = getattr(call.card, 'lapm', None) if call else None
        if self.pty is not None:
            self.pty.pump(lapm)
        self.pump_fax_dte()
        self.pump_ppp(lapm)
        self.check_link_failure(lapm)

    def pump_fax_dte(self) -> None:
        """Return native Class 1 N_DATA indications to the attached DTE."""
        if self.at is None or self.pty is None or self.call is None:
            return
        queue = getattr(self.call.card, 'fax_rx_queue', None)
        if queue is None:
            return
        while queue:
            frame = queue.popleft()
            decoded = decode_class1_n_data(frame)
            if decoded is None:
                continue
            payload, complete, result = decoded
            reply = self.at.fax_receive(payload, complete=complete,
                                        result=result)
            self.pty.write_terminal(reply)

    def check_link_failure(self, lapm) -> None:
        """Clear the call once the data link is unrecoverably down.

        A modem that loses V.42 beyond recovery drops the call, and the DTE
        redials; this endpoint used to hold the call open instead, so a PPP
        session whose link died at 145 s sat there to 320 s with a caller that
        had no way to know. LAPM has already tried to re-establish by the time
        `failed` is set, so there is nothing further to wait for.

        EICON_V42_HANGUP=0 keeps the call up for anyone watching the firmware
        rather than the session -- the link stays down either way.
        """
        if lapm is None or self.call is None or not self.services_link:
            return
        reason = getattr(lapm, 'failed', None)
        if reason is None or self.link_failure_reported:
            return
        self.link_failure_reported = True
        print(f'[v42] the data link is down and did not come back: {reason}')
        if os.environ.get('EICON_V42_HANGUP', '1') == '0':
            print('[v42] EICON_V42_HANGUP=0: leaving the call up')
            return
        self.hangup_call(f'V.42 link failure ({reason})')

    @property
    def services_link(self) -> bool:
        """Whether anything on this endpoint consumes the V.42 byte stream.

        A terminal and a PPP peer are alternatives -- they claim the same link
        -- so asking about one of them is never the right question.
        """
        return self.pty is not None or self.ppp_config is not None

    def pump_ppp(self, lapm) -> None:
        """Service the PPP peer, creating one when a call first has a link.

        Deferred until LAPM is up rather than built with the call: the peer
        sends its Configure-Request the moment it starts, and starting it
        against a link that cannot carry it yet would burn restarts on frames
        nobody receives.
        """
        if self.ppp_config is None or lapm is None or not lapm.data_ready:
            return
        if self.ppp is None:
            import dataclasses

            from ppp import LapmPppLink, PppPeer
            config = self.ppp_config
            if self.ppp_pool is not None:
                self.ppp_address = self.ppp_pool.allocate()
                config = dataclasses.replace(config,
                                             peer_address=self.ppp_address)
                print(f'[ppp] assigning {self.ppp_address} to this caller '
                      f'({len(self.ppp_pool)} of the pool in use)')
            peer = PppPeer(config)
            if self.ppp_network is not None:
                peer.attach_network(self.ppp_network)
            self.ppp = LapmPppLink(peer)
        # PPP can finish its own negotiation while the modem is still walking
        # the V.90 training ladder.  Promoting the large steady-state cushion
        # at that point lets the media scheduler run ahead of training and
        # destabilizes the carrier.  Wait for the card's published data-state
        # milestone; LAPM is necessary, but it is not the modem's data gate.
        trn_progress = self.call.card.dm[0x3fc2]
        if (self.ppp.peer.up and trn_progress >= 0x00c0
                and not self.data_buffer_promoted
                and self.data_tx_buffer_quanta > self.tx_target_quanta):
            self.tx_target_quanta = self.data_tx_buffer_quanta
            self.data_buffer_promoted = True
            # Keep the modem clock wall-clock paced. Running ahead of the RTP
            # producer immediately after IPCP drains the receive queue and
            # turns the cushion into a V.42 stall.
            self.data_mode = True
            # Training must never repeat synthetic audio, but a sustained
            # data call can hit a host scheduling gap after PPP is already
            # established. Arm the existing bounded underrun recovery only at
            # this data gate; enabling it during training destabilizes V.90.
            if self.repeat_after_data:
                self.repeat_tx_underrun = True
                self.repeat_rx_underrun = True
            print(f'[media] PPP up; transmit buffer promoted to '
                  f'{self.tx_target_quanta * self.rtp_packet_ms} ms', flush=True)
        self.ppp.pump(lapm, time.monotonic())
        # Process application replies after incoming IP has been delivered,
        # then immediately drain the generated bytes below in this same turn.
        if self.ppp_qualify is not None:
            self.ppp_qualify.pump(self.ppp.peer)
        if self.ppp_file_upload is not None:
            self.ppp_file_upload.pump(self.ppp.peer)
        if self.ppp_tcp_upload is not None:
            self.ppp_tcp_upload.pump(self.ppp.peer)
        if self.ppp_tcp_upload is not None or self.ppp_qualify is not None:
            # The uploader may have generated a TCP ACK or data segment while
            # processing peer.rx_ip. Drain it in this same media turn so it is
            # not left behind in PppPeer.tx until the next LAPM opportunity.
            self.ppp.pump(lapm, time.monotonic())
        if self.ppp_ping:
            self.service_ppp_ping(time.monotonic())

    def service_ppp_ping(self, now: float) -> None:
        """Send `--ppp-ping` echo requests once IPCP is up, and match replies.

        One a second, because the point is a round trip over a 2400 bit/s link
        and not a throughput test: an 8-byte payload is already ~0.2 s of line
        time each way once framing and LAPM are counted.

        The client end terminates IP itself -- no network is attached on that
        side -- so replies arrive in `peer.rx_ip` rather than going anywhere.
        """
        from ppp import icmp_echo_request, parse_icmp_echo_reply
        peer = self.ppp.peer
        if not peer.up:
            return
        for packet in peer.rx_ip:
            match = parse_icmp_echo_reply(packet)
            if match is None:
                continue
            identifier, sequence = match
            sent = self.ppp_ping_sent.pop(sequence, None)
            if sent is None:
                continue
            self.ppp_ping_replies += 1
            print(f'[ping] reply seq={sequence} in '
                  f'{(now - sent) * 1000:.0f} ms')
        del peer.rx_ip[:]
        if self.ppp_ping_seq >= self.ppp_ping_count or now < self.ppp_ping_due:
            return
        # `assigned` is what the far end settled on for itself, which on the
        # client is the server's own address -- the same value on_ipcp_up()
        # prints as `peer=`.
        destination = (self.ppp_ping if self.ppp_ping != 'peer' else
                       (peer.ipcp.assigned or peer.peer_address))
        self.ppp_ping_seq += 1
        self.ppp_ping_due = now + 1.0
        self.ppp_ping_sent[self.ppp_ping_seq] = now
        peer.send_ip(icmp_echo_request(peer.ipcp.local_address, destination,
                                       sequence=self.ppp_ping_seq))
        print(f'[ping] {destination} seq={self.ppp_ping_seq} sent')

    def close_ppp(self) -> None:
        """Tear the PPP peer down with the call that carried it."""
        if self.ppp_qualify is not None:
            self.ppp_qualify.close()
        if self.ppp_file_upload is not None:
            self.ppp_file_upload.close()
        if self.ppp_tcp_upload is not None:
            self.ppp_tcp_upload.close()
        if self.ppp is None:
            return
        self.ppp.close(time.monotonic())
        self.ppp = None
        if self.ppp_address is not None:
            # Drop this caller's flows before its address goes back in the
            # pool. The next caller can be issued the same address long before
            # the NAT's idle timeout would have reaped them, and it must not
            # inherit someone else's connections.
            dropper = getattr(self.ppp_network, 'drop_client', None)
            if dropper is not None:
                dropped = dropper(self.ppp_address)
                if dropped:
                    print(f'[ppp] closed {dropped} flow(s) for '
                          f'{self.ppp_address}')
            if self.ppp_pool is not None:
                self.ppp_pool.release(self.ppp_address)
            self.ppp_address = None

    def next_wakeup(self, now: float) -> float:
        """Selector timeout. A backlogged receive queue means do not sleep: the
        catch-up cap deliberately returns here between batches of quanta, and
        sleeping until the next scheduled tick would pace the drain back to real
        time and leave the backlog standing as latency for the rest of the call.
        """
        call = self.call
        if not call:
            # An attached terminal is polled rather than selected on: the PTY
            # master stays readable while LAPM back-pressure blocks a read, so
            # putting it in the selector would spin. 20 ms is imperceptible at
            # a keyboard and costs nothing while idle.
            return 0.02 if self.pty is not None else 0.25
        if not self.realtime and len(call.rx) > self.rx_drain_samples:
            return 0.0
        # A clock hold sets rx_retry_at rather than moving next_tick, so the
        # wake-up is whichever comes first: the next scheduled quantum, or the
        # short retry that is waiting for a packet to arrive.
        if self.tx_target_quanta:
            # Producing is gated on the queue, not the clock, so being below
            # target is work available now. Otherwise the only deadline is the
            # wire clock, which must not be slept through: it is the one thing
            # here the far end can measure.
            if call.rx_hold_until is not None and call.rx_retry_at > now:
                # The wire thread owns next_send. Its overdue deadline cannot
                # make RX become ready; keep the retry bounded and let readable
                # RTP interrupt select immediately instead of busy-polling.
                return min(0.25, call.rx_retry_at - now)
            # Read the deadline before queue depth. The wire thread pops
            # before advancing next_send; pairing a pre-pop full queue with
            # the post-pop deadline would sleep through a refill opportunity.
            due = call.next_send or (now + self.rtp_packet_seconds)
            if self.wants_quantum(call, now):
                return 0.0
        else:
            due = call.next_tick
        if call.rx_retry_at > now:
            due = min(due, call.rx_retry_at)
        return max(0.0, min(0.25, due - now))

    def wants_quantum(self, call: Call, now: float) -> bool:
        """Whether the emulator should run another 160 samples right now.

        With the transmit buffer on this is the queue depth and nothing else,
        which makes the emulator what it physically is -- a DSP consuming a
        sample stream -- instead of something driven by the wall clock. It
        cannot run away: it can only produce from received audio, so the
        peer's own clock is the long-run pacing, and the queue caps the
        short-run. The cushion costs no added delay either, because it is
        filled out of the receive jitter buffer that was already holding the
        same audio a stage earlier.

        With the buffer off (`--tx-buffer-ms 0`) it is the wall-clock schedule
        exactly as it was.
        """
        if not self.tx_target_quanta:
            return now >= call.next_tick
        return len(call.tx_queue) < self.tx_target_quanta

    def _queue_rtp(self, call: Call, linear: list[int]) -> None:
        """Encode one produced quantum and put it in line for the wire.

        Shared by the modem tick and the setup gap, so a held-off end still
        produces an unbroken RTP stream: the far end's clock is fed from this
        socket and nothing else, and a gap in the sequence would hold its modem
        clock rather than sound like an idle line.

        Encoding happens here rather than in the sender so that the send path
        is a header, a sendto and nothing else. What the sender must not do is
        work: it is the only thing on this thread with a real deadline.
        """
        _host_pcmu = HOST_PCMU_ENCODER
        if (HOST_PCMU_ENCODER_AFTER_STATE is not None
                and self.law == 'pcmu'):
            _host_pcmu = (_host_pcmu or
                          (int(call.card.dm[0x3fc2]) & 0xffff)
                          >= HOST_PCMU_ENCODER_AFTER_STATE)
        if _host_pcmu and self.law == 'pcmu':
            encoded = bytes(_encode_ulaw(sample) for sample in linear)
        else:
            encoded = self.codec.encode_g711(linear)
        raw = getattr(call, 'raw_tx_codes', None)
        if raw is not None:
            if len(raw) != len(encoded):
                raise RuntimeError(
                    f'raw TX replay length {len(raw)} != RTP quantum '
                    f'{len(encoded)}')
            if (TX_FILE_STATE_RAW and any(code is not None for code in raw)
                    and not getattr(call, '_raw_tx_logged', False)):
                print('[media] raw TX_FILE_STATE replay active '
                      f'wire=0x{raw[0] if raw[0] is not None else encoded[0]:02x}')
                call._raw_tx_logged = True
            encoded = bytes(
                raw_code if raw_code is not None else encoded[index]
                for index, raw_code in enumerate(raw))
            call.raw_tx_codes = None
        # DSP frames remain 160 samples; only complete wire packets enter
        # the sender queue. The producer owns the partial packet exclusively.
        call.tx_pending.extend(encoded)
        while len(call.tx_pending) >= self.rtp_packet_samples:
            call.tx_queue.append(bytes(call.tx_pending[:self.rtp_packet_samples]))
            call.tx_wake.set()
            if call.media_trace is not None:
                call.media_trace.record('tx_enqueue', call)
            del call.tx_pending[:self.rtp_packet_samples]
        if not self.tx_target_quanta:
            # Buffering disabled: straight to the wire, as it was before the
            # queue existed. The schedule is not consulted at all, so nothing
            # can slip and nothing can be held.
            while call.tx_queue:
                self.transmit_one(call)

    def start_transmit_clock(self, call: Call) -> None:
        """Run the wire clock on its own thread.

        A queue alone does not decouple anything, and simulating it said so
        before a call had to: the emulator holds the thread for the whole of a
        70 ms stall, so a single-threaded sender cannot send during one however
        deep the cushion is. It converts a gap into a gap followed by a burst
        and leaves the far modem with the same hole.

        A thread does work here, and for a reason worth stating: the data pump
        is `ctypes.CDLL`, which releases the GIL for the whole of every
        `adsp2181_run`, and there are 320 of those in a quantum. On the
        measured host, with a main thread executing pure Python (yielding on
        the 5 ms switch interval), a 20 ms sender was late by a median 4 ms
        and at most 5 ms. That is an observation, not a scheduling guarantee:
        OS/VM pauses can still delay this thread. Tests check independent
        progress and absolute deadlines separately from host latency.

        Only this thread touches the socket's transmit side, the sequence
        numbers and the queue's read end. One producer publishes into the
        deque and signals tx_wake; that Event is a hint, not a packet count.
        The consumer always rechecks the queue and absolute deadline.
        """
        if not self.tx_target_quanta:
            return
        # A transient socket/runtime exception must not permanently strand the
        # bearer with a full transmit queue.  The media loop is the authority
        # for the clock lifetime, so it can replace a dead wire thread at the
        # next quantum instead of silently stopping RTP in one direction.
        if call.tx_thread is not None:
            if call.tx_thread.is_alive():
                return
            call.tx_thread = None
        call.tx_stop = threading.Event()
        call.tx_thread = threading.Thread(
            target=self._transmit_loop, args=(call,),
            name='rtp-wire-clock', daemon=True)
        call.tx_thread.start()

    def stop_transmit_clock(self, call: Call) -> None:
        if call.tx_thread is None:
            return
        call.tx_stop.set()
        call.tx_wake.set()
        call.tx_thread.join(timeout=1.0)
        call.tx_thread = None

    def _transmit_loop(self, call: Call) -> None:
        while not call.tx_stop.is_set():
            try:
                # Clear BEFORE checking the queue/deadline. Publication either
                # precedes that check (so we see the packet), or sets this Event
                # afterward (so wait cannot lose the notification).
                call.tx_wake.clear()
                if call.tx_stop.is_set():
                    return
                checked_at = time.monotonic()
                if not call.next_send or checked_at >= call.next_send:
                    self.service_transmit(call, checked_at)
                now = time.monotonic()
                if not call.next_send:
                    wait = self.rtp_packet_seconds  # still prefilling
                elif call.next_send > now:
                    wait = call.next_send - now  # never send early on enqueue
                elif call.tx_queue:
                    continue  # real queued audio can repay schedule debt
                else:
                    # No work: sleep until publication, stop, or the next
                    # underrun-accounting boundary. Never spin on past time,
                    # and never sleep through fresh audio arriving late.
                    boundary = call.next_send + self.rtp_packet_seconds
                    if checked_at < boundary <= now:
                        # A slow send crossed the empty-queue grace period.
                        # Account for it before fresh audio can hide the miss.
                        continue
                    # Already serviced an overdue repeat: avoid a busy loop.
                    wait = boundary - now if boundary > now else self.rtp_packet_seconds
                call.tx_wake.wait(wait)
            except Exception as exc:              # pragma: no cover
                # A dead wire clock is silent, and silence here looks exactly
                # like a modem fault at the far end. Say so and stop.
                print(f'[media] the wire clock failed: {exc!r}')
                return

    def service_transmit(self, call: Call, now: float) -> None:
        """Hand queued quanta to the wire on a configured packet schedule.

        This is the whole point of the queue. The emulator produces a quantum
        in a median 17 ms and occasionally stalls for 70-100, and until now
        each quantum went out at the moment it was produced, so the wire
        inherited every one of those stalls -- a transmit stream at -1240 ppm
        against a receive stream at -5. `next_send` accumulates absolutely, so
        as long as the queue is not empty the far end sees exactly 8000 Hz
        whatever the emulator is doing.

        An empty queue is the one case that cannot be papered over. Sending
        invented silence to keep the schedule is precisely the sin `rx_ready`
        refuses in the other direction -- a hole in the middle of what a modem
        is measuring is not recoverable, and it is worse than late audio. So an
        underrun slips the schedule to now and is counted; that is no worse
        than the old behaviour, which slipped on every quantum.
        """
        if not self.tx_target_quanta:
            return
        if (getattr(self, 'repeat_tx_underrun', False)
                and self.recovery_buffer_quanta > self.tx_target_quanta
                and call.tx_underruns >= 4
                and call.samples >= 30 * 8000):
            old_target = self.tx_target_quanta
            self.tx_target_quanta = self.recovery_buffer_quanta
            print('[media] underrun recovery: expanding transmit '
                  f'buffer {old_target * self.rtp_packet_ms} ms -> '
                  f'{self.tx_target_quanta * self.rtp_packet_ms} ms', flush=True)
        if (getattr(self, 'repeat_tx_underrun', False)
                and self.deep_recovery_buffer_quanta > self.tx_target_quanta
                and call.tx_underruns >= 16
                and call.samples >= 300 * 8000):
            old_target = self.tx_target_quanta
            self.tx_target_quanta = self.deep_recovery_buffer_quanta
            print('[media] sustained underrun recovery: expanding transmit '
                  f'buffer {old_target * self.rtp_packet_ms} ms -> '
                  f'{self.tx_target_quanta * self.rtp_packet_ms} ms', flush=True)
        if not call.tx_queue:
            if call.next_send and now >= call.next_send + self.rtp_packet_seconds:
                call.tx_underruns += 1
                if call.media_trace is not None:
                    call.media_trace.record('underrun', call)
                if (getattr(self, 'hold_rx_starvation', False)
                        and call.tx_repeat_count >= self.max_tx_repeats
                        and not getattr(call, 'rx_starvation_exhausted', False)):
                    # A repeated TX quantum is not continuity: it is stale
                    # modem data.  When starvation hold is enabled, omit the
                    # quantum and pause this wire clock; the peer's matching
                    # RX hold will wait for fresh media instead of advancing
                    # its modem state through fabricated symbols.
                    call.next_send = now + self.rtp_packet_seconds
                    return
                if (getattr(self, 'repeat_tx_underrun', False)
                        and call.tx_last_payload is not None
                        and (not getattr(self, 'hold_rx_starvation', False)
                             or call.tx_repeat_count < self.max_tx_repeats
                             or getattr(call, 'rx_starvation_exhausted', False))):
                    # Keep RTP sequence/timestamp advancing at the wire rate.
                    # A repeated quantum preserves carrier timing through a
                    # brief producer stall and lets V.42's own FEC/retry
                    # machinery handle the damaged modem symbols.
                    self.transmit_one(call, call.tx_last_payload)
                    call.tx_repeat_count += 1
                    call.next_send += self.rtp_packet_seconds
                else:
                    # A quantum's worth past due with nothing to send: the
                    # emulator is behind, not the clock.
                    call.next_send = now
            return
        call.tx_queue_low = min(call.tx_queue_low, len(call.tx_queue))
        if not call.next_send:
            if len(call.tx_queue) < self.tx_target_quanta:
                return                      # still filling the cushion
            call.next_send = now
            print(f'[media] transmit buffer primed: '
                  f'{len(call.tx_queue) * self.rtp_packet_ms} ms of '
                  f'produced audio, wire clock started')
        while call.tx_queue and now >= call.next_send:
            self.transmit_one(call)
            call.next_send += self.rtp_packet_seconds

    def transmit_one(self, call: Call, payload: bytes | None = None) -> None:
        """Put a queued (or explicitly repeated) quantum on the wire."""
        if call.media_trace is not None:
            call.media_trace.record('tx_send', call)
        if payload is None:
            payload = call.tx_queue.popleft()
            call.tx_last_payload = payload
            call.tx_repeat_count = 0
        call.tx_sends += 1
        marker = 0x80 if call.packets == 0 else 0
        header = struct.pack('!BBHII', 0x80, marker | self.payload_type,
                             call.tx_seq, call.tx_timestamp, call.ssrc)
        packet = header + payload
        self.rtp.sendto(packet, call.rtp_peer)
        if self.capture:
            # Timestamp send completion, not address lookup or capture-lock delay.
            sent_ns = time.time_ns()
            source_ip = local_address_for(call.sip_peer, self.bind,
                                          self.advertised)
            self.capture.write(packet, payload, (source_ip, self.rtp_port),
                               call.rtp_peer, True, wall_ns=sent_ns)
        call.tx_seq = (call.tx_seq + 1) & 0xFFFF
        call.tx_timestamp = (call.tx_timestamp
                             + len(payload)) & 0xFFFFFFFF
        call.packets += 1

    def media_tick(self, now: float) -> None:
        call = self.call
        if not call:
            return
        if call.media_trace is None and getattr(self, 'media_trace_dir', None) is not None:
            from media_clock_trace import MediaClockTrace
            self.media_trace_calls += 1
            call.media_trace = MediaClockTrace(
                self.media_trace_dir / f'call-{self.media_trace_calls:03}.json',
                settings=dict(rx_prefill_samples=self.rx_prefill_samples,
                              tx_target_packets=self.tx_target_quanta,
                              producer_quantum_samples=SAMPLES_PER_PACKET,
                              packet_seconds=self.rtp_packet_seconds,
                              rx_hold_seconds=self.rx_hold_seconds,
                              experimental_data_rx_resume=getattr(self, 'experimental_data_rx_resume', False)))
        if getattr(call, 'data_rx_resume', None) is None and getattr(self, 'experimental_data_rx_resume', False):
            from data_rx_resume import DataRxResume
            call.data_rx_resume = DataRxResume()
        if getattr(call, 'producer_profile', None) is None and getattr(self, 'producer_profile_enabled', False):
            from producer_profile import ProducerProfile
            detail = None
            if getattr(self, 'producer_detail_enabled', False):
                from producer_detail import ProducerDetail, native_reader
                detail = ProducerDetail(native_reader(dsp_drive.ADSP, call.card), type(call.card).__name__)
            call.producer_profile = ProducerProfile(
                call.media_trace.path.parent / 'producer-profiles' / call.media_trace.path.name, detail=detail)
        profile = getattr(call, 'producer_profile', None)
        # The media clock starts when the bearer opens, not when the Call
        # object was created. SIP setup, the ring cadence and several seconds
        # of firmware boot all sit in between, and carrying that deficit into
        # the first tick makes the endpoint burst every owed quantum at full
        # CPU speed: measured, the answerer delivered 2.66 s of media in the
        # first wall second, the caller's receive queue hit its high-water and
        # discarded 9440 samples, and what it discarded was the start of
        # ANSam. Start the clock here instead.
        if call.packets == 0 and now > call.next_tick:
            call.next_tick = now
        # Never manufacture or drop modem-clock samples to chase wall time.
        # If the process wakes late, run each elapsed 160-sample quantum -- but
        # only a few per wake-up, so that RTP reads are serviced in between and
        # the receive queue is not driven into its high-water discard while the
        # emulator catches up.
        served = 0
        while self.call is call:
            # Draining a backlog is how accumulated latency is given back. The
            # queue only rises above target because this thread lost wall time,
            # and what is queued is real received audio, so consume it ahead of
            # schedule instead of leaving it as permanent one-way delay.
            # In realtime mode (loopback) the catch-up is disabled so both
            # endpoints process at wall-clock rate, keeping the V.8/V.34
            # handshake synchronized instead of one racing ahead of the other.
            if not self.realtime and len(call.rx) > self.rx_drain_samples:
                call.next_tick = min(call.next_tick, now)
            # The wire clock is the thread's; this loop only produces.
            self.start_transmit_clock(call)
            if not self.wants_quantum(call, now):
                return
            if served >= self.catchup_quanta:
                call.catchup_deferrals += 1
                return
            if call.gap_samples < self.setup_gap_samples:
                # Not on the line yet. Send the idle PCM the bearer carries so
                # the far end's clock is fed, drop what arrives (this modem was
                # not listening to it), and do not clock the card: its own
                # timers must start when it answers, not when the bearer came
                # up. Sequence and timestamp advance because those are wire
                # state, not modem state.
                if call.gap_samples == 0:
                    print(f'[media] setup gap: holding this end off the line '
                          f'for {self.setup_gap_samples / 8:.0f} ms of bearer '
                          f'time (idle PCM only)')
                call.rx.clear()
                self._queue_rtp(call, [0] * SAMPLES_PER_PACKET)
                call.gap_samples += SAMPLES_PER_PACKET
                call.next_tick += SAMPLES_PER_PACKET / 8000
                if call.gap_samples >= self.setup_gap_samples:
                    print('[media] setup gap over; this end is on the line')
                served += 1
                continue
            if not self.rx_ready(call, now):
                return
            tick_start = time.monotonic()
            if profile is not None:
                profile.begin(call)
            if call.media_trace is not None:
                call.media_trace.record('producer_begin', call)
            linear: list[int] = []
            reactive_rx_codes: list[int] = []
            if TX_FILE_STATE_RAW and TX_FILE_STATE is not None:
                call.raw_tx_codes = []
            received_codes: list[int] = []
            for sample_index in range(SAMPLES_PER_PACKET):
                if call.rx:
                    received = call.rx.popleft()
                elif (self.repeat_rx_underrun and call.rx_last_codes is not None):
                    received = call.rx_last_codes[sample_index]
                else:
                    received = self.silence
                    if call.samples >= self.rx_guard_samples:
                        call.rx_substituted += 1
                received_codes.append(received)
                # Ignore the FXS off-hook transient before presenting the
                # seized bearer to the modem. The Courier/ATA produces a
                # near-full-scale pulse about 100 ms after SIP answer; without
                # this guard DIAL falsely selects V.OWN before ANSam starts.
                code = self.silence if call.samples < self.rx_guard_samples else received
                # EICON_RX_PRIME_LEVEL: the live signal, sampled over the
                # second before the splice opens, is what the frozen receive
                # gain was trained on. Measure it here, while `code` is still
                # the real line.
                _primed_idx = None
                if RX_PRIME_LEVEL is not None:
                    _pspec = RX_PRIME_SYNC or RX_PRIME
                    if _pspec is not None and call.samples < _pspec[1]:
                        _lin = self.linear_table[code]
                        call.prime_live_sq += float(_lin) * _lin
                        call.prime_live_n += 1
                        if call.prime_live_n >= PRIME_LEVEL_WINDOW:
                            _rms = math.sqrt(call.prime_live_sq
                                             / call.prime_live_n)
                            if _rms >= PRIME_LEVEL_FLOOR:
                                call.prime_live_rms = _rms
                            call.prime_live_sq = 0.0
                            call.prime_live_n = 0
                if RX_PRIME is not None:
                    _pd, _ps, _pe, _po = RX_PRIME
                    if _ps <= call.samples < _pe:
                        _idx = _po + (call.samples - _ps)
                        if 0 <= _idx < len(_pd):
                            code = _pd[_idx]
                            _primed_idx = _idx
                if RX_PRIME_SYNC is not None:
                    _pd, _ps, _pe, _po, _pm = RX_PRIME_SYNC
                    if _ps <= call.samples < _pe:
                        if call.prime_sync_offset is None:
                            call.prime_sync_offset = _po
                        # Re-anchor the cursor the first time the caller enters a
                        # mapped TrnProgress milestone: make this sample read the
                        # recording second the milestone occurs at there.
                        _trn = call.card.dm[0x3FC2]
                        if (RX_PRIME_SYNC_PEER_STATE_FILE
                                and call.samples - call.prime_peer_read_sample
                                >= 160):
                            try:
                                call.prime_peer_state = int(Path(
                                    RX_PRIME_SYNC_PEER_STATE_FILE).read_text()
                                    .strip(), 16) & 0xFFFF
                            except (OSError, ValueError):
                                pass
                            call.prime_peer_read_sample = call.samples
                        if call.prime_peer_state >= 0:
                            _trn = call.prime_peer_state
                        _win = _pm.get(_trn)
                        if _win is not None and _win[1] is not None:
                            # A windowed milestone: hold this segment for as
                            # long as the caller stays in the state, looping
                            # inside it rather than running past its end.
                            if _trn != call.prime_hold_state:
                                call.prime_hold_state = _trn
                                call.prime_hold_since = call.samples
                                self.trace(
                                    f'[prime-sync] sample {call.samples} '
                                    f'({call.samples / 8000:.3f}s): caller '
                                    f'TrnProgress 0x{_trn:04x} -> hold '
                                    f'recording {_win[0] / 8000:.3f}'
                                    f'-{_win[1] / 8000:.3f}s')
                            _span = max(1, _win[1] - _win[0])
                            _idx = _win[0] + ((call.samples
                                               - call.prime_hold_since) % _span)
                        else:
                            if _win is not None and _trn not in call.prime_sync_seen:
                                call.prime_sync_seen.add(_trn)
                                call.prime_hold_state = _trn
                                call.prime_sync_offset = _win[0] - (call.samples - _ps)
                                self.trace(f'[prime-sync] sample {call.samples} '
                                           f'({call.samples / 8000:.3f}s): caller '
                                           f'TrnProgress 0x{_trn:04x} -> anchor '
                                           f'recording to {_win[0] / 8000:.3f}s')
                            _idx = call.prime_sync_offset + (call.samples - _ps)
                        if 0 <= _idx < len(_pd):
                            code = _pd[_idx]
                            _primed_idx = _idx
                if RX_PRIME_LEVEL is not None and _primed_idx is not None:
                    if call.prime_scale is None:
                        call.prime_scale = self._prime_level_scale(
                            call, (RX_PRIME_SYNC or RX_PRIME)[0], _primed_idx)
                    if call.prime_scale != 1.0:
                        code = _encode_ulaw(int(self.linear_table[code]
                                                * call.prime_scale))
                if RX_SWEEP is not None:
                    _f0, _f1, _ss, _se, _amp, _step, _duty, _flip = RX_SWEEP
                    if _ss <= call.samples < _se:
                        _n = (call.samples - _ss) // _step
                        _steps = max(1, (_se - _ss) // _step)
                        _freq = _f0 + (_f1 - _f0) * _n / _steps
                        _lvl = _amp[0] + (_amp[1] - _amp[0]) * _n / _steps
                        if _n != call.rx_sweep_step:
                            call.rx_sweep_step = _n
                            call.rx_sweep_phase = 0.0
                            self.trace(f'[rx-sweep] sample {call.samples} '
                                       f'({call.samples / 8000:.3f}s): '
                                       f'{_freq:.1f} Hz amp {_lvl:.0f}')
                        _into = (call.samples - _ss) % _step
                        call.rx_sweep_on = _into < _duty * _step
                        if call.rx_sweep_on:
                            call.rx_sweep_phase += 2 * math.pi * _freq / 8000
                            _sign = 1.0
                            if _flip and ((call.samples - _ss) // _flip) % 2:
                                _sign = -1.0
                            code = _encode_ulaw(int(_sign * _lvl * math.sin(
                                call.rx_sweep_phase)))
                    else:
                        call.rx_sweep_on = False
                if RX_REACT is not None and call.card.resident == RX_REACT[1]:
                    _hold, _ov, _sdm = RX_REACT
                    _cur = call.card.dm[_sdm]
                    if _cur != call.react_state:
                        # New outer state: default to pass-through (energy) and
                        # restart the stall timer. States that need the detector
                        # to fire advance immediately here; only the ones that
                        # need a gap fall through to the flip below.
                        call.react_state = _cur
                        call.react_since = call.samples
                        call.react_mode = 0
                    elif call.samples - call.react_since >= _hold:
                        call.react_mode = 1 if RX_REACT_LATCH else call.react_mode ^ 1
                        call.react_flips += 1
                        call.react_since = call.samples
                        self.trace(f'[react] sample {call.samples} '
                                   f'({call.samples / 8000:.3f}s): state '
                                   f'0x{_cur:04x} stalled, stimulus -> '
                                   f'{"mute" if call.react_mode else "pass"} '
                                   f'(flip {call.react_flips}) '
                                   f'event=0x{call.card.dm[0x10F3]:04x} '
                                   f'thresh=0x{call.card.dm[0x20F7]:04x} '
                                   f'rxbuf=0x{call.card.dm[0x0EC0]:04x} '
                                   f'rxsamp={"/".join(f"{call.card.dm[0x3F30+_i]:04x}" for _i in range(3))} '
                                   f'e38mean='
                                   f'{sum((w-0x10000 if w&0x8000 else w) for w in call.card.dm[0x0E38:0x0E3E])//6}')
                    if call.react_mode:
                        code = self.silence
                        # The mute drives the fed line to zero (rxbuf=0), but at a
                        # self-loop state like 0x0092 the page has stopped
                        # re-sampling the line, so its detector latch DM(0x10F3)
                        # stays stuck at the value it took when the answerer was
                        # last loud and never clears on the quiet input. A real
                        # segment gap clears it through handler 0x0A; with the
                        # line proven quiet here, do the same -- this is the
                        # reactive peer's gap taking effect, not a fabricated
                        # signal. Guarded by RX_REACT_CLEAR so the pure-audio
                        # gate can still be measured on its own.
                        if RX_REACT_CLEAR:
                            call.card.dm[0x10F3] = 0
                # What the modem is actually being handed, measured where it is
                # handed over. Two table lookups and two adds a sample; the
                # alternative is mining it out of a 26 MB capture afterwards,
                # which is how it went unexamined until the rate ladder made
                # someone ask.
                if call.reactive_engine is not None:
                    reactive_rx_codes.append(code)
                sample = self.linear_table[code]
                if call.analog_line is not None:
                    if not call.analog_line.seized:
                        call.analog_line.set_hook(True)
                        if hasattr(call.card, 'set_line_hook'):
                            call.card.set_line_hook(True)
                        print(f'[analog-line] off-hook at sample {call.samples}; '
                              'codec attached to line')
                    sample = call.analog_line.receive(sample)
                if (V90A_RX_GAIN is not None
                        and call.card.resident == 0x026B
                        and call.card.dm[0x3FC2] >= V90A_RX_GAIN[0]):
                    sample = max(-32768, min(32767, int(round(
                        sample * V90A_RX_GAIN[1]))))
                call.rx_energy += sample * sample
                call.rx_energy_samples += 1
                if sample > call.rx_peak_high:
                    call.rx_peak_high = sample
                elif sample < call.rx_peak_low:
                    call.rx_peak_low = sample
                line_word = (call.card.line_rx_word(code, sample)
                             if hasattr(call.card, 'line_rx_word') else code)
                if (V90D_RX_GAIN is not None
                        and call.card.resident == 0x026A
                        and call.card.dm[0x3FC2] >= V90D_RX_GAIN[0]):
                    signed_word = (line_word - 0x10000
                                    if line_word & 0x8000 else line_word)
                    line_word = max(-32768, min(32767, int(round(
                        signed_word * V90D_RX_GAIN[1]))))
                if self.capture is not None:
                    self.capture.write_fed(code, line_word)
                if (call.v34_mailbox is not None
                        and not getattr(call.card, 'mailbox_per_codec', False)):
                    call.v34_mailbox.before_sample()
                produced = call.card.frame_fast(line_word, call.samples)
                if (call.v34_mailbox is not None
                        and not getattr(call.card, 'mailbox_per_codec', False)):
                    call.v34_mailbox.after_sample()
                if (V90D_RESULT_OVERRIDE is not None
                        and call.card.resident == 0x026A
                        and call.card.dm[0x3FC2] >= 0x00C2):
                    call.card.dm[0x206D], call.card.dm[0x206E] = (
                        V90D_RESULT_OVERRIDE)
                if (EVENT_LOG is not None
                        and call.card.resident == EVENT_LOG[1]):
                    _dm = call.card.dm
                    _flag = _dm[0x10F3]
                    # EICON_EVENT_LOG[0] == 0 means "log on every flag change and
                    # report the run length just ended"; otherwise sample it
                    # periodically as before.
                    if EVENT_LOG[0] == 0:
                        if _flag != call.event_last_flag:
                            _run = call.samples - call.event_last_change
                            self.trace(f'[event] sample {call.samples} '
                                       f'({call.samples / 8000:.3f}s): '
                                       f'state=0x{_dm[0x20F9]:04x} '
                                       f'flag 0x{call.event_last_flag:04x}->'
                                       f'0x{_flag:04x} after {_run} samples '
                                       f'thresh=0x{_dm[0x20F7]:04x} '
                                       f'trn=0x{_dm[0x3FC2]:04x}')
                            call.event_last_flag = _flag
                            call.event_last_change = call.samples
                    elif call.samples % EVENT_LOG[0] == 0:
                        def _sw(v):  # signed 16-bit view
                            return v - 0x10000 if v & 0x8000 else v
                        self.trace(f'[event] sample {call.samples} '
                                   f'({call.samples / 8000:.3f}s): '
                                   f'state=0x{_dm[0x20F9]:04x} '
                                   f'flag=0x{_flag:04x} '
                                   f'thresh=0x{_dm[0x20F7]:04x} '
                                   f'rxbuf={_sw(_dm[0x0EC0])} '
                                   f'rxsamp={"/".join(str(_sw(_dm[0x3F30+_i])) for _i in range(6))} '
                                   f'detring={_sw(_dm[0x2200])}/{_dm[0x2201]:04x} '
                                   f'trn=0x{_dm[0x3FC2]:04x}')
                if (DM_SAMPLE is not None
                        and call.samples % DM_SAMPLE[1] == 0
                        and call.samples >= DM_SAMPLE[3]
                        and (DM_SAMPLE[4] == 0
                             or call.dm_sample_lines < DM_SAMPLE[4])
                        and (DM_SAMPLE[2] is None
                             or call.card.resident == DM_SAMPLE[2])):
                    _dm = call.card.dm
                    call.dm_sample_lines += 1

                    def _dsw(v):  # signed 16-bit view
                        return v - 0x10000 if v & 0x8000 else v
                    _words = ' '.join(
                        f'{_a:04x}=0x{_dm[_a]:04x}/{_dsw(_dm[_a])}'
                        for _a in DM_SAMPLE[0])
                    _tone = ' tone=1' if call.rx_sweep_on else ''
                    self.trace(f'[dmsample] sample {call.samples} '
                               f'({call.samples / 8000:.3f}s): '
                               f'state=0x{_dm[0x20F9]:04x} '
                               f'inner=0x{_dm[0x2104]:04x} {_words}{_tone}')
                if call.analog_line is not None:
                    if MUTE_OVERLAY:
                        call.analog_line.mute = (call.card.resident
                                                 in MUTE_OVERLAY)
                    produced = call.analog_line.transmit(produced)
                    digits = call.analog_line.detected_digits
                    if len(digits) > call.analog_digits_reported:
                        for digit in digits[call.analog_digits_reported:]:
                            print(f'[analog-line] outgoing DTMF {digit}')
                        call.analog_digits_reported = len(digits)
                if (TX_GAIN_AFTER_STATE is not None
                        and call.card.dm[0x3FC2] >= TX_GAIN_AFTER_STATE[0]):
                    produced = max(-32768, min(32767, int(round(
                        produced * TX_GAIN_AFTER_STATE[1]))))
                if TX_MUTE is not None and TX_MUTE[0] <= call.samples < TX_MUTE[1]:
                    produced = 0
                if TX_TONE is not None and TX_TONE[1] <= call.samples < TX_TONE[2]:
                    produced = int(TX_TONE[3] * math.sin(
                        2 * math.pi * TX_TONE[0] * call.samples / 8000))
                if TX_FILE is not None and TX_FILE[1] <= call.samples < TX_FILE[2]:
                    _fi = TX_FILE[3] + (call.samples - TX_FILE[1])
                    if 0 <= _fi < len(TX_FILE[0]):
                        produced = int(self.linear_table[TX_FILE[0][_fi]]
                                       * TX_FILE[4])
                if (TX_FILE_STATE is not None
                        and call.card.resident == TX_FILE_STATE[1]):
                    _state = call.card.dm[TX_FILE_STATE[2]] & 0xFFFF
                    _segment = TX_FILE_STATE[3].get(_state)
                    if _segment is not None:
                        _first, _last = _segment
                        _length = max(1, _last - _first)
                        if _state != call.tx_state_key:
                            call.tx_state_key = _state
                            call.tx_state_since = call.samples
                        _fi = _first + ((call.samples - call.tx_state_since)
                                        % _length)
                        if 0 <= _fi < len(TX_FILE_STATE[0]):
                            _raw_code = TX_FILE_STATE[0][_fi]
                            produced = int(self.linear_table[_raw_code])
                            if (TX_FILE_STATE_RAW
                                    and call.raw_tx_codes is not None):
                                call.raw_tx_codes.append(_raw_code)
                                if not getattr(call, '_raw_state_logged', False):
                                    print('[media] raw TX_FILE_STATE first '
                                          f'state=0x{_state:04x} '
                                          f'file_index={_fi} '
                                          f'code=0x{_raw_code:02x}')
                                    call._raw_state_logged = True
                elif (TX_FILE_STATE_RAW and TX_FILE_STATE is not None
                      and call.raw_tx_codes is not None):
                    call.raw_tx_codes.append(None)
                if (TX_FILE_STATE_RAW and TX_FILE_STATE is not None
                        and call.raw_tx_codes is not None
                        and len(call.raw_tx_codes) < len(linear) + 1):
                    call.raw_tx_codes.append(None)
                if (TX_PRIME_SYNC is not None
                        and TX_PRIME_SYNC[1] <= call.samples < TX_PRIME_SYNC[2]):
                    _td, _ts, _te, _to, _tm = TX_PRIME_SYNC
                    _trn = int(call.card.dm[0x3FC2]) & 0xFFFF
                    if (TX_PRIME_SYNC_PEER_STATE_FILE
                            and call.samples - call.tx_prime_peer_read_sample
                            >= 160):
                        try:
                            _peer = Path(
                                TX_PRIME_SYNC_PEER_STATE_FILE).read_text().strip()
                            call.tx_prime_peer_state = int(_peer, 16)
                        except (OSError, ValueError):
                            pass
                        call.tx_prime_peer_read_sample = call.samples
                    if call.tx_prime_peer_state >= 0:
                        _trn = call.tx_prime_peer_state
                    _win = _tm.get(_trn)
                    if _win is not None:
                        _first, _last = _win
                        if _last is None:
                            _idx = _to + (call.samples - _ts)
                        else:
                            if _trn != call.tx_prime_hold_state:
                                call.tx_prime_hold_state = _trn
                                call.tx_prime_hold_since = call.samples
                                self.trace(
                                    f'[tx-prime-sync] sample {call.samples} '
                                    f'({call.samples / 8000:.3f}s): answerer '
                                    f'TrnProgress 0x{_trn:04x} -> hold '
                                    f'recording {_first / 8000:.3f}-'
                                    f'{_last / 8000:.3f}s')
                            _span = max(1, _last - _first)
                            _idx = _first + ((call.samples
                                              - call.tx_prime_hold_since) % _span)
                        if 0 <= _idx < len(_td):
                            produced = int(self.linear_table[_td[_idx]])
                if TX_GAP is not None and TX_GAP[2] <= call.samples < TX_GAP[3]:
                    if (call.samples - TX_GAP[2]) % (TX_GAP[0] + TX_GAP[1]) >= TX_GAP[0]:
                        produced = 0
                linear.append(produced)
                call.samples += 1
                if self.trace_retrain:
                    self._track_retrain(call)
                if (DUMP_PM and not self.dumped_pm
                        and call.card.resident in WATCH_OVERLAY
                        and self._dump_pm_ready(call)):
                    lo, hi, path = DUMP_PM_FIELDS[:3]
                    lo, hi = int(lo, 0), int(hi, 0)
                    self.dumped_pm = True
                    inner = getattr(call.card, 'card', call.card)
                    pm = getattr(inner, 'pm', None)
                    if pm is None:
                        print('[dump-pm] this backend exposes no pm[]')
                    else:
                        with open(path, 'w') as handle:
                            for address in range(lo, hi + 1):
                                handle.write(f'{address:04x} {pm[address]:06x}\n')
                        print(f'[dump-pm] wrote PM 0x{lo:04x}-0x{hi:04x} to '
                              f'{path} at sample {call.samples} '
                              f'({call.samples / 8000:.6f}s), overlay '
                              f'0x{call.card.resident:04x}')
                if (DUMP_DM and not self.dumped_dm
                        and call.card.resident in WATCH_OVERLAY
                        and self._dump_pm_ready(call, DUMP_DM_FIELDS)):
                    self.dumped_dm = True
                    lo, hi, path = DUMP_DM_FIELDS[:3]
                    lo, hi = int(lo, 0), int(hi, 0)
                    dm = getattr(call.card, 'card', call.card).dm
                    with open(path, 'w') as handle:
                        for address in range(lo, hi + 1):
                            handle.write(f'{address:04x} {dm[address]:04x}\n')
                    print(f'[dump-dm] wrote DM 0x{lo:04x}-0x{hi:04x} to '
                          f'{path} at sample {call.samples} '
                          f'({call.samples / 8000:.6f}s), overlay '
                          f'0x{call.card.resident:04x}')
                if (self.pending_watch_cpu is not None
                        and call.card.resident in WATCH_OVERLAY
                        and call.samples >= WATCH_AFTER * 8000):
                    self._arm_watches(self.pending_watch_cpu)
                    self.pending_watch_cpu = None
                    self.trace(f'[watch] armed at sample {call.samples} '
                               f'({call.samples / 8000:.6f}s), overlay '
                               f'0x{call.card.resident:04x}')
                # The same hold for the range survey. Its own arming site is
                # the bootpage-change block, which fires once and cannot wait,
                # so an overlay-gated assertion with EICON_WATCH_AFTER is armed
                # from here instead.
                if (self.assert_dm_clean and self.assert_dm_clean[2] is not None
                        and not self.assert_dm_armed and WATCH_AFTER
                        and call.card.resident == self.assert_dm_clean[2]
                        and call.samples >= WATCH_AFTER * 8000):
                    self._arm_dm_assertion(getattr(call.card, 'card',
                                                   call.card).cpu)
                if self.trace_v90d_state and call.card.resident == 0x026A:
                    dm = call.card.dm
                    # The outer machine's tone-detect test (PM 0x30a7) fires on
                    # DM(0x120A), which PM 0x0e2e sets when |mean of the six
                    # mixed samples at DM(0x0E38..0x0E3D)| exceeds the state's
                    # threshold DM(0x1FF5) -- and only when the state record
                    # has armed it with bit 1 of DM(0x1FF2).  The tested
                    # magnitude is never stored, so reconstruct it from the
                    # ring here: without it a parked state shows only that the
                    # detector did not trip, not how far short it was.
                    mean = sum((word - 0x10000 if word & 0x8000 else word)
                               for word in dm[0x0E38:0x0E3E]) // 6
                    if abs(mean) > call.v90d_detect_peak:
                        call.v90d_detect_peak = abs(mean)
                    key = (dm[0x120F], dm[0x1FF7], dm[0x204A], dm[0x2008],
                           dm[0x2004], dm[0x206D], dm[0x206E], dm[0x3FB3],
                           dm[0x3FBC], dm[0x3FBD], dm[0x32F7],
                           *(dm[index] for index in range(8)))
                    if dm[0x1FF7] >= 0x0078:
                        key += (dm[0x11E8], dm[0x11E9], dm[0x11EB],
                                dm[0x0EE6], dm[0x2055],
                                dm[0x11F5], dm[0x11F6])
                    if key != call.v90d_state_key:
                        self.trace(f'[v90d] sample {call.samples} '
                              f'({call.samples / 8000:.6f}s): '
                              f'optr={dm[0x120F]:04x} state={dm[0x1FF7]:04x} '
                              f'dwell={dm[0x1FF6]:04x} '
                              f'next={dm[0x1FF8]:04x}/{dm[0x1FF9]:04x}/'
                              f'{dm[0x1FFA]:04x}/{dm[0x1FFB]:04x} '
                              f'test={dm[0x1FFC]:04x}/{dm[0x1FFD]:04x}/'
                              f'{dm[0x1FFE]:04x}/{dm[0x1FFF]:04x} '
                              f'pre={dm[0x2000]:04x} '
                              f'iptr={dm[0x204A]:04x} istate={dm[0x2008]:04x} '
                              f'idwell={dm[0x2007]:04x} mode={dm[0x1FE9]:04x} '
                              f'iflag={dm[0x2004]:04x} source={dm[0x0AD5]:04x} '
                              f'input={dm[0x0DD7]:04x} scale={dm[0x0ACF]:04x} '
                              f'decoded={dm[0x0A56]:04x} '
                              f'result={dm[0x206D]:04x}/{dm[0x206E]:04x} '
                              f'global={dm[0x20E0]:04x} '
                              f'core8k={dm[0x3FB3]:04x} '
                              f'bulk={dm[0x3FBC]:04x}/{dm[0x3FBD]:04x} '
                              f'bulksel={dm[0x32F7]:04x} '
                              f'bulkdesc={"/".join(f"{dm[index]:04x}" for index in range(8))} '
                              f'phase={dm[0x11E8]:04x} diff={dm[0x11E9]:04x} '
                              f'dhist={dm[0x11EB]:04x} raw={dm[0x0EE6]:04x} '
                              f'bits={dm[0x2055]:04x} '
                              f'eq={dm[0x11F5]:04x}/{dm[0x11F6]:04x}'
                              f' arm={dm[0x1FF2]:04x} thresh={dm[0x1FF5]:04x} '
                              f'event={dm[0x120A]:04x} '
                              f'detect={call.v90d_detect_peak:04x} '
                              f'nco={dm[0x212E]:04x}/{dm[0x212F]:04x}')
                        call.v90d_state_key = key
                        call.v90d_detect_peak = 0
                if self.trace_v90a_state and call.card.resident == 0x026B:
                    # V90.ANA runs the same two-level machine as V90D with
                    # every base moved: outer scheduler PM 0x337b, record
                    # pointer DM(0x120E), and a record whose fields sit at the
                    # same offsets from its state word DM(0x20F9) as V90D's do
                    # from DM(0x1FF7) -- which is how the threshold lands on
                    # DM(0x20F7), the word the detector at PM 0x0d01 actually
                    # compares against. Its tone flag is DM(0x10F3).
                    dm = call.card.dm
                    key = (dm[0x120E], dm[0x20F9], dm[0x2127], dm[0x20FE],
                           dm[0x20FF], dm[0x20FA], dm[0x20FB], dm[0x2104],
                           dm[0x2105], dm[0x2106], dm[0x2107],
                           dm[0x2108], dm[0x2109], dm[0x210A], dm[0x210B],
                           dm[0x210C], dm[0x210D], dm[0x2551])
                    if key != call.v90a_state_key:
                        self.trace(f'[v90a] sample {call.samples} '
                              f'({call.samples / 8000:.6f}s): '
                              f'optr={dm[0x120E]:04x} state={dm[0x20F9]:04x} '
                              f'dwell={dm[0x20F8]:04x} '
                              f'next={dm[0x20FA]:04x}/{dm[0x20FB]:04x}/'
                              f'{dm[0x20FC]:04x}/{dm[0x20FD]:04x} '
                              f'test={dm[0x20FE]:04x}/{dm[0x20FF]:04x}/'
                              f'{dm[0x2100]:04x}/{dm[0x2101]:04x} '
                              f'iptr={dm[0x2127]:04x} '
                              f'istate={dm[0x2104]:04x} '
                              f'idwell={dm[0x2103]:04x} '
                              f'inext={dm[0x2105]:04x}/{dm[0x2106]:04x}/'
                              f'{dm[0x2107]:04x}/{dm[0x2108]:04x} '
                              f'itest={dm[0x2109]:04x}/{dm[0x210A]:04x}/'
                              f'{dm[0x210B]:04x}/{dm[0x210C]:04x} '
                              f'ipre={dm[0x210D]:04x} '
                              f'reversal={dm[0x2551]:04x} '
                              f'result={dm[0x103E]:04x}/{dm[0x103F]:04x} '
                              f'arm={dm[0x20F4]:04x} thresh={dm[0x20F7]:04x} '
                              f'event={dm[0x10F3]:04x} '
                              # The whole record as the unpacker at PM 0x33dd
                              # leaves it: base DM(0x20E9) through the last
                              # test slot. Reading named fields one at a time
                              # was how the meaning of a state got guessed at;
                              # the record is small enough to print entire.
                              f'record={"".join(f"{dm[i]:04x} " for i in range(0x20E9, 0x2103))}'
                              f'handlers={"".join(f"{dm[i]:04x} " for i in range(0x2169, 0x2172))}')
                        call.v90a_state_key = key
            call.pump_seconds += time.monotonic() - tick_start
            if profile is not None:
                profile.mark('sample_pump')
            switches = call.card.switches[call.logged_overlay_switches:]
            for sample, page, wanted in switches:
                overlay = call.card.overlays.get(wanted)
                overlay_name = overlay[1].split(' Version')[0] if overlay else '?'
                forced = ' [FORCED post-V.8 fallback]' if sample in call.card.forced_info_samples else ''
                print(f'[adsp] sample {sample} ({sample / 8000:.3f}s): '
                      f'overlay request page {page} {PAGE_NAMES.get(page, "?")} '
                      f'-> 0x{wanted:04x} {overlay_name} served{forced}')
            call.logged_overlay_switches = len(call.card.switches)
            injections = getattr(call.card, 'l1l2_forced_samples', [])
            for sample in injections[call.logged_l1l2_injections:]:
                print(f'[adsp] sample {sample} ({sample / 8000:.3f}s): '
                      'confirmed 2400-Hz Tone A; injected INFO post-L2 event 1')
            call.logged_l1l2_injections = len(injections)
            trn_progress = call.card.dm[0x3FC2]
            rstatus_ch = call.card.dm[0x3FC0]
            rstatus = call.card.dm[0x3FC1]
            scratch = status_block_is_scratch(call.card.dm)
            if scratch != call.status_block_scratch:
                call.status_block_scratch = scratch
                if scratch:
                    print(f'[adsp] sample {call.samples} '
                          f'({call.samples / 8000:.3f}s): the status block '
                          f'DM(0x3fb0..0x3fca) has been taken over as scratch '
                          f'by the bit-reversal copy at PM 0x3b25 '
                          f'(TrnProgress reads 0x{trn_progress:04x}); page, '
                          f'state and Rstatus reporting suspended -- Session 136')
                else:
                    print(f'[adsp] sample {call.samples} '
                          f'({call.samples / 8000:.3f}s): status block is the '
                          f'state machine\'s again; reporting resumed')
            # Nothing is recorded while the block is scratch, so when the state
            # machine takes it back the next report is a transition from the
            # last value it actually published.
            # Rstatus validity/core bits are supervisory chatter and can
            # toggle every 20 ms without a modem-state transition.  Logging
            # those changes from the media thread turns diagnostics into a
            # real-time workload, so report only TrnProgress transitions.
            status_changed = trn_progress != call.trn_progress
            if not scratch and status_changed:
                # A V.90 attempt can enter DIL/phase 4 and then fall back to
                # phase 3 when the peer retrains.  The coupled bridge has
                # already been armed by that point, so the normal one-time
                # gate reset is not enough: discard the failed attempt's
                # classifier history before feeding the retry.
                phase3_retry = (call.trn_progress >= 0x0060
                                and trn_progress < 0x0060)
                phase3_resync = (call.trn_progress >= 0x0028
                                 and trn_progress <= 0x0022)
                if (getattr(call, 'reactive_engine_armed', False)
                        and (phase3_retry or phase3_resync)
                        and hasattr(call.reactive_engine, 'reset')):
                    call.reactive_engine.reset()
                    print('[reactive-engine] reset for V.90 phase-3 retry',
                          flush=True)
                info_rx = ''
                # Rstatus_ch bits D and B are the ADDSP guide's SPEEDTX and
                # SPEED: "the transmitter/receiver speed is available in the
                # DATASTATETX/DATASTATE read database location", read database
                # 0x81 and 0x82, which is DM(0x3F61)/DM(0x3F62) at the 0x3EE0
                # read-database base. They are validity flags, so print the two
                # words exactly when the card says they mean something.
                if rstatus_ch & 0x2800:
                    info_rx += (f'; DATASTATEspeedTx=0x{call.card.dm[0x3F61]:04x}'
                                f' DATASTATESpeed=0x{call.card.dm[0x3F62]:04x}')
                if call.card.dm[0x3FB0] == 7:
                    info_rx = (f'; INFO_RX event=0x{call.card.dm[0x0685]:04x} '
                               f'complete=0x{call.card.dm[0x0686]:04x} '
                               f'parser=0x{call.card.dm[0x16BD]:04x}')
                print(f'[adsp] sample {call.samples} ({call.samples / 8000:.3f}s): '
                      f'TrnProgress 0x{call.trn_progress & 0xffff:04x} -> '
                      f'0x{trn_progress:04x}; Rstatus_ch=0x{rstatus_ch:04x}'
                      f'[{flag_names(rstatus_ch, RSTATUS_CH_BITS)}] '
                      f'Rstatus=0x{rstatus:04x}'
                      f'[{flag_names(rstatus, RSTATUS_BITS)}]{info_rx}')
                if PUBLISH_TRN_STATE_FILE:
                    try:
                        Path(PUBLISH_TRN_STATE_FILE).write_text(
                            f'{trn_progress & 0xffff:04x}\n')
                    except OSError:
                        pass
                call.trn_progress = trn_progress
                call.rstatus_ch = rstatus_ch
                call.rstatus = rstatus
                # Session 87: three read-database words settle during DIL,
                # which is where the call is decided. They looked predictive
                # over nine archived captures -- DM(0x3f8b) was 1 for every
                # call that completed and 0 for every call that stalled at
                # 0x00b3 -- and the very next live call had it clear and
                # reached 0x00d0 anyway. So this is not a predictor; it is
                # instrumentation for the phase where the outcome is set, and
                # none of these words appears anywhere else in this log.
                if trn_progress >= 0x007a and not call.dil_reported:
                    call.dil_reported = True
                    dm = call.card.dm
                    # DM(0x3f87) is RTDelay, in 10 ms units, and was printed
                    # here as a DIL count for 120 sessions (207). It reads
                    # 6..0x1d over the archived captures -- 60-290 ms, varying
                    # run to run on one rig -- which is the round trip this
                    # SIP/ATA/two-wire path actually has, and the V.8
                    # classifier is already known to be delay-sensitive (§3).
                    # The echo and probe words are here because the DIL region
                    # is where they would be used and where they are zero.
                    print(f'[dil] sample {call.samples} '
                          f'({call.samples / 8000:.3f}s): '
                          f'flag DM(0x3f8b)=0x{dm[0x3F8B]:04x} '
                          f'measure DM(0x3f8e)=0x{dm[0x3F8E]:04x} '
                          f'RTDelay=0x{dm[0x3F87]:04x} '
                          f'({dm[0x3F87] * 10} ms) '
                          f'EcLevel=0x{dm[0x3F79]:04x} '
                          f'NearEcLevel=0x{dm[0x3F7A]:04x} '
                          f'FarEcLevel=0x{dm[0x3F7B]:04x} '
                          f'FarEchoPhaseRoll=0x{dm[0x3F7C]:04x} '
                          f'SNRPROB=0x{dm[0x3F85]:04x} '
                          f'Signalquality=0x{dm[0x3F86]:04x} '
                          f'Maxtimer=0x{dm[0x3F0C]:04x} '
                          f'Mintimer=0x{dm[0x3F0D]:04x} '
                          f'MAXTXSPEED=0x{dm[0x3F5C]:04x}/'
                          f'{dm[0x3F5D]:04x} '
                          f'MAXRXSPEED=0x{dm[0x3F5E]:04x}/'
                          f'{dm[0x3F5F]:04x}')
            di_control = call.card.dm[0x3FAD]
            baud_info = call.card.dm[0x3FBB]
            info_mode = call.card.dm[0x3F94]
            info_variant = call.card.dm[0x16B6]
            di_changed = di_control != call.di_control
            # PRBS mode services bit F at the DSP datagram rate. The complete
            # value remains in the binary/CSV capture; avoid synchronous log
            # I/O twice per request on the real-time media thread.
            # Masked, not compared for equality: the tick can coalesce two
            # datagrams, and then bit F has changed *and* something else has,
            # which an == 0x8000 test reads as a real event. That is where 1,779
            # of the [tx_request] lines in one live call came from. The claim
            # being made is "nothing but bit F moved", so say that.
            tx_request_only = ((self.tx_prbs or self.tx_v42)
                               and call.di_control >= 0 and
                               (di_control ^ call.di_control) & ~0x8000 == 0)
            # DM(0x16B6) is the INFO variant while the modems are still
            # negotiating. Once the data pump reaches synchronous data state
            # the word is scratch and changes constantly, which made this line
            # a per-tick trace exactly as tx_request_only was written to
            # prevent for DI_control: 17,926 of one live PPP call's 18,431
            # [adsp] lines were printed from the real-time media thread after
            # BaudInfo and INFO_mode had stopped moving, in a run that reported
            # itself host-bound for its whole length.
            data_state = bool(getattr(call.card,
                                      'negotiated_downstream_bps', None))
            if ((di_changed and not tx_request_only) or
                    baud_info != call.baud_info or
                    info_mode != call.info_mode_selector or
                    (info_variant != call.info_variant and not data_state)):
                # Through the cap rather than print(): this site is on the
                # media thread, is driven by DM words the firmware owns, and
                # has now run away twice for two different reasons. The cap is
                # the standing guard against the third, and names itself in the
                # exit summary instead of being found by reading a 19 MB log.
                emit(f'[adsp] sample {call.samples} '
                     f'({call.samples / 8000:.3f}s): '
                     f'DI_control=0x{di_control:04x}'
                     f'[{flag_names(di_control, DI_CONTROL_BITS)}] '
                     f'BaudInfo=0x{baud_info:04x} INFO_mode=0x{info_mode:04x} '
                     f'INFO_variant=0x{info_variant:04x}')
            call.baud_info = baud_info
            call.info_mode_selector = info_mode
            call.info_variant = info_variant
            call.di_control = di_control
            bootpage = call.card.dm[0x3FB0]
            if bootpage != call.bootpage and not scratch:
                old = (f'{call.bootpage} {PAGE_NAMES.get(call.bootpage, "?")}'
                       if call.bootpage >= 0 else '-')
                overlay = call.card.overlays.get(call.card.resident)
                overlay_name = overlay[1].split(' Version')[0] if overlay else '?'
                if bootpage in PAGE_NAMES:
                    print(f'[adsp] sample {call.samples} ({call.samples / 8000:.3f}s): '
                          f'bootpage {old} -> {bootpage} '
                          f'{PAGE_NAMES[bootpage]}, overlay=0x{call.card.resident:04x} '
                          f'{overlay_name}')
                else:
                    signed = bootpage - 0x10000 if bootpage & 0x8000 else bootpage
                    print(f'[adsp] sample {call.samples} ({call.samples / 8000:.3f}s): '
                          f'shared boot word {old} -> 0x{bootpage:04x} ({signed}); '
                          'no valid overlay page')
                call.bootpage = bootpage
            if (self.assert_dm_clean and self.assert_dm_clean[2] is not None
                    and not self.assert_dm_armed and not WATCH_AFTER
                    and getattr(call.card, 'resident', 0)
                    == self.assert_dm_clean[2]):
                self._arm_dm_assertion(getattr(call.card, 'card',
                                               call.card).cpu)
            if (self.pc_histogram_from is not None
                    and not self.pc_histogram_started
                    and getattr(call.card, 'resident', 0) == self.pc_histogram_from):
                from eicon_mips_shim import ADSP as _ADSP
                _ADSP.adsp2181_coverage_clear(
                    getattr(call.card, 'card', call.card).cpu)
                self.pc_histogram_started = True
                print(f'[pc-histogram] cleared at sample {call.samples} '
                      f'({call.samples / 8000:.3f}s), overlay '
                      f'0x{self.pc_histogram_from:04x} resident')
            if call.reactive_engine is not None:
                if len(reactive_rx_codes) != SAMPLES_PER_PACKET:
                    raise RuntimeError('reactive engine input frame is incomplete')
                reactive_active = (
                    (not REACTIVE_ENGINE_AFTER_OVERLAY
                     and not REACTIVE_ENGINE_AFTER_STATE)
                    or (REACTIVE_ENGINE_AFTER_OVERLAY
                        and getattr(call.card, 'resident', 0) in
                        REACTIVE_ENGINE_AFTER_OVERLAY)
                    or (REACTIVE_ENGINE_AFTER_STATE
                        and call.card.dm[0x3fc2] >=
                        min(REACTIVE_ENGINE_AFTER_STATE)))
                if (REACTIVE_ENGINE_LATCH_ACTIVE
                        and getattr(call, 'reactive_engine_armed', False)):
                    reactive_active = True
                if (reactive_active
                        and REACTIVE_ENGINE_UNTIL_STATE is not None
                        and call.card.dm[0x3fc2] >=
                        REACTIVE_ENGINE_UNTIL_STATE):
                    reactive_active = False
                if (reactive_active
                        and not getattr(call, 'reactive_engine_armed', False)
                        and hasattr(call.reactive_engine, 'reset')):
                    call.reactive_engine.reset()
                    print('[reactive-engine] synchronized Phase-3 reset',
                          flush=True)
                # A gated bridge is intentionally dormant before the local
                # V.90 overlay/state.  Do not run the sibling engine merely
                # to discard its output: its frame-level decoder can cost
                # hundreds of milliseconds on the host and starve the Eicon
                # V.8 clock before the gate is ever reached.  Once armed,
                # exchange one frame for each live media tick as before.
                reactive_tx = None
                if reactive_active or REACTIVE_ENGINE_CLOCK_BEFORE_ACTIVE:
                    reactive_tx = call.reactive_engine.exchange(
                        bytes(reactive_rx_codes))
                if reactive_active:
                    # The sibling V.90A bridge may carry V.42 bits in the
                    # low PCMU codeword bits.  Keep those exact codewords for
                    # the RTP payload; decoding them for the Eicon card is
                    # still required, but a linear PCM round-trip can change
                    # the embedded sideband and corrupt a sustained LAPM
                    # stream even when ordinary modem audio sounds unchanged.
                    call.raw_tx_codes = list(reactive_tx)
                    linear = [self.linear_table[code] for code in reactive_tx]
                    if REACTIVE_ENGINE_TX_GAIN != 1.0:
                        linear = [max(-32768, min(32767, int(round(
                            sample * REACTIVE_ENGINE_TX_GAIN))))
                                  for sample in linear]
                        if not getattr(call, 'reactive_gain_logged', False):
                            print(f'[reactive-engine] TX gain '
                                  f'{REACTIVE_ENGINE_TX_GAIN:g}', flush=True)
                            call.reactive_gain_logged = True
                elif getattr(call, 'reactive_engine_armed', False):
                    call.reactive_engine_armed = False
                    if REACTIVE_ENGINE_UNTIL_STATE is not None:
                        print('[reactive-engine] state upper bound reached; '
                              'continuing native Eicon RTP', flush=True)
                    else:
                        print('[reactive-engine] inactive before V.90 overlay; '
                              'continuing native Eicon RTP', flush=True)
                if reactive_active and not getattr(call, 'reactive_engine_armed', False):
                    call.reactive_engine_armed = True
                    if REACTIVE_ENGINE_AFTER_STATE:
                        print(f'[reactive-engine] active at TrnProgress '
                              f'0x{call.card.dm[0x3fc2]:04x}', flush=True)
                    else:
                        print(f'[reactive-engine] active at overlay '
                              f'0x{call.card.resident:04x}', flush=True)
            if self.pc_histogram_state is not None:
                self._pc_state_track(call)
            call.rx_last_codes = received_codes
            if profile is not None:
                profile.mark('status_reactive')
            if self.capture:
                # Timed separately because it is the one part of a quantum
                # that is pure diagnostics: about 1,450 individual DM reads
                # and 2.9 kB of writes per tick, which is 130 MB of .bin and
                # .csv over a five-minute run. If the headroom is not there,
                # this is the first thing to ask about.
                diag_start = time.monotonic()
                self.capture.write_diag(call.samples, call.card)
                call.diag_seconds += time.monotonic() - diag_start
            if profile is not None:
                profile.mark('diagnostics')
            send_start = time.monotonic()
            self._queue_rtp(call, linear)
            call.send_seconds += time.monotonic() - send_start
            if profile is not None:
                profile.mark('tx_encode_enqueue')
            link_start = time.monotonic()
            # Once per 20 ms quantum, not per sample: a terminal does not
            # need 8 kHz service, and the LAPM window is what actually paces
            # it. This must not be gated on the PTY alone -- PPP claims the
            # same V.42 link and excludes --v42-pty, so a --ppp call had its
            # link serviced by nobody: the peer sent LCP, LAPM acked it, and
            # the bytes sat in rx_data for the whole call.
            if self.pty is not None:
                self.at_watch(call)
            if self.services_link:
                self.pump_pty()
            call.link_seconds += time.monotonic() - link_start
            if profile is not None:
                profile.mark('link')
            call.next_tick += TICK_SECONDS
            served += 1
            elapsed = time.monotonic() - tick_start
            call.worst_tick = max(call.worst_tick, elapsed)
            # What a quantum costs is the whole pacing story and nothing was
            # measuring it: `worst` and a count over budget cannot tell a rig
            # with 15 ms of headroom from one with 3 ms, and it was 3. A
            # quantum is 20 ms of media, so the mean is how much of real time
            # this rig spends to produce real time, and 20 ms minus it is all
            # there is to repay a stall with. The buckets are 2 ms wide and
            # cover 0..40 ms, which is where every observed tick lands.
            if call.media_trace is not None:
                call.media_trace.record('producer_end', call)
            call.tick_seconds += elapsed
            call.tick_count += 1
            call.tick_histogram[min(len(call.tick_histogram) - 1,
                                    int(elapsed * 500))] += 1
            if elapsed > self.tick_budget:
                call.over_budget_ticks += 1
            if profile is not None:
                profile.end(call)
            self.report_media(call)
            self.receive_health(call)
            # Opt-in qualification only: pause this producer/RX-dispatch
            # thread after publishing real output, never the wire sender.
            producer_pause = getattr(self, 'qualification_producer_pause', None)
            if producer_pause is not None:
                producer_pause.after_publish(call)
            now = time.monotonic()

    def build_card(self):
        """Boot an emulated card for one call, whichever way it was set up.

        The signalling role is always 'answer' -- the card is driven through
        its incoming-call path in both directions. Which side of the *modem*
        handshake this instance takes is `--modem-role`, published in
        GEN_SETUP1, and is the only thing that has to differ between the two
        ends of a loopback.
        """
        if self.preboot_card is not None:
            card = self.preboot_card
            self.preboot_card = None
            print('[preboot] taking the card booted at startup')
            return card
        if self.bri_kernel_dispatch:
            from eicon_bri_caller_replay import BriKernelModem
            card = BriKernelModem(self.modem_role, self.law)
            print('[media] BRI 117-926 kernel: duplex SPORT1, four words '
                  'per 8 kHz bearer sample')
        elif self.native_mips:
            if self.native_card is None and dsp_drive.FIRMWARE_SET == 'analog109':
                from analog_mips_modem import create_analog_mips_modem
                self.native_card = create_analog_mips_modem(
                    self.mips_image, self.law, self.mips_interval,
                    self.modem_role)
            elif self.native_card is None:
                from eicon_mips_shim import create_native_mips_modem
                self.native_card = create_native_mips_modem(
                    self.mips_kernel, self.mips_tikrnl, self.law,
                    self.mips_image, self.mips_combifile,
                    force_info_after_v8=self.force_info_after_v8,
                    tx_prbs=self.tx_prbs, tx_v42=self.tx_v42,
                    tx_v42bis=self.tx_v42bis,
                    tx_v44=self.tx_v44,
                    prime_v90d_bulk_cursor=self.prime_v90d_bulk_cursor,
                    native_bearer_activation=self.native_bearer_activation,
                    mips_interval=self.mips_interval,
                    originate_line_ready=self.originate_line_ready,
                    originate_v8=self.originate_v8,
                    modem_role=self.modem_role)
            card = self.native_card
            self.native_card = None
            print('[native-mips] firmware entry and bearer attachment '
                  'complete')
        elif self.kernel_dispatch and dsp_drive.FIRMWARE_SET == 'analog109':
            # The Analog card has no SPORT0 at all -- kernel 0x000d leaves
            # both its vectors as RTI -- so its kernel-driven path is a
            # separate backend on SPORT1, not a mode of the PRI one.
            from analog_kernel_dispatch import AnalogKernelModem
            card = AnalogKernelModem(modem_role=self.modem_role, law=self.law,
                                     codec_rate=self.analog_codec_rate,
                                     record_sport_history=getattr(self, 'analog_sport_history', False))
            print('[media] physical DSP line boundary: SPORT1 signed-linear '
                  'codec/DAA, dispatched by the Analog kernel')
        elif self.kernel_dispatch:
            from dial_kernel_dispatch import LiveKernelModem
            card = LiveKernelModem(
                init_info_detector_at_24=self.init_info_detector_at_24,
                info_actions=self.info_actions)
        else:
            card = Card(force_info_after_v8=self.force_info_after_v8)
            boundary = ("SPORT1 signed-linear codec/DAA"
                        if card.firmware_set == "analog109"
                        else "T1/E1 8-bit companded timeslot")
            print(f"[media] physical DSP line boundary: {boundary}")
        card.boot()
        # Where the role can be selected here it is, and where it cannot the
        # backend took it at construction. Plain Card writes GEN_SETUP1
        # directly (dial_tikrnl_drive.py:402); NativeMipsModem publishes it in
        # the answer WDB and LiveKernelModem only answers.
        if self.bri_kernel_dispatch:
            card.configure_modem(self.modem_role, self.law)
        elif getattr(card, 'firmware_set', None) == 'analog109' and self.kernel_dispatch:
            # The Analog kernel-dispatch backend does take a role: its dial
            # page asks for V.8 by itself in either direction, so there is
            # nothing to stand in for and no reason to force answer mode.
            card.configure_modem(self.modem_role, self.law)
        elif self.native_mips or self.kernel_dispatch:
            # The Analog native-MIPS tower has a real originating DIAL path;
            # forcing it through the generic answer setup leaves V.8 parked
            # at the initial detector state.  PRI native-MIPS still owns its
            # role inside the shim, so preserve the historical answer setup
            # for that backend.
            native_role = (self.modem_role
                           if getattr(card, 'firmware_set', None) == 'analog109'
                           else 'answer')
            card.configure_modem(native_role, self.law)
        else:
            card.configure_modem(self.modem_role, self.law)
            # The direct backend has no AT dial script/MIPS supervisor to turn
            # an originated call's training-start into the page-6 request.
            # Mirror the native backend's opt-in originate policy so a paired
            # direct loopback can actually put one ANA/F34 endpoint in each
            # V.8 role instead of leaving the caller on V22FC page 12.
            originate_v8 = (self.originate_v8 if self.originate_v8 is not None
                            else os.getenv('EICON_ORIGINATE_V8', '1') != '0')
            if self.modem_role == 'calling' and originate_v8:
                if 0x025F not in card.overlays:
                    raise RuntimeError('direct caller has no V.8 overlay')
                # The Analog dial page asks for V.8 by itself, two frames in,
                # now that both halves of the frame are served -- so leave it
                # alone. Loading the page here instead would put it over a DIAL
                # that had never run, and V.8's entry stub saves the action
                # vector it displaces and chains to it at PM 0x2016: that
                # vector is DIAL's PM 0x17C4, the routine that publishes
                # shellinptr and the transmit slot. Pre-loaded, the page comes
                # up with no sample pointers and hears nothing.
                #
                # The PRI dial page does not ask: its calling branch waits on
                # DM(0x0554), the supervisory tone-detector result a PRI
                # product never arms (Sessions 95-96), which only the native
                # backend pins. It still needs the stand-in.
                if card.firmware_set == 'analog109':
                    print('[adsp] direct originate policy: the Analog dial '
                          'page requests V.8 itself; nothing to stand in for')
                elif (delay := os.getenv('EICON_ORIGINATE_V8_AFTER')):
                    card.originate_v8_at = int(delay)
                    print(f'[adsp] direct originate policy asks for bootpage 6 '
                          f'(V.8) at frame {delay}, after DIAL '
                          f'(EICON_ORIGINATE_V8_AFTER)')
                else:
                    card.dm[0x3FB0] = 6
                    description = card.download_overlay(0x025F)
                    card.switches.append((0, 6, 0x025F))
                    print(f'[adsp] direct originate policy loaded {description}')
        # LiveKernelModem wraps a Card; both expose the same emulator.
        for address, value in self.db_words.items():
            getattr(card, 'card', card).dm[address] = value
        cpu = getattr(card, 'card', card).cpu
        # EICON_WATCH_OVERLAY existed only in the native tower, so on this
        # backend every watch armed here spent its budget from the first frame
        # of the call -- on V.8 and INFO, whatever page the question was about.
        # A budget of six on a per-frame address is gone in six frames, and the
        # log then reads as evidence about a page that had not loaded yet. Hold
        # the arming until one of the named overlays is resident.
        if WATCH_OVERLAY:
            self.pending_watch_cpu = cpu
            print(f'[watch] holding watches until overlay '
                  + ','.join(f'0x{o:04x}' for o in WATCH_OVERLAY)
                  + ' is resident (EICON_WATCH_OVERLAY)'
                  + (f' and the call has run {WATCH_AFTER}s '
                     '(EICON_WATCH_AFTER)' if WATCH_AFTER else ''))
        else:
            self._arm_watches(cpu)
        if self.assert_dm_clean and self.assert_dm_clean[2] is None:
            self._arm_dm_assertion(cpu)
        return card

    def _arm_watches(self, cpu) -> None:
        for address, limit in self.watch_exec:
            ADSP.adsp2181_watch_exec_limited(cpu, address, limit)
        for address, limit in self.watch_dm:
            ADSP.adsp2181_watch_dm_limited(cpu, address, limit)
        for address, limit in self.watch_dm_writes:
            ADSP.adsp2181_watch_dm_writes(cpu, address, limit)

    @staticmethod
    def attach_line_to_card(card):
        """Give an Analog card its DAA boundary, and return the line.

        Split out of `attach_physical_line` because the *originating* path
        needs the line before there is a `Call` to hang it on: the build-109
        MIPS tower answers `CALL_REQ` out of `line_in_service()`, which is
        `analog_line is not None and line_voltage >= 18`, and `begin_dial()`
        runs at the INVITE while the line was attached only at the 200 OK.
        The rejection read `no exchange battery` on a rig whose next log line
        is `battery=48.0 V` -- it was ordering, not the line.
        """
        if getattr(card, 'firmware_set', None) != 'analog109':
            return None
        from analog_line import AnalogLineInterface
        line = AnalogLineInterface.from_environment()
        if hasattr(card, 'attach_analog_line'):
            card.attach_analog_line(line)
        print(f'[analog-line] {line.describe()}')
        return line

    def attach_physical_line(self, call: Call) -> None:
        """Attach the direct Analog stack to its codec/DAA boundary."""
        # An originating call already has one; re-attaching would hand the
        # card a second DAA with its own hook state half way through the call.
        if self.pending_analog_line is not None:
            call.analog_line = self.pending_analog_line
            self.pending_analog_line = None
            return
        call.analog_line = self.attach_line_to_card(call.card)

    def preboot(self) -> None:
        """Boot the card ahead of the call that will use it.

        Nothing clocks it here: the ADSP only advances on the sample clock, so
        a card sitting prebooted is in exactly the state the answer path would
        have built anyway, and the emulated timeline is unchanged. What moves
        is where the wall-clock cost lands -- ahead of the call rather than
        between the INVITE and the first media tick.
        """
        if not self.preboot_enabled or self.preboot_card is not None:
            return
        start = time.monotonic()
        print('[preboot] booting a card before the call arrives')
        try:
            self.preboot_card = self.build_card()
        except Exception:
            # A card that will not boot is a fault to report, not a reason to
            # stop listening: the answer path will try again and fail there,
            # where the existing handling already covers it.
            traceback.print_exc()
            print('[preboot] boot failed; the next call will boot its own')
            self.preboot_card = None
            return
        print(f'[preboot] card ready in {time.monotonic() - start:.1f}s')

    def _arm_dm_assertion(self, cpu) -> None:
        """Write-watch every word of the asserted range, one write each.

        One write per address is enough to fail the assertion and name the
        writer; more would only repeat it.  Arming is deferred to a page's
        residency when a page is named, because low DM is legitimately cleared
        once per call by PM 0x3738 -- an unconditional assertion spends its
        whole budget on that memset and never sees the write that matters,
        which is exactly the way the Session 114k-l verification passed.
        """
        lo, hi = self.assert_dm_clean[0], self.assert_dm_clean[1]
        budget = self.assert_dm_clean[3]
        for address in range(lo, hi + 1):
            ADSP.adsp2181_watch_dm_writes(cpu, address, budget)
        self.assert_dm_armed = True
        print(f'[assert-dm-clean] armed on DM 0x{lo:04x}..0x{hi:04x} '
              f'({hi - lo + 1} words, {budget} write(s) logged per address); '
              f'any [WATCH] dm w line is a failure')

    def _pc_state_track(self, call) -> None:
        """Clear on entry to the gated TrnProgress, read out on exit.

        The core counts every instruction fetch and cannot be paused, so a
        state's share is taken as a difference: clear when the state is
        entered and read the counters when it is left.

        The gate is polled once per media quantum, so each edge is accurate to
        20 ms and not better. The clear happens on the first quantum in which
        the state is seen, which discards that quantum -- part of which ran
        under the previous state -- and the read-out happens on the first
        quantum in which it is no longer seen, which includes one quantum of
        the next state. Both errors are one quantum per visit against states
        that last seconds, and the bias is deliberately toward discarding
        rather than admitting: a PC that genuinely runs in this state recurs
        in the remaining quanta, whereas one admitted from a neighbouring
        state is indistinguishable from a real result.

        Reading every counter costs 0x4000 calls, which is why it happens on
        exit and not on every quantum.
        """
        card = getattr(call.card, 'card', call.card)
        self.pc_state_last_sample = call.samples
        trn = card.dm[0x3FC2]
        if trn == self.pc_histogram_state:
            if not self.pc_state_active:
                from eicon_mips_shim import ADSP as _ADSP
                _ADSP.adsp2181_coverage_clear(card.cpu)
                self.pc_state_active = True
                self.pc_state_visits += 1
                self.pc_state_entry = call.samples
                print(f'[pc-histogram] entered TrnProgress '
                      f'0x{self.pc_histogram_state:04x} at sample '
                      f'{call.samples} ({call.samples / 8000:.3f}s), '
                      f'visit {self.pc_state_visits}; counters cleared')
        elif self.pc_state_active:
            self._pc_state_collect(call.card, call.samples)

    def _pc_state_collect(self, card, samples: int) -> None:
        """Fold the visit that is ending into the running totals."""
        from eicon_mips_shim import ADSP as _ADSP
        cpu = getattr(card, 'card', card).cpu
        for pc in range(0x4000):
            count = _ADSP.adsp2181_coverage_count(cpu, pc)
            if count:
                self.pc_state_totals[pc] = self.pc_state_totals.get(pc, 0) + count
        held = samples - self.pc_state_entry
        self.pc_state_samples += held
        self.pc_state_active = False
        print(f'[pc-histogram] left TrnProgress 0x{self.pc_histogram_state:04x} '
              f'at sample {samples} ({samples / 8000:.3f}s) after {held} samples '
              f'({held / 8000:.3f}s); {len(self.pc_state_totals)} PCs so far')

    def _dump_pc_histogram(self, card) -> None:
        """Write per-PC execution counts for the call.

        The core already keeps this: `coverage[0x4000]` is incremented on every
        instruction fetch, per CPU, and is exported as
        `adsp2181_coverage_count()`.  Nothing needed enabling -- what was
        missing was a dump, and its absence is why Sessions 114m-114s measured
        execution rates by watching one address per call and comparing across
        runs.  A histogram costs no log volume and answers "what ran while the
        samples stopped" in a single call.

        Opcodes are read back at dump time, so for PM at or above 0x2000 they
        are the *resident* page's instructions.  The resident overlay is
        printed with the header for that reason.
        """
        if not self.pc_histogram or card is None:
            return
        from eicon_mips_shim import ADSP as _ADSP
        cpu = getattr(card, 'card', card).cpu
        if self.pc_histogram_state is not None:
            # A call that ends inside the gated state still has that visit in
            # the counters; fold it in rather than discarding it.
            if self.pc_state_active:
                self._pc_state_collect(card, self.pc_state_last_sample)
            counts = self.pc_state_totals
        else:
            counts = {pc: _ADSP.adsp2181_coverage_count(cpu, pc)
                      for pc in range(0x4000)}
        rows = [(pc, _ADSP.adsp2181_read_pm(cpu, pc) & 0xFFFFFF, count)
                for pc, count in sorted(counts.items()) if count]
        try:
            from adsp2181_dis import disas
        except Exception:                                   # pragma: no cover
            disas = lambda op: ''                            # noqa: E731
        resident = getattr(card, 'resident', 0)
        self.pc_histogram.parent.mkdir(parents=True, exist_ok=True)
        with self.pc_histogram.open('w') as out:
            out.write(f'# resident=0x{resident:04x} '
                      f'cleared_at_overlay='
                      f'{"none" if self.pc_histogram_from is None else hex(self.pc_histogram_from)}\n')
            if self.pc_histogram_state is not None:
                out.write(f'# gated_on_trnprogress='
                          f'0x{self.pc_histogram_state:04x} '
                          f'visits={self.pc_state_visits} '
                          f'samples={self.pc_state_samples} '
                          f'({self.pc_state_samples / 8000:.3f}s)\n')
            out.write('pc\topcode\texecutions\tdisassembly\n')
            for pc, op, count in rows:
                out.write(f'{pc:04x}\t{op:06x}\t{count}\t{disas(op)}\n')
        total = sum(count for _, _, count in rows)
        scope = (f'TrnProgress 0x{self.pc_histogram_state:04x} only, '
                 f'{self.pc_state_visits} visit(s), '
                 f'{self.pc_state_samples / 8000:.3f}s'
                 if self.pc_histogram_state is not None
                 else f'resident=0x{resident:04x}')
        print(f'[pc-histogram] {len(rows)} PCs executed, {total} instructions, '
              f'{scope}; wrote {self.pc_histogram}')
        for pc, op, count in sorted(rows, key=lambda r: -r[2])[:20]:
            share = 100.0 * count / total if total else 0.0
            print(f'  {pc:04x}  {count:12d}  {share:5.1f}%  {disas(op)}')

    def _complete_answer(self) -> None:
        """Finish a ringing incoming call: build the card and send 200 OK.

        Called either when the ring cadence expires (S0 auto-answer) or when
        ATA is typed on the terminal. The INVITE was already provisionally
        answered with 180 Ringing; this sends the final 200 OK with SDP and
        establishes the call.
        """
        inv = self.pending_invite
        if inv is None:
            return
        self.pending_invite = None
        headers = inv['headers']
        peer = inv['peer']
        media = inv['media']
        call_id = inv['call_id']
        if self.at is not None and self.at.isdn_options() is not None:
            self.response(488, 'Not Acceptable Here', headers, peer)
            if self.pty is not None:
                self.pty.write_terminal(self.at.no_carrier())
            return
        card = self.build_card()
        self.call = Call(peer, media, call_id,
                         f'{random.randrange(2**32):08x}', card)
        self._attach_reactive_engine(self.call)
        self.attach_physical_line(self.call)
        local_ip = local_address_for(peer, self.bind, self.advertised)
        # Captured at answer, because this is the last point the INVITE's
        # headers are in hand and a BYE at shutdown needs them.
        self.call.remote_from = headers.get('from', '').strip()
        self.call.local_to = headers.get('to', '').strip()
        self.call.target = contact_uri(headers.get('contact', ''),
                                       f'sip:{peer[0]}:{peer[1]}')
        sdp = self.local_sdp(local_ip)
        self.response(200, 'OK', headers, peer, sdp,
                      [f'Contact: <sip:eicon@{local_ip}:{self.sip_port}>',
                       'Content-Type: application/sdp'], self.call.local_tag)
        print(f'[call] answering {peer[0]}:{peer[1]}, RTP -> '
              f'{media[0]}:{media[1]}, {self.codec_name}/8000')

    def local_sdp(self, local_ip: str) -> str:
        return (f'v=0\r\no=eicon 0 0 IN IP4 {local_ip}\r\n'
                f's=Eicon ADSP modem\r\nc=IN IP4 {local_ip}\r\n'
                f't=0 0\r\nm=audio {self.rtp_port} RTP/AVP {self.payload_type}\r\n'
                f'a=rtpmap:{self.payload_type} {self.codec_name}/8000\r\n'
                f'a=sendrecv\r\na=ptime:{self.rtp_packet_ms}\r\n')

    # -- origination ------------------------------------------------------
    def dial(self, number: str, target: "str | None" = None) -> bool:
        """Place an outgoing call.

        `target` is host[:port]; without one the call goes to the registrar,
        which is the normal case when this instance registered. A loopback
        passes the other instance's address directly and needs no registrar
        at all.
        """
        if self.at is not None and self.at.isdn_options() is not None:
            print('[sip] native ISDN requires the clear B-channel backend; '
                  'this endpoint offers G.711 audio')
            return False
        if self.call or self.outgoing:
            print('[sip] already on a call; not dialling')
            return False
        host = target or self.registrar
        if not host:
            print('[sip] no dial target and no registrar')
            return False
        if ':' in host:
            name, _, port = host.partition(':')
            peer = (socket.gethostbyname(name), int(port))
        else:
            peer = (socket.gethostbyname(host), 5060)
        self.outgoing = {
            'number': number,
            'peer': peer,
            'host': host,
            'call_id': f'eicon-{random.randrange(2**64):016x}',
            'cseq': 1,
            'tag': f'{random.randrange(2**32):08x}',
            'branch': f'z9hG4bK{random.randrange(2**48):012x}',
            'authorized': False,
        }
        print(f'[sip] dialling {number} at {peer[0]}:{peer[1]}')
        # Boot before the INVITE goes out, not when the answer comes back.
        # Firmware entry is several seconds of wall time, and doing it after
        # the 200 OK means the answerer has already been sending media for
        # that long: measured on loopback, the caller started its media loop
        # 1.66 s late, took the backlog as one burst, and discarded 1.18 s of
        # the answerer's ANSam at the receive high-water. A real modem is
        # initialised before it dials.
        if self.at is not None:
            self.at_apply_options()
        self.dialed_card = self.build_card()
        # Before begin_dial, not after the 200 OK: the tower checks the DAA
        # for exchange battery when it accepts CALL_REQ.
        self.pending_analog_line = self.attach_line_to_card(self.dialed_card)
        if hasattr(self.dialed_card, 'begin_dial'):
            self.dialed_card.begin_dial(number)
        self.send_invite()
        return True

    def send_invite(self, challenge: "dict[str, str] | None" = None) -> None:
        out = self.outgoing
        peer = out['peer']
        local_ip = local_address_for(peer, self.bind, self.advertised)
        uri = f'sip:{out["number"]}@{out["host"]}'
        sdp = self.local_sdp(local_ip)
        user = self.username or 'eicon'
        lines = [f'INVITE {uri} SIP/2.0',
                 f'Via: SIP/2.0/UDP {local_ip}:{self.sip_port};'
                 f'branch={out["branch"]};rport',
                 f'From: <sip:{user}@{out["host"]}>;tag={out["tag"]}',
                 f'To: <{uri}>',
                 f'Call-ID: {out["call_id"]}',
                 f'CSeq: {out["cseq"]} INVITE',
                 f'Contact: <sip:{user}@{local_ip}:{self.sip_port}>',
                 'Allow: INVITE, ACK, BYE, CANCEL, OPTIONS',
                 'Content-Type: application/sdp',
                 f'Content-Length: {len(sdp)}']
        if challenge:
            lines.append('Authorization: ' + self.digest_authorization(
                challenge, 'INVITE', uri))
        lines.extend(['', sdp])
        self.sip.sendto('\r\n'.join(lines).encode(), peer)

    def digest_authorization(self, challenge: dict, method: str,
                             uri: str) -> str:
        """The same digest send_register() computes, for any method."""
        realm, nonce = challenge['realm'], challenge['nonce']
        cnonce = f'{random.randrange(2**64):016x}'
        nc = '00000001'
        ha1 = hashlib.md5(
            f'{self.username}:{realm}:{self.password}'.encode()).hexdigest()
        ha2 = hashlib.md5(f'{method}:{uri}'.encode()).hexdigest()
        if challenge.get('qop'):
            digest = hashlib.md5(
                f'{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}'.encode()).hexdigest()
            auth = (f'Digest username="{self.username}", realm="{realm}", '
                    f'nonce="{nonce}", uri="{uri}", response="{digest}", '
                    f'algorithm=MD5, qop=auth, nc={nc}, cnonce="{cnonce}"')
        else:
            digest = hashlib.md5(f'{ha1}:{nonce}:{ha2}'.encode()).hexdigest()
            auth = (f'Digest username="{self.username}", realm="{realm}", '
                    f'nonce="{nonce}", uri="{uri}", response="{digest}", '
                    'algorithm=MD5')
        if challenge.get('opaque'):
            auth += f', opaque="{challenge["opaque"]}"'
        return auth

    def send_ack(self, headers: dict) -> None:
        out = self.outgoing
        peer = out['peer']
        local_ip = local_address_for(peer, self.bind, self.advertised)
        uri = f'sip:{out["number"]}@{out["host"]}'
        lines = [f'ACK {uri} SIP/2.0',
                 f'Via: SIP/2.0/UDP {local_ip}:{self.sip_port};'
                 f'branch={out["branch"]};rport',
                 f'From: <sip:{self.username or "eicon"}@{out["host"]}>;'
                 f'tag={out["tag"]}',
                 f'To: {headers.get("to", f"<{uri}>")}',
                 f'Call-ID: {out["call_id"]}',
                 f'CSeq: {out["cseq"]} ACK',
                 'Content-Length: 0', '', '']
        self.sip.sendto('\r\n'.join(lines).encode(), peer)

    def send_bye(self) -> None:
        """Hang up a call this side originated."""
        out = self.outgoing
        if not out or not self.call:
            return
        peer = out['peer']
        local_ip = local_address_for(peer, self.bind, self.advertised)
        uri = f'sip:{out["number"]}@{out["host"]}'
        out['cseq'] += 1
        lines = [f'BYE {uri} SIP/2.0',
                 f'Via: SIP/2.0/UDP {local_ip}:{self.sip_port};'
                 f'branch=z9hG4bK{random.randrange(2**48):012x};rport',
                 f'From: <sip:{self.username or "eicon"}@{out["host"]}>;'
                 f'tag={out["tag"]}',
                 f'To: {out.get("remote_to", f"<{uri}>")}',
                 f'Call-ID: {out["call_id"]}',
                 f'CSeq: {out["cseq"]} BYE',
                 'Content-Length: 0', '', '']
        self.sip.sendto('\r\n'.join(lines).encode(), peer)

    def on_invite_response(self, status: int, headers: dict, body: str,
                           peer: tuple) -> None:
        """Drive the originating call through its response codes."""
        out = self.outgoing
        if not out:
            return
        if status < 200:
            if self.verbose or status in (180, 183):
                print(f'[sip] outgoing call: {status}')
            return
        if status in (401, 407):
            if out['authorized']:
                print('[sip] outgoing call rejected: authentication failed')
                self.fail_outgoing()
                return
            value = (headers.get('www-authenticate')
                     or headers.get('proxy-authenticate', ''))
            challenge = self.digest_challenge(value)
            if not (challenge.get('realm') and challenge.get('nonce')):
                print('[sip] outgoing call: unusable authentication challenge')
                self.fail_outgoing()
                return
            out['authorized'] = True
            out['cseq'] += 1
            out['branch'] = f'z9hG4bK{random.randrange(2**48):012x}'
            self.send_invite(challenge)
            return
        if status >= 300:
            print(f'[sip] outgoing call failed: {status}')
            self.send_ack(headers)
            self.fail_outgoing()
            return

        # 2xx: the far end answered.
        media = parse_g711_sdp(body, peer, self.payload_type)
        if media is None:
            print('[sip] answer carried no usable G.711 media; hanging up')
            self.send_ack(headers)
            self.fail_outgoing()
            return
        out['remote_to'] = headers.get('to', '')
        self.send_ack(headers)
        if self.call:
            return
        card = self.dialed_card
        self.dialed_card = None
        if card is None:
            if self.at is not None:
                self.at_apply_options()
            card = self.build_card()
        self.call = Call(peer, media, out['call_id'], out['tag'], card)
        self._attach_reactive_engine(self.call)
        self.attach_physical_line(self.call)
        print(f'[call] connected to {media[0]}:{media[1]}, '
              f'{self.codec_name}/8000, modem role {self.modem_role}')

    def _attach_reactive_engine(self, call: Call) -> None:
        """Attach the sibling V.90 engine as an opt-in wire-peer oracle.

        The Eicon card remains clocked and observable; the adapter only
        replaces the RTP transmit frame after the card has processed the
        matching receive frame.  This makes the experiment frame-synchronous
        without changing the normal endpoint path.
        """
        data_link = getattr(call.card, 'lapm', None)
        if self.tx_v42 and data_link is None:
            from v42_lapm import LapmEndpoint
            # A coupled V.90 sideband has a materially longer round trip than
            # the native V.42 clock.  Let callers tune T401/T403 recovery for
            # that transport instead of retransmitting a valid I-frame before
            # its reverse-path RR can arrive.
            def _v42_int(name, default):
                try:
                    return int(os.environ.get(name, str(default)), 0)
                except ValueError:
                    return default
            data_link = LapmEndpoint(
                role=('originator' if self.modem_role == 'calling'
                      else 'answerer'),
                detect=os.environ.get('EICON_V42_DETECT', '1') != '0',
                # The reactive V.90 bridge has a multi-second media startup
                # cushion and can briefly stop delivering reverse RTP while
                # the analogue engine catches up.  The native 120/240-tick
                # probe defaults turn that valid media pause into a false
                # T401/SABME storm during a long TCP flow.  Keep the values
                # tunable, but give this coupled link enough recovery budget
                # for the measured startup and retrain tails.
                #
                # T401 counts datagrams, so its wall time scales with the
                # line rate: at V.34 19200 with 8 bits per datagram the link
                # takes 2400 a second, and 1200 of them is 500 ms. The
                # loopback's round trip is longer than that -- the jitter
                # buffers alone hold about 380 ms each way, and PPP pings
                # measure 692-743 ms -- so T401 expired before the first UA
                # could return. The originator then retransmitted SABME into
                # an answerer that was already connected with an I frame on
                # the wire; that is a re-establishment, so the answerer reset
                # V(S) to 0, and the originator's in-flight N(R)=1 -- a
                # correct acknowledgement of the pre-reset frame -- became an
                # invalid N(R). The answerer sent FRMR and took the call down
                # a second after reaching data mode. 3600 datagrams is 1.5 s
                # at this rate, twice the measured round trip, and with N400
                # at 10 a genuinely dead link is still declared within 15 s.
                poll_after=_v42_int('EICON_V42_POLL_AFTER', 600),
                retransmit_after=_v42_int('EICON_V42_RETRANSMIT_AFTER', 3600),
                n400=_v42_int('EICON_V42_N400', 10),
                reestablish=_v42_int('EICON_V42_REESTABLISH', 5),
                window=_v42_int('EICON_V42_WINDOW', 15),
                compression=self.tx_v42bis, v44=self.tx_v44,
                trace=bool(getattr(self.ppp_config, 'trace', False)))
            call.card.lapm = data_link
            print('[v42] synchronous link attached')
        if (self.tx_v42 and not self.native_mips
                and not (PHASE3_ENGINE_BINARY or DIGITAL_PHASE3_ENGINE_BINARY
                         or REACTIVE_ENGINE_BINARY)):
            from v34_mailbox import (V34Mailbox, claim_tx_mailbox,
                                     claim_wide_rx_mailbox)
            claim_tx_mailbox(call.card.pm)
            claim_wide_rx_mailbox(call.card.pm)
            call.v34_mailbox = V34Mailbox(call.card, data_link)
            if getattr(call.card, 'mailbox_per_codec', False):
                # The analogue codec runs at 9600 Hz. Poll between each
                # codec frame, including both frames emitted by one bearer
                # sample, so request steps and RX-valid words cannot vanish.
                call.card.host_mailbox = call.v34_mailbox
            print('[v34-mailbox] attached per-sample V.42 host interface')
        if DIGITAL_PHASE3_ENGINE_BINARY:
            binary = Path(DIGITAL_PHASE3_ENGINE_BINARY)
            if not binary.exists():
                raise RuntimeError(
                    f'EICON_V90D_PHASE3_ENGINE does not exist: {binary}')
            call.reactive_engine = DigitalPhase3ProcessEngine(
                binary, data_link=data_link)
            print(f'[reactive-engine] attached {binary} as stateful '
                  f'digital V.90D Phase-3 bridge ({self.codec_name})')
            return
        if PHASE3_ENGINE_BINARY:
            binary = Path(PHASE3_ENGINE_BINARY)
            if not binary.exists():
                raise RuntimeError(
                    f'EICON_V90A_PHASE3_ENGINE does not exist: {binary}')
            call.reactive_engine = Phase3ProcessEngine(
                binary, data_link=data_link)
            print(f'[reactive-engine] attached {binary} as coupled '
                  f'Phase-3 source ({self.codec_name})')
            return
        if not REACTIVE_ENGINE_BINARY:
            return
        binary = Path(REACTIVE_ENGINE_BINARY)
        if not binary.exists():
            raise RuntimeError(f'EICON_REACTIVE_ENGINE does not exist: {binary}')
        pty = f'/tmp/eicon-v90-reactive-{self.sip_port}'
        engine_type = (V90ProcessEngine if REACTIVE_ENGINE_SUBPROCESS
                        else V90EngineFrameAdapter)
        call.reactive_engine = engine_type(
            binary, 1 if self.law == 'pcma' else 0, pty,
            os.environ.get('EICON_REACTIVE_ENGINE_VERBOSE', '0') != '0',
            REACTIVE_ENGINE_ROLE)
        print(f'[reactive-engine] attached {binary} as frame-synchronous '
              f'wire peer ({self.codec_name})')

    def fail_outgoing(self) -> None:
        self.outgoing = None
        self.dialed_card = None
        self.pending_analog_line = None
        if self.at is not None and self.pty is not None:
            self.pty.write_terminal(self.at.no_carrier())

    def on_at_action(self, action) -> bytes:
        """Perform what the AT parser asked for, and answer the terminal.

        ATD originates a SIP INVITE to --dial-target (or the configured
        registrar), ATA completes a ringing INVITE, and ATH tears either form
        of call down. CONNECT remains firmware-owned and is emitted only after
        the modem publishes a negotiated data rate.
        """
        from eicon_at import ActionKind
        if self.at is None:
            return b''
        if action.kind is ActionKind.DIAL:
            if not self.dial(action.number, self.dial_target or None):
                return self.at.respond('NO CARRIER')
            return b''
        if action.kind is ActionKind.ANSWER:
            if self.pending_invite is not None:
                print('[at] ATA: answering the ringing call')
                self._complete_answer()
                return b''
            if self.call is None:
                return self.at.respond('NO CARRIER')
            # The INVITE was answered when it arrived; ATA has nothing left to
            # do but confirm, and the CONNECT follows from the rate word.
            print('[at] ATA: call already answered at INVITE')
            return b''
        if action.kind in (ActionKind.HANGUP, ActionKind.RESET):
            if self.call is None and not self.outgoing:
                return b''
            print(f'[at] {action}: dropping the call')
            if self.outgoing:
                self.send_bye()
            self.end_call('AT command')
            return b''
        if action.kind is ActionKind.ONLINE:
            return b''
        if action.kind is ActionKind.FAX_CONFIG:
            if self.call is None:
                return self.at.respond('ERROR')
            import eicon_idi
            payload = eicon_idi.class1_reconfigure(action.fax_operation,
                                                    action.fax_modulation)
            if not getattr(self.call.card, 'queue_n_udata', lambda _: False)(payload):
                return self.at.respond('ERROR')
            return b''
        if action.kind is ActionKind.FAX_SEND:
            if self.call is None or not getattr(self.call.card, 'queue_n_data', lambda _: False)(action.fax_payload):
                return self.at.respond('ERROR')
            return b''
        return b''

    def at_apply_options(self) -> None:
        """Push the terminal's +IE selection into the next call's CAI."""
        if self.at is None or not self.native_mips:
            return
        import eicon_mips_shim
        native = self.at.isdn_options()
        eicon_mips_shim.set_isdn_options(native)
        if native is not None:
            print(f'[at] next call: native ISDN profile {native.profile}')
            return
        options = self.at.options()
        eicon_mips_shim.set_modem_options(options)
        import eicon_idi
        print(f'[at] next call: {eicon_idi.describe_cai(eicon_idi.build_cai(options))}')

    def at_watch(self, call: 'Call') -> None:
        """Emit CONNECT once the card publishes a negotiated rate.

        The read-database rate word (WDB +0x01, DM 0x3EE1) is the card's own
        statement that the connection came up: bit 5 means V.90 and the low
        five bits are bits per datagram, at 8000/6 datagrams a second.

        But +0x01 starts as GEN_SETUP1 (0x0484 answer / 0x048c calling),
        published in the answer WDB before training begins, and the firmware
        may tweak it slightly (0x048c -> 0x048e) without that being a
        negotiated rate. A real rate word only uses bits 0-5 and bit 13
        (e.g. 0x2028 -> 38666 bit/s); GEN_SETUP1 has bits 7 and 10 set
        (mask 0x1FC0 is non-zero). So fire CONNECT only when the setup bits
        are clear -- that is the firmware's statement that it overwrote
        GEN_SETUP1 with the negotiated rate.
        """
        if self.at is None or call.at_connected:
            return
        card = getattr(call.card, 'card', call.card)
        rate = card.dm[0x3EE0 + 0x01]
        lapm = getattr(call.card, 'lapm', None)
        if not rate or (rate & 0x1FC0):
            # In raw fallback the WDB rate word may never be republished,
            # although DATASTATE has already established the bearer. Without
            # CONNECT the AT parser stays in command mode and silently
            # consumes terminal text, which explains a PTY with zero bytes
            # sent to the link. Use the live V.90 data-state rate only after
            # the V.42 endpoint has explicitly entered raw mode.
            if lapm is None or not lapm.raw_mode:
                return
            tx_bits = (card._v90d_tx_bits()
                       if hasattr(card, '_v90d_tx_bits') else None)
            if tx_bits is None:
                return
            bits = tx_bits
            speed = int(bits * 8000 / 6)
            carrier = 'V90'
            protocol = 'NONE'
            rate = 0
        else:
            bits = 21 + (rate & 0x1F)
            speed = int(bits * 8000 / 6)
            carrier = 'V90' if rate & 0x20 else 'V34'
            protocol = 'LAPM' if lapm is not None and lapm.connected else 'NONE'
        downstream = speed
        upstream = 0
        if carrier == 'V90' and hasattr(card, 'negotiated_downstream_bps'):
            downstream = card.negotiated_downstream_bps or speed
            upstream = card.negotiated_upstream_bps or 0
        elif carrier == 'V34':
            upstream = speed
        call.at_connected = True
        print(f'[at] CONNECT {carrier} downstream {downstream} bit/s, '
              f'upstream {upstream or "?"} bit/s '
              f'(rate word 0x{rate:04x})')
        if self.pty is not None:
            self.pty.write_terminal(
                self.at.connected(downstream, upstream, carrier, protocol,
                                  'NONE'))

    def hangup_call(self, reason: str) -> None:
        """End the current call *from this side*, telling the far end.

        Only for the cases where we are the one hanging up. The BYE-received
        path tears the call down inline and must not answer a BYE with a BYE.

        This matters more than it looks. Until now the endpoint could only
        wait to be hung up on: killing it during a call left Asterisk holding
        a leg to 6001 that nothing would ever end, and subsequent calls to
        that extension came back BUSY -- from two different modems on two
        different FXS ports, which is what finally made it obvious the fault
        was ours rather than the ATA's.
        """
        call = self.call
        if call is None:
            return
        if self.outgoing:
            try:
                self.send_bye()
                print('[call] outgoing BYE sent')
            except OSError as exc:
                print(f'[call] could not send BYE: {exc}')
        elif call.remote_from and call.local_to:
            peer = call.sip_peer
            local_ip = local_address_for(peer, self.bind, self.advertised)
            call.cseq += 1
            message = build_inbound_bye(
                target=call.target, via_host=local_ip,
                via_port=self.sip_port,
                branch=f'{random.randrange(2**48):012x}',
                from_header=call.local_to, local_tag=call.local_tag,
                to_header=call.remote_from, call_id=call.call_id,
                cseq=call.cseq)
            try:
                self.sip.sendto(message.encode(), peer)
                print(f'[call] BYE sent to {peer[0]}:{peer[1]}')
            except OSError as exc:
                # A shutdown path must not fail because the socket already
                # went; the call is over either way.
                print(f'[call] could not send BYE: {exc}')
        self.end_call(reason)

    def report_media_totals(self, call: Call) -> None:
        """Report final counters after stopping the call's wire clock."""
        if call.media_trace is not None:
            call.media_trace.record('teardown', call)
            call.media_trace.dump()
        profile = getattr(call, 'producer_profile', None)
        if profile is not None:
            profile.close(call)
            profile.dump()
        experiment = getattr(call, 'data_rx_resume', None)
        if experiment is not None:
            experiment.dump(call.media_trace.path.parent / 'data-rx-resume' / call.media_trace.path.name)
            print(f'[media] experimental data RX resume: {experiment.resumes} resumes')
        print(f'[media] call totals: substituted {call.rx_substituted} RX samples, '
              f'dropped {call.rx_dropped}, clock holds {call.rx_holds} '
              f'({call.hold_time * 1000:.0f} ms spent waiting), '
              f'{call.over_budget_ticks} ticks over {self.tick_budget * 1000:.0f} ms, '
              f'worst {call.worst_tick * 1000:.1f} ms, '
              f'{call.catchup_deferrals} catch-up deferrals, '
              f'{self.tick_cost(call)}, {self.transmit_health(call)}')

    def end_call(self, reason: str) -> None:
        """Drop the current call, telling the terminal if one is attached."""
        if self.call is None:
            return
        print(f'[call] ended by {reason}')
        # Before anything else releases the call: the wire clock is a thread
        # holding this object, and it must not be sending for a call that has
        # been torn down under it.
        self.stop_transmit_clock(self.call)
        self.report_media_totals(self.call)
        # Every teardown comes through here, including the shutdown path a
        # loopback run always takes -- reporting this from the BYE branch alone
        # would have printed it on no loopback capture at all.
        for name in ('lec_publish_census', 'tx_scale_census'):
            census = getattr(self.call.card, name, None)
            if census is not None:
                line = census()
                if line:
                    print(f'[adsp] {line}')
        if self.call.analog_line is not None:
            self.call.analog_line.set_hook(False)
            if hasattr(self.call.card, 'set_line_hook'):
                self.call.card.set_line_hook(False)
            print('[analog-line] on-hook; codec detached from line')
        if self.call.reactive_engine is not None:
            self.call.reactive_engine.close()
        self.call = None
        self.outgoing = None
        self.link_failure_reported = False
        self.repeat_tx_underrun = (
            os.environ.get('EICON_MEDIA_REPEAT_UNDERRUN', '0') != '0')
        self.repeat_rx_underrun = (
            os.environ.get('EICON_MEDIA_REPEAT_RX_UNDERRUN',
                           '1' if self.repeat_tx_underrun else '0') != '0')
        self.close_ppp()
        if self.at is not None and self.pty is not None:
            self.pty.write_terminal(self.at.no_carrier())

    def fail_call(self) -> None:
        """Report a media-path fault against the modem state that produced it.

        The traceback alone does not say what the firmware was doing, and the
        page is the first thing worth knowing: a fault on the V.34 handoff and
        one in steady-state V.90 have nothing in common.
        """
        call = self.call
        traceback.print_exc()
        if call is None:
            return
        card = call.card
        print(f'[call] media fault at sample {call.samples} '
              f'({call.samples / 8000:.3f}s), overlay=0x'
              f'{getattr(card, "resident", 0):04x}, bootpage='
              f'{card.dm[0x3FB0]}, TrnProgress=0x{card.dm[0x3FC2]:04x}, '
              f'Rstatus=0x{card.dm[0x3FC1]:04x}; dropping the call and '
              'staying up for the next INVITE')
        # Leave self.capture open: it belongs to the endpoint, and its files are
        # the evidence for the fault that just happened.
        if call.analog_line is not None:
            call.analog_line.set_hook(False)
            if hasattr(call.card, 'set_line_hook'):
                call.card.set_line_hook(False)
        self.call = None
        self.repeat_tx_underrun = (
            os.environ.get('EICON_MEDIA_REPEAT_UNDERRUN', '0') != '0')
        self.repeat_rx_underrun = (
            os.environ.get('EICON_MEDIA_REPEAT_RX_UNDERRUN',
                           '1' if self.repeat_tx_underrun else '0') != '0')
        self.close_ppp()

    def run(self) -> None:
        print(f'[sip] listening on {self.bind}:{self.sip_port}; RTP '
              f'{self.bind}:{self.rtp_port}; {self.codec_name} only; '
              f'modem role {self.modem_role}')
        # Before the dial grace period is measured, not after: booting a card
        # takes seconds, and starting the countdown first would spend the
        # whole of it here and dial the moment the boot returned.
        self.preboot()
        if self.pty is not None:
            print('[at] terminal is live; AT commands are answered now, '
                  'not only once a call is up')
        dial_at = None
        if self.dial_number:
            # A moment's grace so the far instance is listening and any
            # REGISTER has been answered before the INVITE goes out.
            dial_at = time.monotonic() + 1.0
        try:
            while self.running:
                now = time.monotonic()
                if (self.registrar and self.username
                        and self.register_refresh_at is not None
                        and now >= self.register_refresh_at):
                    # Refresh the existing Contact and Call-ID; do not tear it
                    # down between calls. send_register() installs a retry
                    # deadline until Asterisk confirms the new lease.
                    self.send_register(expires=self.register_expires)
                if self.call is None:
                    # Idle: nothing else services the terminal.
                    self.pump_pty()
                # Re-test rather than sharing the branch above: pump_pty() is
                # what dispatches ATA, so a call can be established between the
                # two, and booting a card takes seconds -- long enough to stall
                # the media loop just as the peer starts training. Replace a
                # consumed card only while genuinely idle, so the stall lands
                # between calls rather than at the start of one.
                if self.call is None:
                    self.preboot()
                if dial_at is not None and time.monotonic() >= dial_at:
                    dial_at = None
                    self.dial(self.dial_number, self.dial_target or None)
                # Auto-answer a ringing call when the ring cadence expires.
                if (self.pending_invite is not None
                        and self.pending_invite['answer_at'] is not None
                        and time.monotonic() >= self.pending_invite['answer_at']):
                    print('[call] ring cadence elapsed; answering')
                    self._complete_answer()
                now = time.monotonic()
                for key, _ in self.selector.select(self.next_wakeup(now)):
                    key.data()
                try:
                    self.media_tick(time.monotonic())
                except Exception:
                    # A fault in the emulated pump used to propagate out of
                    # here, so the process exited through the finally below and
                    # the call simply dropped -- with the traceback on stderr
                    # and the endpoint log ending mid-sentence, which is how a
                    # page-8 fault looked indistinguishable from the peer
                    # hanging up. Contain it to the call and keep listening.
                    self.fail_call()
        finally:
            # A loopback run always ends by SIGTERM from the rig, so a
            # histogram that only dumps on `[call] ended` never got written
            # there at all -- the instrument existed and produced nothing.
            if self.pc_histogram and self.call is not None:
                self._dump_pc_histogram(self.call.card)
            # Before deregistering, and before the sockets go: a call still up
            # at shutdown has to be ended towards the far end, or the switch
            # goes on believing this extension is busy long after the process
            # is gone.
            self.hangup_call('shutdown')
            # Before the sockets go: this needs self.sip still open, and the
            # registrar would otherwise keep qualifying a dead contact.
            self.deregister()
            if self.pty is not None:
                self.pty.close()
            if self.capture:
                self.capture.close()
            if self.trace_stream is not None:
                self.trace_stream.close()


def _parse_dm_assertion(text: str) -> tuple[int, int, int | None, int]:
    """Parse LO:HI[:BUDGET][@OVERLAY] into (lo, hi, overlay_or_None, budget).

    BUDGET is writes logged per address, default 1.  More than one is what
    turns the assertion into a survey: with a budget of 1 the first writer of
    each word -- often a one-shot memset -- hides every writer after it, which
    is how Session 115e ended up sampling four addresses instead of reading the
    region's ownership straight off.
    """
    body, _, page = text.partition('@')
    fields = body.split(':')
    lo, hi = int(fields[0], 0), int(fields[1], 0)
    budget = int(fields[2], 0) if len(fields) > 2 else 1
    return lo, hi, int(page, 0) if page else None, budget


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--bind', default='0.0.0.0')
    ap.add_argument('--advertise', help='IP address placed in Contact and SDP')
    ap.add_argument('--sip-port', type=int, default=5060)
    ap.add_argument('--rtp-port', type=int, default=4000)
    ap.add_argument('--registrar', help='optional SIP registrar host[:port]')
    ap.add_argument('--username', help='registrar account/user')
    ap.add_argument('--password', default='', help='registrar password')
    ap.add_argument('--rx-guard-ms', type=int, default=1000,
                    help='discard FXS startup audio before modem RX (default: 1000)')
    ap.add_argument('--law', choices=('pcmu', 'pcma'), default='pcmu',
                    help='transparent RTP G.711 law (default: pcmu)')
    ap.add_argument('--capture-prefix', type=Path,
                    help='save both RTP directions plus raw G.711 and decoded WAV files')
    ap.add_argument('--force-info-after-v8', action='store_true',
                    help='diagnostic: replace a post-V.8 low-level fallback with page 7 INFO')
    ap.add_argument('--firmware-set', choices=tuple(FIRMWARE_SETS), default='pri117',
                    help='direct-ADSP firmware family (default pri117); analog109 '
                         'uses the extracted card-type-77 build-109-789 set')
    ap.add_argument('--analog-codec-rate', type=int, default=9600,
                    help='SPORT1 codec rate for the analog109 kernel-dispatch '
                         'backend. V.8 asks for 9600 (Samplerate code 4) and '
                         'its tone constants are 9600 Hz constants, so 8000 '
                         'emits every tone at 5/6 and leaves the ANSam '
                         'envelope detector at zero')
    ap.add_argument('--kernel-dispatch', action='store_true',
                    help='let the card kernel dispatch TIKRNL itself: SPORT0 '
                         'TDM on pri117, SPORT1 16-bit linear on analog109')
    ap.add_argument('--bri-kernel-dispatch', action='store_true',
                    help='experimental matching BRI 117-926 duplex SPORT1 backend')
    ap.add_argument('--native-mips', action='store_true',
                    help='supervise the SIP ADSP with the real Unicorn MIPS firmware')
    data_source = ap.add_mutually_exclusive_group()
    data_source.add_argument('--tx-prbs', action='store_true',
                    help='diagnostic: answer V90D TX requests with deterministic '
                         'PRBS data (requires --native-mips)')
    data_source.add_argument('--tx-v42', action='store_true',
                    help='experimental V.42 HDLC/XID/LAPM endpoint on the '
                         'synchronous data-pump interface (requires --native-mips)')
    compression = ap.add_mutually_exclusive_group()
    compression.add_argument('--tx-v42bis', action='store_true',
                    help='negotiate V.42bis compression on the experimental '
                         'V.42 endpoint (requires --tx-v42)')
    compression.add_argument('--tx-v44', action='store_true',
                    help='negotiate V.44 compression on the experimental '
                         'V.42 endpoint (requires --tx-v42)')
    ap.add_argument('--v42-pty', action='store_true',
                    help='allocate a pseudo-terminal and print its path; with '
                         '--at it can provide ATD/ATA/ATH call control even '
                         'without --tx-v42, while modem data after CONNECT '
                         'requires --tx-v42')
    ap.add_argument('--ppp', action='store_true',
                    help='run a dial-in PPP server on the V.42 link, so a '
                         'client that dials in gets LCP, authentication and '
                         'an IP address (requires --tx-v42). IP terminates in '
                         'this process: the assigned server address answers '
                         'ping, and nothing is routed to the host network')
    ap.add_argument('--ppp-client', action='store_true',
                    help='take the calling half of PPP instead of the '
                         'answering half, which is what the originating '
                         'instance of a loopback needs (implies --ppp)')
    ap.add_argument('--ppp-ping', metavar='ADDRESS', default=None,
                    help='once IPCP is up, ping ADDRESS from the client end '
                         'and report the replies (requires --ppp-client). '
                         'The cheapest proof that the link carries user data '
                         'and not only its own negotiation; "peer" pings '
                         'whichever address the server assigned itself')
    ap.add_argument('--ppp-ping-count', type=int, default=4,
                    help='how many echo requests --ppp-ping sends, one a '
                         'second (default 4)')
    ap.add_argument('--media-trace-dir', type=Path, default=None,
                    help='opt-in bounded media event traces, dumped per call at teardown')
    ap.add_argument('--experimental-data-rx-resume', action='store_true',
                    help='localhost V.34 PPP experiment: resume held RX on one fresh packet only in current data/link state')
    ap.add_argument('--analog-sport-history', action='store_true',
                    help='retain unbounded duplicate SPORT callback history (Analog kernel only; diagnostic opt-in)')
    ap.add_argument('--producer-detail', action='store_true',
                    help='opt-in bounded GC/native-cycle observations; implies --producer-profile')
    ap.add_argument('--producer-profile', action='store_true',
                    help='opt-in bounded main-thread CPU/wall phase profiling; requires --media-trace-dir')
    ap.add_argument('--qualification-producer-pause', type=Path, default=None,
                    help='internal opt-in qualifier configuration for a private producer-pause pipe')
    ap.add_argument('--ppp-qualify', type=Path, default=None,
                    help='opt-in exact bidirectional PPP probe configuration '
                         'generated by tools/qualify_v34.py')
    ap.add_argument('--ppp-file-upload', type=Path, default=None,
                    help='upload this file over the PPP IP path using the '
                         'acknowledged UDP file probe (client only)')
    ap.add_argument('--ppp-file-host', default='127.0.0.1',
                    help='file-probe sink host as seen by userspace NAT')
    ap.add_argument('--ppp-file-port', type=int, default=47900,
                    help='file-probe sink UDP port (default 47900)')
    ap.add_argument('--ppp-tcp-upload', type=Path, default=None,
                    help='upload this file through one real TCP connection '
                         'over the PPP IP path (client only)')
    ap.add_argument('--ppp-tcp-host', default='127.0.0.1',
                    help='TCP sink host as seen by userspace NAT')
    ap.add_argument('--ppp-tcp-port', type=int, default=47901,
                    help='TCP sink port (default 47901)')
    ap.add_argument('--data-tx-buffer-ms', type=int, default=0,
                    help='promote the transmit cushion to this size after '
                         'IPCP is up; queued real RTP may be consumed ahead '
                         'of wall time to fill it (default disabled; training '
                         'uses --tx-buffer-ms)')
    ap.add_argument('--ppp-auth', choices=('none', 'pap', 'chap'),
                    default='chap',
                    help='what the server demands of the caller (default '
                         'chap; pap sends the password in the clear and '
                         'exists for clients that cannot do better)')
    ap.add_argument('--ppp-user', default='ppp',
                    help='the single account the server accepts, and the '
                         'username the client presents (default ppp)')
    ap.add_argument('--ppp-password', default='ppp',
                    help='the secret for --ppp-user (default ppp)')
    ap.add_argument('--ppp-local', default='100.64.0.1', metavar='IP',
                    help="this end's address (default 100.64.0.1, in the "
                         'RFC 6598 carrier-NAT range)')
    ap.add_argument('--ppp-pool', default='100.64.0.0/10', metavar='CIDR',
                    help='the prefix callers are assigned from (default '
                         '100.64.0.0/10, RFC 6598 shared address space). Each '
                         'call takes the next free address and gives it back '
                         'when it ends. Shared space is used rather than '
                         'RFC 1918 because a caller is far more likely to be '
                         'on 10/8 or 192.168/16 already, and an address that '
                         "collides with its own LAN costs it that LAN")
    ap.add_argument('--ppp-peer', default='', metavar='IP',
                    help='assign this exact address to every caller instead '
                         'of allocating from --ppp-pool')
    ap.add_argument('--ppp-trace', action='store_true',
                    help='log every PPP packet in and out, with its options '
                         'named. A dial-in client cannot usually be '
                         'instrumented, so this is how a failed negotiation '
                         'is diagnosed without placing another call')
    ap.add_argument('--ppp-tun', action='store_true',
                    help='route the caller through a kernel tun device rather '
                         'than the userspace NAT. Needs root, which the rest '
                         'of this harness does not, but it carries every '
                         'protocol and lets the host reach the caller')
    ap.add_argument('--ppp-no-network', action='store_true',
                    help='give the caller no network: IP terminates in this '
                         'process and only ping to --ppp-local is answered. '
                         'Use it to tell a link problem from a network one')
    ap.add_argument('--ppp-tun-name', default='', metavar='NAME',
                    help='ask for a specific tun interface (utunN, or a Linux '
                         'name); default is the first free one')
    ap.add_argument('--ppp-dns', default='', metavar='IP[,IP]',
                    help='the DNS servers offered over IPCP (default the '
                         'server address, which answers nothing -- clients '
                         'ask for these and some refuse to proceed without)')
    ap.add_argument('--modem-role', choices=('answer', 'calling'),
                    default='answer',
                    help='which side of the modem handshake this instance '
                         'takes (GEN_SETUP1 0x0484/0x048c). The signalling '
                         'role is always answer; this is the data-pump role, '
                         'and a loopback needs one instance of each')
    ap.add_argument('--originate-line-ready', dest='originate_line_ready',
                    default=None, action='store_true',
                    help='for the calling role, pin DM(0x0554) so the dial '
                         'page does not wait on the dial-tone/DTMF tone '
                         'detector a PRI product never arms (Sessions 95-96). '
                         'Default on for the calling role; the env var '
                         'EICON_ORIGINATE_LINE_READY controls both ends')
    ap.add_argument('--no-originate-line-ready', dest='originate_line_ready',
                    action='store_false',
                    help='leave the calling side to wait on the tone '
                         'detector, i.e. reproduce the inert caller of '
                         'Sessions 95-96 for A/B')
    ap.add_argument('--originate-v8', dest='originate_v8',
                    default=None, action='store_true',
                    help='for the calling role, request the V.8 overlay '
                         '(0x025f) once the dial page reaches training '
                         'start (TrnProgress 0x0051), since the originate '
                         'dial page never calls the kernel page-request '
                         'routine the answerer uses -- the legitimate path '
                         'is an AT dial script this SIP path bypasses. '
                         'Default on for the calling role; '
                         'EICON_ORIGINATE_V8 controls both ends')
    ap.add_argument('--no-originate-v8', dest='originate_v8',
                    action='store_false',
                    help='do not force a V.8 request from the originate '
                         'side; leave it to the firmware (which never does)')
    ap.add_argument('--dial', metavar='NUMBER',
                    help='place an outgoing call to NUMBER once the endpoint '
                         'is up, instead of waiting for an INVITE')
    ap.add_argument('--dial-target', metavar='HOST[:PORT]',
                    help='send outgoing INVITEs straight here rather than to '
                         'the registrar; a loopback points this at the other '
                         'instance and needs no registrar at all')
    ap.add_argument('--at', action='store_true',
                    help='put the divas4linux AT command set in front of the '
                         'pseudo-terminal: RING/CONNECT/NO CARRIER, S-registers '
                         'and AT+IE modulation selection, which reaches the '
                         'CAI of the next call (requires --v42-pty). Without '
                         '--tx-v42 the terminal is an AT command console for '
                         'call control (ATD/ATA/ATH) with no data link')
    ap.add_argument('--setup-gap-ms', type=float, default=0.0,
                    help='hold this end off the line for the first N ms of '
                         'the bearer: idle PCM is sent, arriving audio is '
                         'dropped and the card is not clocked. Models the '
                         'calling modem running through dialling and call '
                         'setup before the answering one is connected. The '
                         'loopback sets this on the answerer; on a live call '
                         'the network provides the gap and this stays 0 '
                         '(Session 182)')
    ap.add_argument('--ring-seconds', type=float, default=2.0,
                    help='how long to ring before auto-answering when S0>=1 '
                         '(default 2.0s, one ring cadence). S0=0 (ATS0=0 on '
                         'the terminal) leaves the call ringing until ATA')
    ap.add_argument('--trace-v90a-state', action='store_true',
                    help='the same for the V.90 APCM page (overlay 0x026b) on '
                         'the analogue end: its machine is V90D\'s with every '
                         'base moved, and the two traces together are what '
                         'shows which end is waiting on the other')
    ap.add_argument('--trace-v90d-state', action='store_true',
                    help='log exact outer/inner V90D record transitions; the capture '
                         'CSV always records these fields once per RTP packet')
    ap.add_argument('--trace-retrain', action='store_true',
                    help='poll local retrain markers every sample and dump the '
                         'preceding second of receiver state at a marker or '
                         'departure from data state')
    ap.add_argument('--trace-file', type=Path,
                    default=(Path(os.environ['EICON_TRACE_FILE'])
                             if os.environ.get('EICON_TRACE_FILE') else None),
                    help='write [v90d] trace lines to this file (buffered) instead '
                         'of stdout; page 14 produces one line per 3200-Hz symbol')
    ap.add_argument('--rx-jitter-ms', type=int, default=40,
                    help='receive queue depth to accumulate before the first media '
                         'tick (default: 40, i.e. two RTP packets)')
    ap.add_argument('--rx-hold-ms', type=int, default=60,
                    help='how long the virtual modem clock may be held waiting for '
                         'late RTP before silence is substituted (default: 60)')
    ap.add_argument('--rx-depth-ms', type=int, default=500,
                    help='receive queue high-water mark; arrivals past it are '
                         'discarded and counted (default: 500)')
    ap.add_argument('--catchup-quanta', type=int, default=2,
                    help='160-sample quanta to run per wake-up before returning to '
                         'the socket loop (default: 2)')
    ap.add_argument('--rtp-packet-ms', type=int, choices=range(1, 201),
                    metavar='1..200', default=20,
                    help='outgoing G.711 RTP duration and SDP ptime in ms; '
                         'DSP frames stay 20 ms (default: 20)')
    ap.add_argument('--tx-buffer-ms', type=int, default=160,
                    help='produced audio held between the data pump and the '
                         'wire clock, so that an emulator stall is not a hole '
                         'in what the far modem demodulates. Filled from the '
                         'receive jitter buffer, so with --rx-jitter-ms at or '
                         'above this it costs no added delay. Simulated '
                         'against the observed stalls, 160 is where underruns '
                         'reach zero. 0 sends each quantum as it is produced, '
                         'which is what the wire saw before (default: 160)')
    ap.add_argument('--tick-budget-ms', type=float, default=18.0,
                    help='report media ticks that exceed this wall time; the pump '
                         'itself costs about 11 ms of every 20 ms (default: 18)')
    ap.add_argument('--mips-interval', type=int, default=160,
                    help='samples between MIPS supervisor passes; 160 is one pass '
                         'per DSP frame and costs about 8.4 ms of the 20 ms media '
                         'budget. 320 halves that at the price of signalling '
                         'latency (default: 160)')
    ap.add_argument('--realtime', action='store_true',
                    help='pace media to wall clock even when the RX queue is '
                         'full, disabling the catch-up drain that otherwise '
                         'lets a loopback endpoint race ahead of its peer. '
                         'Keeps the V.8/V.34 handshake synchronized between '
                         'two loopback instances')
    ap.add_argument('--prime-v90d-bulk-cursor', action='store_true',
                    help='diagnostic: initialize V90D far-bulk cursor DM4 from DM0 '
                         'when state 0x60 activates the adapter (requires --native-mips)')
    ap.add_argument('--native-bearer-activation', action='store_true',
                    help='diagnostic: deliver the lower-PRI post-CALL_RES connected '
                         'event and disable the compatibility DIAL/WDB synthesis')
    ap.add_argument('--mips-kernel', type=Path,
                    default=Path('artifacts/eicon-dsp/build-117-926/kernel/'
                                 '0009-diva-server-pri-30m-kernel'))
    ap.add_argument('--mips-tikrnl', type=Path,
                    default=Path('artifacts/eicon-dsp/build-117-926/tikrnl/'
                                 '0258-tikrnl81.f34-task'))
    ap.add_argument('--mips-image', type=Path,
                    default=Path('docs/firmware/te_dmlt.pm'))
    ap.add_argument('--mips-combifile', type=Path,
                    default=Path('docs/firmware/dspdload.bin'))
    ap.add_argument('--db-word', default='', metavar='ADDR:VALUE[,...]',
                    help='write DSP DM words after configure_modem, e.g. '
                         '0x3f8a:0x5678 -- the reserved database word PM 0x34b5 '
                         'tests to select the INFO state chain that arms the '
                         '8-bit control channel')
    ap.add_argument('--info-action', default='', metavar='STATE:CODE[,...]',
                    help='diagnostic: dispatch INFO action-table entry CODE '
                         '(PM 0x2ee6..0x2eee) the first time TrnProgress '
                         'reaches STATE, e.g. 0x34:1 to run PM 0x2602 at the '
                         'start of the 0x34..0x37 receive window')
    ap.add_argument('--watch-exec', default='',
                    help='comma-separated PM addresses to log on execution, '
                         'each optionally ADDR:LIMIT to log only the first '
                         'LIMIT executions (e.g. 0x2e21:10) -- required for '
                         'addresses inside hot loops, which reach hundreds of '
                         'millions of executions per call; 0x3515 is the '
                         'control-channel bit decision, where ax1 in the '
                         '[EXEC] line is the correlator magnitude the firmware '
                         'thresholds at 0x0578')
    ap.add_argument('--watch-dm', default='',
                    help='comma-separated DM addresses to watch (logs reads '
                         'and the writer PC via [WATCH] dm r / dm w), each '
                         'optionally ADDR:LIMIT to log only the first LIMIT '
                         'events -- required for addresses a hung loop sweeps, '
                         'which can reach millions of touches per call')
    ap.add_argument('--watch-dm-writes', default='',
                    help='like --watch-dm but logs writes only ([WATCH] dm w '
                         'with the writer PC and registers). Use this for an '
                         'address a running loop rereads: a pointer written '
                         'five times and read millions of times gives nothing '
                         'under --watch-dm, because the reads spend the limit '
                         'first. Same ADDR[:LIMIT] syntax')
    ap.add_argument('--assert-dm-clean', default='',
                    help='LO:HI range of DM that must take no writes for the '
                         'life of the call; each word is write-watched once, '
                         'so every [WATCH] dm w line in the log is a failure '
                         'and names the writer. Append @OVERLAY to arm only '
                         'once that page is resident, which low DM needs: it '
                         'is legitimately cleared once per call by PM 0x3738. '
                         'Use 0x0061:0x0241@0x0261 for the bulk worker sweep '
                         '(Session 114z). Insert :BUDGET as LO:HI:BUDGET to '
                         'log more than one write per address, which turns the '
                         'assertion into an ownership survey of the range '
                         '(Session 115f). Pair @OVERLAY with '
                         'EICON_WATCH_AFTER=<seconds> on any question about a '
                         'received signal: residency is not the same thing as '
                         'the page having something to look at, and a budget '
                         'armed at the switch instant can spend itself on a '
                         'silent line (Session 252)')
    ap.add_argument('--pc-histogram', type=Path, default=None,
                    help='write per-PC execution counts for the call to this '
                         'TSV (pc, opcode, executions, disassembly) and print '
                         'the top 20; costs no log volume, unlike --watch-exec')
    ap.add_argument('--pc-histogram-from', default='',
                    help='zero the counters when this overlay becomes resident '
                         '(e.g. 0x0261), so the histogram covers one page\'s '
                         'residency instead of the whole call')
    ap.add_argument('--pc-histogram-state', default='',
                    metavar='TRNPROGRESS',
                    help='gate the histogram on a TrnProgress value instead of '
                         'an overlay: clear the counters on entry to that '
                         'state and read them out on exit, so the dump is that '
                         "state's residency alone and nothing else. A state "
                         'entered several times contributes every visit. Use '
                         'this rather than --pc-histogram-from when the '
                         'overlay stays resident for the whole call, which on '
                         'page 14 it does')
    ap.add_argument('--preboot', action='store_true',
                    help='boot a card at startup and keep one booted between '
                         'calls, instead of booting inside the answer path. '
                         'The card is not clocked while it waits -- the ADSP '
                         'only advances on the sample clock -- so the '
                         'emulated timeline is unchanged and only the '
                         'wall-clock cost moves. Each call still consumes its '
                         'card and the next one is booted fresh, so no '
                         'firmware state crosses a call boundary')
    ap.add_argument('--init-info-detector-at-24', action='store_true',
                    help='diagnostic: invoke firmware PM 0x2602 at INFO state 0x24')
    ap.add_argument('-v', '--verbose', action='store_true')
    args = ap.parse_args()
    if args.bri_kernel_dispatch and (args.native_mips or args.kernel_dispatch
                                    or args.firmware_set != 'pri117'):
        ap.error('--bri-kernel-dispatch uses its own BRI firmware; '
                 'omit --native-mips, --kernel-dispatch and --firmware-set')
    if args.native_mips and args.firmware_set == 'analog109' and args.mips_image == Path('docs/firmware/te_dmlt.pm'):
        args.mips_image = Path('docs/firmware/build-109/te_dmlt.am')
    select_firmware_set(args.firmware_set)
    if (args.tx_prbs and not args.native_mips
            and not (PHASE3_ENGINE_BINARY or DIGITAL_PHASE3_ENGINE_BINARY)):
        ap.error('--tx-prbs/--tx-v42 require --native-mips or a reactive '
                 'V.90 bearer engine')
    if args.tx_v42bis and not args.tx_v42:
        ap.error('--tx-v42bis requires --tx-v42')
    if args.tx_v44 and not args.tx_v42:
        ap.error('--tx-v44 requires --tx-v42')
    if args.at and not args.v42_pty:
        ap.error('--at requires --v42-pty')
    ppp_config = None
    ppp_pool = None
    ppp_network = None
    if args.ppp_tun and not (args.ppp or args.ppp_client):
        ap.error('--ppp-tun requires --ppp')
    if args.ppp_ping and not args.ppp_client:
        # The server end has a network attached and would re-originate the
        # datagram as a host socket, which tests the NAT rather than the link.
        ap.error('--ppp-ping requires --ppp-client: the ping has to start at '
                 'the dial-in end for the round trip to cross the modem link')
    if args.analog_sport_history and not (args.kernel_dispatch and args.firmware_set == 'analog109' and not args.native_mips):
        ap.error('--analog-sport-history requires the Analog kernel-dispatch backend')
    if args.experimental_data_rx_resume:
        from data_rx_resume import configuration_supported
        if not configuration_supported(args, os.environ):
            ap.error('--experimental-data-rx-resume requires localhost real-time V.34 PPP, native DSP, and --media-trace-dir')
    if args.producer_detail:
        args.producer_profile = True
    if args.producer_profile and args.media_trace_dir is None:
        ap.error('--producer-profile requires --media-trace-dir')
    if args.qualification_producer_pause is not None and args.ppp_qualify is None:
        ap.error('--qualification-producer-pause requires --ppp-qualify')
    if args.ppp_qualify is not None:
        if not args.ppp_client or args.ppp_ping or args.ppp_file_upload or args.ppp_tcp_upload:
            ap.error('--ppp-qualify requires --ppp-client and exclusive application ownership')
        if not args.ppp_qualify.is_file():
            ap.error(f'--ppp-qualify does not exist: {args.ppp_qualify}')
    if args.ppp_file_upload is not None:
        if not args.ppp_client:
            ap.error('--ppp-file-upload requires --ppp-client')
        if not args.ppp_file_upload.is_file():
            ap.error(f'--ppp-file-upload does not exist: {args.ppp_file_upload}')
    if args.ppp_tcp_upload is not None:
        if not args.ppp_client:
            ap.error('--ppp-tcp-upload requires --ppp-client')
        if not args.ppp_tcp_upload.is_file():
            ap.error(f'--ppp-tcp-upload does not exist: {args.ppp_tcp_upload}')
    if args.ppp_ping_count < 1:
        ap.error('--ppp-ping-count must be at least 1')
    if args.ppp or args.ppp_client:
        if not args.tx_v42:
            ap.error('--ppp requires --tx-v42: PPP needs the error-corrected '
                     'link, not the raw data pump')
        if args.v42_pty:
            ap.error('--ppp and --v42-pty both claim the V.42 link; use one')
        from ppp import AddressPool, PppConfig
        try:
            ppp_echo_interval = float(os.environ.get(
                'EICON_PPP_ECHO_INTERVAL', '20'))
        except ValueError:
            ppp_echo_interval = 20.0
        try:
            ppp_echo_failures = max(1, int(os.environ.get(
                'EICON_PPP_ECHO_FAILURES', '3'), 0))
        except ValueError:
            ppp_echo_failures = 3
        try:
            ppp_max_restarts = max(1, int(os.environ.get(
                'EICON_PPP_MAX_RESTARTS', '10'), 0))
        except ValueError:
            ppp_max_restarts = 10
        try:
            ppp_restart_timeout = max(0.1, float(os.environ.get(
                'EICON_PPP_RESTART_TIMEOUT', '3')))
        except ValueError:
            ppp_restart_timeout = 3.0
        dns = [part.strip() for part in args.ppp_dns.split(',') if part.strip()]
        dns = (dns + dns)[:2] if dns else [args.ppp_local] * 2
        peer_address = args.ppp_peer
        if not args.ppp_client and not peer_address:
            try:
                # Reserve this end's address so the pool cannot issue it to a
                # caller, which would be a silent address conflict on the link.
                ppp_pool = AddressPool(args.ppp_pool, reserve=(args.ppp_local,))
            except ValueError as exc:
                ap.error(f'--ppp-pool: {exc}')
            if args.ppp_local not in ppp_pool:
                print(f'[ppp] note: {args.ppp_local} is outside '
                      f'{args.ppp_pool}; callers will be on a different '
                      'prefix from this end')
            peer_address = args.ppp_local    # replaced per call from the pool
        ppp_config = PppConfig(
            role='client' if args.ppp_client else 'server',
            # The client asks to be assigned an address; only the server has
            # one to offer.
            local_address='0.0.0.0' if args.ppp_client else args.ppp_local,
            peer_address=peer_address,
            dns=tuple(dns),
            auth=None if (args.ppp_auth == 'none' or args.ppp_client)
                 else args.ppp_auth,
            secrets={args.ppp_user: args.ppp_password},
            username=args.ppp_user, password=args.ppp_password,
            echo_interval=max(0.0, ppp_echo_interval),
            echo_failures=ppp_echo_failures,
            max_restarts=ppp_max_restarts,
            restart_timeout=ppp_restart_timeout,
            icmp_echo=not args.ppp_client,
            trace=args.ppp_trace)
        if args.ppp_tun:
            from tun import TunBridge, TunDevice, TunError
            device = TunDevice(name=args.ppp_tun_name)
            try:
                device.open()
                # The pool prefix is routed to the interface, so any address
                # the pool later assigns is already reachable; the
                # point-to-point peer is only there to satisfy ifconfig.
                device.configure(args.ppp_local,
                                 ppp_pool.preview() if ppp_pool
                                 else args.ppp_peer,
                                 routes=(args.ppp_pool,))
            except TunError as exc:
                device.close()
                ap.error(f'--ppp-tun: {exc}')
            except Exception:
                device.close()
                raise
            print(f'[ppp] {device.name} up: {args.ppp_local}, '
                  f'{args.ppp_pool} routed to it')
            ppp_network = TunBridge(device)
        elif not args.ppp_no_network and not args.ppp_client:
            from usernet import UserNetwork
            # The gateway address must be known here: whatever --ppp-dns
            # advertises defaults to it, and a query to it is answered by the
            # NAT's proxy rather than sent to an address nothing routes to.
            ppp_network = UserNetwork(local_address=args.ppp_local)
            print('[ppp] userspace NAT: TCP, UDP and ICMP echo are '
                  're-originated as host sockets. No root, nothing routed')
    if args.pc_histogram_from and not args.pc_histogram:
        ap.error('--pc-histogram-from requires --pc-histogram')
    if args.pc_histogram_state and not args.pc_histogram:
        ap.error('--pc-histogram-state requires --pc-histogram')
    if args.pc_histogram_state and args.pc_histogram_from:
        # The overlay clear would land inside a state visit and silently
        # discard part of it; the two gates cannot both own the counters.
        ap.error('--pc-histogram-state and --pc-histogram-from are exclusive')
    endpoint = EiconSipEndpoint(args.bind, args.sip_port, args.rtp_port,
                                args.advertise, args.verbose,
                                args.capture_prefix, args.law, args.registrar,
                                args.username, args.password, args.rx_guard_ms,
                                args.force_info_after_v8, args.kernel_dispatch,
                                args.init_info_detector_at_24,
                                tuple((int(field.split(':')[0], 0),
                                       int(field.split(':')[1], 0)
                                       if ':' in field else 0)
                                      for field in args.watch_exec.split(',')
                                      if field.strip()),
                                tuple((int(field.split(':')[0], 0),
                                       int(field.split(':')[1], 0)
                                       if ':' in field else 0)
                                      for field in args.watch_dm.split(',')
                                      if field.strip()),
                                (_parse_dm_assertion(args.assert_dm_clean)
                                 if args.assert_dm_clean else None),
                                args.pc_histogram,
                                (int(args.pc_histogram_from, 0)
                                 if args.pc_histogram_from else None),
                                {int(pair.split(':')[0], 0): int(pair.split(':')[1], 0)
                                 for pair in args.info_action.split(',')
                                 if pair.strip()},
                                {int(pair.split(':')[0], 0): int(pair.split(':')[1], 0)
                                 for pair in args.db_word.split(',')
                                 if pair.strip()},
                                args.native_mips, args.tx_prbs, args.tx_v42,
                                args.tx_v42bis, args.tx_v44,
                                args.mips_kernel, args.mips_tikrnl, args.mips_image,
                                args.mips_combifile, args.trace_v90d_state,
                                args.trace_v90a_state,
                                args.trace_retrain,
                                args.prime_v90d_bulk_cursor,
                                args.native_bearer_activation,
                                args.trace_file, args.rx_jitter_ms,
                                args.rx_hold_ms, args.rx_depth_ms,
                                args.catchup_quanta, args.tick_budget_ms,
                                args.tx_buffer_ms,
                                args.mips_interval, realtime=args.realtime, v42_pty=args.v42_pty,
                                at_terminal=args.at,
                                ppp_config=ppp_config, ppp_pool=ppp_pool,
                                ppp_network=ppp_network,
                                ppp_ping=args.ppp_ping,
                                ppp_ping_count=args.ppp_ping_count,
                                media_trace_dir=args.media_trace_dir,
                                ppp_qualify=args.ppp_qualify,
                                ppp_file_upload=args.ppp_file_upload,
                                ppp_file_host=args.ppp_file_host,
                                ppp_file_port=args.ppp_file_port,
                                ppp_tcp_upload=args.ppp_tcp_upload,
                                ppp_tcp_host=args.ppp_tcp_host,
                                ppp_tcp_port=args.ppp_tcp_port,
                                data_tx_buffer_ms=args.data_tx_buffer_ms,
                                rtp_packet_ms=args.rtp_packet_ms,
                                ring_seconds=args.ring_seconds,
                                setup_gap_ms=args.setup_gap_ms,
                                modem_role=args.modem_role,
                                originate_line_ready=args.originate_line_ready,
                                originate_v8=args.originate_v8,
                                dial_number=args.dial or '',
                                dial_target=args.dial_target or '',
                                preboot=args.preboot,
                                pc_histogram_state=(
                                    int(args.pc_histogram_state, 0)
                                    if args.pc_histogram_state else None),
                                watch_dm_writes=tuple(
                                    (int(field.split(':')[0], 0),
                                     int(field.split(':')[1], 0)
                                     if ':' in field else 0)
                                    for field in args.watch_dm_writes.split(',')
                                    if field.strip()),
                                analog_codec_rate=args.analog_codec_rate,
                                bri_kernel_dispatch=args.bri_kernel_dispatch)
    endpoint.experimental_data_rx_resume = args.experimental_data_rx_resume
    endpoint.analog_sport_history = args.analog_sport_history
    endpoint.producer_detail_enabled = args.producer_detail
    endpoint.producer_profile_enabled = args.producer_profile
    if args.qualification_producer_pause is not None:
        from producer_pause import ProducerPause
        endpoint.qualification_producer_pause = ProducerPause(args.qualification_producer_pause)
    signal.signal(signal.SIGINT, lambda *_: setattr(endpoint, 'running', False))
    signal.signal(signal.SIGTERM, lambda *_: setattr(endpoint, 'running', False))
    try:
        endpoint.run()
    finally:
        producer_pause = getattr(endpoint, 'qualification_producer_pause', None)
        if producer_pause is not None:
            producer_pause.close()
        if ppp_network is not None:
            print(f'[ppp] {ppp_network.summary()}')
            # For a tun this takes the interface and its route with it, so a
            # run that ends does not leave a dead utun and a route to nowhere;
            # for the userspace NAT it closes every flow's socket.
            closer = getattr(ppp_network, 'device', ppp_network)
            closer.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
