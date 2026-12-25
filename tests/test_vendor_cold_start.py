"""Opt-in ``of135i load --vendor-start`` / ``Scanner.vendor_cold_start()``.

On a cold scanner: the vendor's register table and ONE app-start jog,
instead of three homing rounds plus that jog. EXPERIMENTAL: unverified on
hardware. Offline logic against fake devices: no USB, no scanner.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_safety import (FakeUsbDevice, _cli, fast_time, make_scanner,  # noqa: E402
                         vendor_like_load_status)

from of135i import loadflow, tables_load  # noqa: E402
from of135i.device import Scanner  # noqa: E402
from of135i.safety import (OperationNotAllowedError, SessionState,  # noqa: E402
                           StrictPollTimeoutError)


def _writes(fake):
    return [(w.get("wv"), w.get("wi"), w["data"]) for w in fake.wire_log
            if w["t"] in ("cw", "bo")]


def _table_writes(*phases):
    return [(o.wv, o.wi, o.data) if o.kind == "cw" else (None, None, o.data)
            for p in phases for o in p.ops if o.kind in ("cw", "bo")]


def _run_load(monkeypatch, fake, ask=lambda p: "", **kw):
    monkeypatch.setattr(Scanner, "open", staticmethod(lambda: make_scanner(fake)))
    with fast_time():
        return loadflow.run(ask=ask, **kw)


def test_sends_exactly_the_open_table_and_one_jog():
    fake = FakeUsbDevice(reg01=0x00)
    s = make_scanner(fake)
    with fast_time():
        s.vendor_cold_start()
    assert fake.pulses == 3
    assert _writes(fake) == _table_writes(tables_load.OPEN, tables_load.JOG)
    assert s.session.state is SessionState.ARMED and s.session.cold_init_done


def test_cold_load_makes_three_moves_before_the_reinsert_prompt(monkeypatch):
    seen = {}
    for vendor in (False, True):
        fake = FakeUsbDevice(reg01=0x00)

        def ask(prompt, fake=fake, vendor=vendor):
            seen[vendor] = fake.pulses
            vendor_like_load_status(fake, pulses_before=fake.pulses)
            return ""
        fake_rc = _run_load(monkeypatch, fake, ask=ask, vendor_start=vendor)
        assert fake_rc == 0
        assert fake.pulses == seen[vendor] + 2      # the load itself: feed, traverse
    assert seen == {False: 12, True: 3}


def test_idle_scanner_is_unchanged_by_the_flag(monkeypatch):
    logs = []
    for vendor in (False, True):
        fake = FakeUsbDevice(reg01=0x22)

        def ask(prompt, fake=fake):
            vendor_like_load_status(fake, pulses_before=fake.pulses)
            return ""
        assert _run_load(monkeypatch, fake, ask=ask, vendor_start=vendor) == 0
        logs.append(_writes(fake))
    assert logs[0] == logs[1]


def test_sensor_clear_after_the_table_stops_before_any_move():
    fake = FakeUsbDevice(reg01=0x00)
    fake.status_high = 0xD0
    s = make_scanner(fake)
    with fast_time(), pytest.raises(OperationNotAllowedError, match="No motor move"):
        s.vendor_cold_start()
    assert fake.pulses == 0
    assert s.session.state is SessionState.FAILED


def test_a_move_that_does_not_complete_stops_the_jog():
    fake = FakeUsbDevice(reg01=0x00)
    fake.status_high = lambda f: 0xD9 if f.pulses else 0xD8   # motor never stops
    s = make_scanner(fake)
    with fast_time(), pytest.raises(StrictPollTimeoutError):
        s.vendor_cold_start()
    assert fake.pulses == 1
    assert s.session.state is SessionState.FAILED and not s.session.cold_init_done


def test_refused_on_a_scanner_that_is_not_cold():
    fake = FakeUsbDevice(reg01=0x22)
    s = make_scanner(fake)
    with pytest.raises(OperationNotAllowedError, match="cold"):
        s.vendor_cold_start()
    assert fake.out_count == 0


@pytest.mark.parametrize("kw", [{"release_only": True}, {"double_jog": True},
                                {"next_strip": True}, {"cold_homing_rounds": 1}])
def test_not_combined_with_other_modes(monkeypatch, kw):
    opened = []
    monkeypatch.setattr(Scanner, "open", staticmethod(lambda: opened.append(1)))
    with pytest.raises(ValueError, match="vendor_start"):
        loadflow.run(ask=lambda p: "", vendor_start=True, **kw)
    assert opened == []


def test_cli_passes_the_flag_and_defaults_off(monkeypatch):
    seen = []
    monkeypatch.setattr(loadflow, "run", lambda ask=input, **kw: seen.append(kw) or 0)
    assert _cli(["load"])[0] == 0 and _cli(["load", "--vendor-start"])[0] == 0
    assert [k["vendor_start"] for k in seen] == [False, True]
    assert _cli(["load", "--vendor-start", "--release"])[0] == 2
    assert len(seen) == 2
