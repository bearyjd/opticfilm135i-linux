"""No park sends the vendor's scan counter writes, on any path.

Every captured PARK table ends with two control writes with wValue 0x8b
(wIndex 0x0b an address, wIndex 0x0f two data bytes): the vendor's scan
counter in the scanner's serial flash (Scanner._park()). Replaying them
writes a stale count to the user's scanner, so nothing here may send them:

  - every table module that holds them is a known PARK table, and nothing
    else in any table writes flash data (found by listing the package, so a
    new table is covered without editing this file);
  - every PARK table in both park modes, on its own;
  - whole flows on the wire: strip frames, slides, sweeps, load, cold start,
    eject;
  - the error paths: a park cut off at every one of its transfers, a park
    whose waits never complete, a scan that fails before its park;
  - the SANE backend's generated park programs, and tools/replay_trace.py.

Pure offline logic: no USB, no scanner.
"""
from __future__ import annotations

import gzip
import importlib
import json
import os
import pkgutil
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for _p in (str(REPO / "tools"), str(REPO / "tests"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import of135i  # noqa: E402
from of135i import cli, safety, tables, tables_ir, usbio  # noqa: E402
from of135i.device import SUPPORTED_DPIS  # noqa: E402
from test_safety import (FakeUsbDevice, _cal_buffers, _usb_error, _usb_timeout,  # noqa: E402
                         fast_time, make_scanner, vendor_like_load_status)

FLASH, FLASH_ADDRESS, FLASH_DATA = 0x008B, 0x000B, 0x000F
TABLE_MODULES = [importlib.import_module(f"of135i.{m.name}")
                 for m in pkgutil.iter_modules(of135i.__path__) if m.name.startswith("tables")]
PARK_MODES = next(tuple(a.choices) for sub in cli.build_parser()._subparsers._group_actions
                  for a in sub.choices["scan"]._actions if "--park" in a.option_strings)
PARK_TABLES = [m for m in TABLE_MODULES if hasattr(m, "PARK")]
SHORT = [m.__name__.rpartition(".")[2] for m in PARK_TABLES]


def _phases(mod):
    seen = {}
    for value in vars(mod).values():
        for ph in (value if isinstance(value, (list, tuple)) else [value]):
            if hasattr(ph, "ops") and hasattr(ph, "name"):
                seen[id(ph)] = ph
    return list(seen.values())


def _flash_writes(wire_log):
    return [e for e in wire_log if e["t"] == "cw" and e["wv"] == FLASH and e["br"] == 0x04]


def _assert_no_counter(wire_log, label):
    bad = [e for e in _flash_writes(wire_log) if e["wi"] == FLASH_DATA]
    assert bad == [], (label, bad)


# ------------------------------------------------------------ the tables


def test_the_counter_writes_are_only_in_the_known_park_tables():
    assert sorted(SHORT) == ["tables", "tables_dpi1200", "tables_dpi2400",
                             "tables_dpi600", "tables_dpi7200", "tables_ir"]
    for mod in TABLE_MODULES:
        for ph in _phases(mod):
            writes = [op.wi for op in ph.ops
                      if op.kind == "cw" and op.br == 0x04 and op.wv == FLASH]
            if ph.name == "park":
                # The capture data itself is kept: this is what must not be sent.
                assert writes == [FLASH_ADDRESS, FLASH_DATA], mod.__name__
            else:
                assert FLASH_DATA not in writes, (mod.__name__, ph.name)


# ----------------------------------------------------- the park, on its own


def _park(mod, mode, fault=None, status_high=0xE8, reg35=0xFB):
    """One park on its own. The defaults are a park that completes: reg
    0x35 bit 0x40 set (wait A) and the parked status class (wait B)."""
    fake = FakeUsbDevice(reg01=0x22, fault=fault)
    fake.status_high = status_high
    fake.regs[0x35] = reg35
    s = make_scanner(fake)
    s.park_mode = mode
    error = None
    with fast_time():
        try:
            with s._operation("scan"):
                s._park(mod, ir=mod is not tables)
        except (safety.SafetyError, usbio.Of135iError, OSError) as e:
            error = e
    return fake, s, error


@pytest.mark.parametrize("mode", PARK_MODES)
@pytest.mark.parametrize("mod", PARK_TABLES, ids=SHORT)
def test_no_table_parks_with_a_counter_write(mod, mode):
    fake, _, error = _park(mod, mode)
    assert error is None, error
    assert fake.pulses or fake.out_count > 5         # the park did run
    assert [e for e in fake.wire_log if e["t"] == "cw" and e["wv"] == FLASH] == []


@pytest.mark.parametrize("mode", PARK_MODES)
@pytest.mark.parametrize("mod", PARK_TABLES, ids=SHORT)
def test_a_park_cut_off_at_any_transfer_sends_no_counter_write(mod, mode):
    whole, _, error = _park(mod, mode)
    assert error is None and len(whole.wire_log) > 15, error
    for k in range(len(whole.wire_log)):
        n = {"i": 0}

        def fault(_ev, k=k, n=n):
            n["i"] += 1
            # the operation's own start-state read is transfer 0
            return _usb_error() if n["i"] == k + 1 else None
        fake, s, error = _park(mod, mode, fault=fault)
        assert error is not None, (mod.__name__, mode, k)
        assert len(fake.wire_log) <= k, "something was sent after the failure"
        _assert_no_counter(fake.wire_log, (mod.__name__, mode, k))


@pytest.mark.parametrize("stuck", ({"reg35": 0xBB}, {"status_high": 0xA9}),
                         ids=("wait-a", "wait-b"))
@pytest.mark.parametrize("mod", PARK_TABLES, ids=SHORT)
def test_a_park_that_never_completes_sends_no_counter_write(mod, stuck):
    fake, s, error = _park(mod, "semantic", **stuck)
    assert isinstance(error, safety.StrictPollTimeoutError), error
    assert s.session.state is safety.SessionState.FAILED
    _assert_no_counter(fake.wire_log, mod.__name__)


# -------------------------------------------------------------- whole flows


def _flow(run, mode="semantic", **kw):
    fake = FakeUsbDevice(reg01=0x22, cal_buffers=_cal_buffers(), **kw)
    s = make_scanner(fake)
    s.park_mode = mode
    with fast_time():
        run(s)
    return fake


SCANS = [(dpi, ir, slide) for dpi in SUPPORTED_DPIS for ir in (False, True)
         for slide in (False, True) if not (slide and dpi == 3600 and not ir)]


@pytest.mark.parametrize("mode", PARK_MODES)
@pytest.mark.parametrize("dpi,ir,slide", SCANS)
def test_no_scan_sends_a_counter_write(dpi, ir, slide, mode):
    parked = []

    def run(s):
        s._park = lambda t, ir=False, real=s._park: (parked.append(t), real(t, ir=ir))[1]
        s.initialize(ir=ir or dpi != 3600, dpi=dpi)
        s.scan(frame=4 if slide else 1, ir=ir, dpi=dpi, slide=slide)
    fake = _flow(run, mode)
    assert len(parked) == 1
    _assert_no_counter(fake.wire_log, (dpi, ir, slide, mode))


@pytest.mark.parametrize("mode", PARK_MODES)
@pytest.mark.parametrize("dpi", SUPPORTED_DPIS)
def test_no_sweep_sends_a_counter_write(dpi, mode):
    def run(s):
        s.initialize(ir=True, dpi=dpi)
        s.sweep(1, 2, dpi=dpi, sink=lambda _b: None)
    _assert_no_counter(_flow(run, mode).wire_log, (dpi, mode))


@pytest.mark.parametrize("mode", PARK_MODES)
def test_the_withdrawn_plain_sweep_sends_no_counter_write(mode):
    def run(s):
        s.initialize()
        with s._operation("sweep"):
            s._sweep_plain(1, 2, overscan_mm=0.75, sink=lambda _b: None)
    _assert_no_counter(_flow(run, mode).wire_log, mode)


def test_load_cold_start_and_eject_send_no_counter_write():
    # These do set a flash READ address (wIndex 0x0b); no flash data.
    fake = FakeUsbDevice(reg01=0x00)
    vendor_like_load_status(fake, jog=True, pulses_before=9)
    s = make_scanner(fake)
    with fast_time():
        s.initialize(prep=False)
        s.jog_magazine()
        s.load_magazine()
    assert {e["wi"] for e in _flash_writes(fake.wire_log)} >= {FLASH_ADDRESS}
    _assert_no_counter(fake.wire_log, "cold load")
    _assert_no_counter(_flow(lambda s: s.eject()).wire_log, "eject")


@pytest.mark.parametrize("ir", (False, True))
def test_a_failed_scan_sends_no_park_and_no_counter_write(ir):
    n = {"bulk": 0}

    def fault(ev):
        n["bulk"] += ev["kind"] == "bulk_in"
        return _usb_timeout() if n["bulk"] == 300 else None
    fake = FakeUsbDevice(reg01=0x22, cal_buffers=_cal_buffers(), fault=fault)
    s = make_scanner(fake)
    with fast_time():
        s.initialize(ir=ir)
        with pytest.raises(Exception):
            s.scan(frame=1, ir=ir)
        sent = fake.out_count
        for again in (s.eject, lambda: s.park_semantic(tables_ir if ir else tables),
                      lambda: s.initialize(ir=ir)):
            with pytest.raises(safety.SafetyError):
                again()
    assert fake.out_count == sent, "a failed session sent something"
    _assert_no_counter(fake.wire_log, ir)


# -------------------------------------------------------- SANE and the tools


def test_the_sane_tables_hold_no_counter_write():
    text = (REPO / "sane" / "gl126_tables.cpp").read_text()
    writes = re.findall(r"OpKind::(?:Write|\w*Write\w*),\s*0x04,\s*0x008b,\s*(0x[0-9a-f]+)", text)
    assert writes and set(writes) == {"0x0009", "0x000b"}, set(writes)   # flash reads
    parks = re.findall(r"(\w+_PARK_OPS)\[\d+\]\s*=\s*\{(.*?)\n\};", text, re.S)
    assert len(parks) == 6, [name for name, _ in parks]
    for name, body in parks:
        assert "OpKind::" in body and "0x008b" not in body, name


def test_the_sane_generator_builds_parks_without_the_counter():
    import gen_sane_tables
    for mod in PARK_TABLES:
        entries = gen_sane_tables.build_park_program(mod.PARK)
        assert entries and all(e.value != FLASH for e in entries), mod.__name__


@pytest.mark.parametrize("trace", sorted(p.name for p in (REPO / "traces").glob("*.gz")))
def test_a_trace_replay_leaves_the_counter_writes_out(trace):
    import replay_trace
    with gzip.open(REPO / "traces" / trace, "rt") as f:
        ops = json.load(f)
    skip = replay_trace.scan_counter_writes(ops)
    flash = {i: op["wi"] for i, op in enumerate(ops)
             if op["t"] == "cw" and op["br"] == 0x04 and op["wv"] == FLASH}
    data = [i for i, wi in flash.items() if wi == FLASH_DATA]
    assert set(data) <= skip and len(skip) == 2 * len(data)
    assert all(flash[i] in (FLASH_ADDRESS, FLASH_DATA) for i in skip)
    # what is kept of 0x0b only addresses a flash read
    for i in (i for i, wi in flash.items() if wi == FLASH_ADDRESS and i not in skip):
        after = [op for op in ops[i + 1:i + 4] if op["t"] == "cr" and op["wv"] == 0x008A]
        assert after, (trace, i)
