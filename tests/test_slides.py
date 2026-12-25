#!/usr/bin/env python3
"""Offline tests for the mounted-slide scan path and the opt-in dark_b
fallback (docs/slide-scanning.md).

Plain asserts, no pytest dependency. Run with:
    PYTHONPATH=. python3 tests/test_slides.py

Slides: the geometry (holder.SLIDE_FIDUCIAL / slide_dual_geometry) is the
strip path's own dual geometry with a different fiducial model, so these
pin (a) the documented arithmetic, (b) the per-profile FEEDL grid, (c) the
refusals before any hardware activity, (d) the device wiring (same phases,
slide FEEDL/line count), and (e) the CLI contract: -f<N> naming, the full
overscan pair as the product, no coverage verdict, exit 0.

dark_b fallback: strict (default) is unchanged and fails closed; the
opt-in "default" mode substitutes calibrate._OFFSET_DEFAULT only in the
residual-and-nothing-healthy case, and records it -- also on a later frame
that reuses the cached calibration.

Then upstream's form of the same path (issue #70 step 1): `scan --holder
slide` maps --frame/--frames to openings 1-4, refuses plain 3600,
--film 110 and --positive before the device opens, and writes the full
overscan frame(s) with a slide sidecar and an IR-keyed coverage verdict.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

from of135i import calibrate, holder, image, safety, tables
from of135i.device import Scanner, dual_tables

DPIS = (600, 1200, 2400, 3600, 7200)
MM = holder.MM_PER_UNIT


def _slide_geom(slide, dpi, overscan=holder.SLIDE_OVERSCAN_MM, offset_mm=0.0):
    t = dual_tables(dpi)
    return holder.slide_dual_geometry(
        slide, dpi=dpi, lines_per_chunk=t.LINES_PER_CHUNK,
        colour_crop_lines=image.align_shift(dpi),
        default_wire_lines=t.DEFAULT_LINES, overscan_mm=overscan,
        offset_mm=offset_mm)


def _strip_geom(frame, dpi, overscan=holder.OVERSCAN_MM):
    t = dual_tables(dpi)
    return holder.dual_overscan_geometry(
        frame, dpi=dpi, lines_per_chunk=t.LINES_PER_CHUNK,
        colour_crop_lines=image.align_shift(dpi),
        default_wire_lines=t.DEFAULT_LINES, overscan_mm=overscan)


def _raises(exc, fn, *a, **k):
    try:
        fn(*a, **k)
    except exc as e:
        return e
    raise AssertionError(f"expected {exc.__name__}")


# --------------------------------------------------------------- geometry


def test_slide_model_matches_documented_numbers():
    """The 600-dual anchor K is the table module's; strip frame 1 maps to
    Test 84's FEEDL 6519; the slide openings land on 23.5 + (n-1) x 62.6
    mm in Test 84's coordinate; the shift from strip frame 1 is -0.248."""
    t600 = dual_tables(600)
    k =t600.DEFAULT_LINES * ((7200 // 600) / 2) / 2
    assert holder.DUAL600_START_ANCHOR_HWDPI == k == 5292, k
    g, _ = _strip_geom(1, 600)
    assert g.feedl == 6519, g.feedl          # Test 84's frame-1 ledger value
    assert abs(holder.SLIDE_SHIFT_MM - (-0.248)) < 0.001, holder.SLIDE_SHIFT_MM
    for n, start in enumerate((23.5, 86.1, 148.7, 211.3), start=1):
        lead = holder.SLIDE_FIDUCIAL.leading_hwdpi(n)
        got = (lead + holder.DUAL600_START_ANCHOR_HWDPI) * MM
        assert abs(got - start) < 0.01, (n, got, start)
        trail = holder.SLIDE_FIDUCIAL.trailing_hwdpi(n)
        assert abs((trail - lead) * MM - holder.SLIDE_OPENING_MM) < 1e-9
    # Test 84's measured openings 2-4 (86.12 / 148.68 / 211.35): within
    # 0.06 mm of the model.
    for n, meas in ((2, 86.12), (3, 148.68), (4, 211.35)):
        got = (holder.SLIDE_FIDUCIAL.leading_hwdpi(n)
               + holder.DUAL600_START_ANCHOR_HWDPI) * MM
        assert abs(got - meas) < 0.06, (n, got, meas)
    assert holder.SLIDE.frames == 4 and holder.SLIDE_OVERSCAN_MM == 1.5
    print("test_slide_model_matches_documented_numbers OK")


def test_slide_feedl_grid_every_profile():
    """FEEDL(N) = FEEDL(1) + (N-1) x 17744.88 (+-1 rounding) on every
    profile; the window covers the 38.05 mm opening plus the overscan on
    both sides; registers and parity as for strips."""
    for dpi in DPIS:
        t = dual_tables(dpi)
        over = holder.SLIDE_OVERSCAN_MM
        g1, _ = _slide_geom(1, dpi, over)
        for n in range(1, 5):
            g, wire = _slide_geom(n, dpi, over)
            want = g1.feedl + (n - 1) * holder.SLIDE_PITCH_HWDPI
            assert abs(g.feedl - want) <= 1, (dpi, n, g.feedl, want)
            assert g.leading_margin_mm == over, (dpi, n)
            assert g.trailing_margin_mm >= over - 1e-9, (dpi, n, g.trailing_margin_mm)
            span_mm = g.delivered_lines * (7200 // dpi) * MM
            assert span_mm >= holder.SLIDE_OPENING_MM + 2 * over - 1e-9, (dpi, n, span_mm)
            assert wire == g.chunks * t.LINES_PER_CHUNK and wire % 2 == 0
            assert g.feedl + wire * (7200 // dpi) / 2 <= holder.FEEDL_CEILING, (dpi, n)
    print("test_slide_feedl_grid_every_profile OK")


#: docs/slide-scanning.md's table at the default overscan: per profile,
#: slide -> (commanded FEEDL, FEEDL + wire travel).
_DEFAULT_LEDGER = {
    600: {1: (6236, 17996), 2: (23981, 35741), 3: (41726, 53486), 4: (59471, 71231)},
    1200: {1: (6272, 18080), 2: (24017, 35825), 3: (41762, 53570), 4: (59507, 71315)},
    2400: {1: (6260, 17948), 2: (24005, 35693), 3: (41750, 53438), 4: (59495, 71183)},
    3600: {1: (6255, 17951), 2: (24000, 35696), 3: (41745, 53441), 4: (59490, 71186)},
    7200: {1: (6256, 17944), 2: (24001, 35689), 3: (41746, 53434), 4: (59491, 71179)},
}


def test_slide_ledger_default_every_profile():
    """With the default overscan ALL four slides pass validation on every
    profile (600, 3600 and 7200 included), and the numbers are the ones
    quoted in docs/slide-scanning.md."""
    from of135i import cli
    for dpi, want in _DEFAULT_LEDGER.items():
        got = {}
        for n in range(1, 5):
            g, wire = _slide_geom(n, dpi)
            got[n] = (g.feedl, round(g.feedl + wire * (7200 // dpi) / 2))
            assert got[n][1] <= holder.FEEDL_CEILING
        assert got == want, (dpi, got)
        assert cli._validate_overscan(holder.SLIDE_OVERSCAN_MM, [1, 2, 3, 4],
                                      dpi=dpi, dual=True, slide=True) is None, dpi
    print("test_slide_ledger_default_every_profile OK")


def test_slide_geometry_refusals():
    """Slide numbers outside 1-4, and any window whose FEEDL + travel
    passes FEEDL_CEILING, are refused by the geometry itself."""
    for bad in (0, 5, 6):
        _raises(safety.FrameOutOfRangeError, _slide_geom, bad, 3600)
    # Explicit overscans whose FEEDL + travel passes 71490 at slide 4: at
    # 600 dual the 588-step chunk rounding makes 2.0 / 2.5 too much.
    for dpi, ov in ((600, 2.0), (600, 2.5), (1200, 2.5), (3600, 3.0), (7200, 3.0)):
        e = _raises(safety.FeedlOutOfRangeError, _slide_geom, 4, dpi, ov)
        assert e.ceiling == holder.FEEDL_CEILING
        _slide_geom(3, dpi, ov)                   # slide 3 is far inside
    # The strip path is untouched by the stricter slide-only check.
    for dpi in DPIS:
        for frame in range(1, 7):
            _strip_geom(frame, dpi)
    print("test_slide_geometry_refusals OK")


# ----------------------------------------------------------- device wiring


def _feedl_lines(runs):
    pos = next(inj for ph, inj in runs if ph.name == "position")
    scan_inj = next(inj for ph, inj in runs if ph.name == "scan")
    feedl = (pos["feedl_hi"][0] << 16) | (pos["feedl_mid"][0] << 8) | pos["feedl_lo"][0]
    lines = ((scan_inj["lines_top"][0] << 16)
             | (scan_inj["lines_hi"][0] << 8) | scan_inj["lines_lo"][0])
    return feedl, lines


def test_slide_wiring_same_phases_slide_geometry():
    """_scan_dual(slide=True) runs the SAME phase sequence as a strip
    frame and only the injected FEEDL / line count differ."""
    from tests.test_dual_overscan import _RecordingDualScanner
    for dpi in (600, 3600):
        t = dual_tables(dpi)
        over = 1.25 if dpi == 600 else 2.0     # explicit, non-default
        strip = _RecordingDualScanner(t)
        strip.s._scan_dual(t, frame=1)
        for n in (1, 2, 3):
            rec = _RecordingDualScanner(t)
            rec.s._scan_dual(t, frame=n, overscan_mm=over, slide=True)
            assert [p.name for p, _ in rec.runs] == [p.name for p, _ in strip.runs], dpi
            g, wire = _slide_geom(n, dpi, over)
            assert _feedl_lines(rec.runs) == (g.feedl, wire), (dpi, n)
            d = rec.s.last_diag
            assert d["slide"] == n and d["holder"] == "slide"
            assert d["overscan_mm"] == over and d["feedl"] == g.feedl
        # The strip record carries no slide keys (unchanged schema).
        assert "slide" not in strip.s.last_diag and "holder" not in strip.s.last_diag
        g, wire = _strip_geom(1, dpi)
        assert _feedl_lines(strip.runs) == (g.feedl, wire)
    print("test_slide_wiring_same_phases_slide_geometry OK")


def test_device_scan_slide_refusals_send_nothing():
    """scan(slide=True) on the plain profile, or with lines=, is refused
    before the operation: zero writes, session not failed."""
    from tests.test_calibrate import MockUsbIo
    s = Scanner(MockUsbIo({}))
    s._prepared_for_scan = True
    for kw in ({"slide": True},                                    # plain 3600
               {"slide": True, "ir": True, "lines": 196}):
        _raises(ValueError, s.scan, frame=1, **kw)
        assert s.session.writes == 0, s.session.writes
        assert s.session.state is not safety.SessionState.FAILED
    s.dark_fallback = "lenient"
    _raises(ValueError, s.scan, frame=1, ir=True)
    assert s.session.writes == 0
    print("test_device_scan_slide_refusals_send_nothing OK")


def test_line_count_encode_guard():
    """check_line_count, applied right before every line-count encode:
    rejects < 1 and > 24 bits, returns every valid value unchanged -- in
    particular every strip and slide geometry the driver can produce."""
    from of135i import device
    from of135i.usbio import Of135iError
    for bad in (0, -1, -490, 0x1000000):
        _raises(Of135iError, device.check_line_count, bad)
    for ok in (1, 98, 0xFFFFFF):
        assert device.check_line_count(ok) == ok
    for dpi in DPIS:
        for frame in range(1, 7):
            assert device.check_line_count(_strip_geom(frame, dpi)[1]) > 0
        for n in range(1, 5):
            assert device.check_line_count(_slide_geom(n, dpi)[1]) > 0
    for frame in range(1, 7):
        g = holder.overscan_geometry(
            frame, res_units_per_line=2, chunk_lines=tables.IMAGE_CHUNK_LINES,
            colour_crop_lines=image.align_shift(3600))
        n = tables.scan_lines_for_chunks(g.chunks)
        assert device.check_line_count(n) == n
    # The slide geometry itself refuses before a count could go negative.
    for ov in (-25, -1, 0, float("inf")):
        _raises(ValueError, _slide_geom, 1, 600, ov)
    print("test_line_count_encode_guard OK")


def test_device_scan_slide_geometry_refused_before_any_phase():
    """Public scan(): an invalid slide number or a window past the travel
    ceiling is refused BEFORE the operation -- no phase runs (no
    calibration command), zero writes, the session is not failed and the
    scanner stays prepared."""
    from tests.test_calibrate import MockUsbIo
    cases = [
        (safety.FrameOutOfRangeError, dict(frame=5, ir=True, slide=True)),
        (safety.FrameOutOfRangeError, dict(frame=0, dpi=600, slide=True)),
        (safety.FeedlOutOfRangeError, dict(frame=4, dpi=600, slide=True, overscan_mm=2.0)),
        (safety.FeedlOutOfRangeError, dict(frame=4, ir=True, slide=True, overscan_mm=3.0)),
        # non-positive / non-finite overscan: would clip the opening, or
        # (-25) give -490 wire lines that encode as 0xFFFE16
        (ValueError, dict(frame=1, dpi=600, slide=True, overscan_mm=-25)),
        (ValueError, dict(frame=1, dpi=600, slide=True, overscan_mm=-1)),
        (ValueError, dict(frame=1, dpi=600, slide=True, overscan_mm=0)),
        (ValueError, dict(frame=1, ir=True, slide=True, overscan_mm=-1)),
        (ValueError, dict(frame=1, ir=True, slide=True, overscan_mm=float("nan"))),
    ]
    for exc, kw in cases:
        s = Scanner(MockUsbIo({}))
        s._prepared_for_scan = True
        phases = []
        s._run_phase = lambda ph, **k: phases.append(ph.name) or [b""]  # type: ignore[method-assign]
        s._exec_ops = lambda ops: phases.append("exec") or [b""]       # type: ignore[method-assign]
        _raises(exc, s.scan, **kw)
        assert phases == [], (kw, phases)
        assert s.session.writes == 0, (kw, s.session.writes)
        assert s.session.state is not safety.SessionState.FAILED, (kw, s.session.state)
        assert s.session.failure is None, kw
        assert s._prepared_for_scan is True, kw
    print("test_device_scan_slide_geometry_refused_before_any_phase OK")


# ------------------------------------------------------------ CLI contract


def _cli_args(**kw):
    base = dict(dpi=3600, ir=True, frame=None, frames=None, slide=None, slides=None,
                overscan=None, positive=False, rotate=0, no_clean=True,
                no_diag=False, no_cal_data=True, eject=False, park="semantic",
                recalibrate=False, warmup_budget=None, film="135",
                placement=None, dark_fallback="strict", output=None)
    base.update(kw)
    return argparse.Namespace(**base)


def _forbid_session(body):
    raise AssertionError("the device was opened for a refused command")


def _run_cli(args, session=_forbid_session):
    from of135i import cli
    orig = cli._run_writing_session
    cli._run_writing_session = session
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli._cmd_scan(args)
    finally:
        cli._run_writing_session = orig
    return rc, out.getvalue(), err.getvalue()


def test_cli_slide_refusals_open_nothing():
    """Every bad slide request is a usage error (exit 2) with zero
    hardware activity: the device is never opened."""
    with tempfile.TemporaryDirectory() as d:
        o = os.path.join(d, "s.tiff")
        cases = [
            _cli_args(output=o, slides="1-4", frames="1-4"),       # exclusive
            _cli_args(output=o, slide=1, frame=1),
            _cli_args(output=o, slides="1-4", slide=2),
            _cli_args(output=o, slides="1-5"),                     # 4 openings
            _cli_args(output=o, slide=0),
            _cli_args(output=o, slides="1-4", ir=False),           # plain 3600
            _cli_args(output=o, slides="1-4", film="110"),
            _cli_args(output=o, slides="4", dpi=600, overscan=2.0),  # FEEDL+travel
            _cli_args(output=o, slides="1-4", dpi=7200, overscan=3.0),
            _cli_args(output=o, slides="1-4", overscan=3.0),       # slide 4 @ 3600
            _cli_args(output=o, slides="1", overscan=-1.0),
        ]
        for a in cases:
            rc, _, err = _run_cli(a)
            assert rc == 2, (vars(a), rc, err)
            assert err.startswith("error:"), err
        # ...and a valid 600 dpi slide 4 with a smaller overscan is accepted
        # up to the device (the forbidding session is what stops it here).
        a = _cli_args(output=o, slides="1-4", dpi=600)      # the default
        try:
            _run_cli(a)
        except AssertionError as e:
            assert "device was opened" in str(e)
        else:
            raise AssertionError("valid slide request did not reach the session")
    print("test_cli_slide_refusals_open_nothing OK")


def test_cli_derived_output_is_directory_refused():
    """A directory sitting at ANY derived output name (overscan, IR pair,
    diag, cal data, product) is refused before the device opens -- slide
    and strip scans alike."""
    names = ["s-f1.overscan.tiff", "s-f1-ir.overscan.tiff", "s-f1.diag.json",
             "s-f1.cal.npz", "s-f1.tiff", "s-f1-ir.tiff"]
    for name in names:
        for kw in ({"slides": "1-2"}, {"slide": 1}, {"frames": "1-2"}):
            with tempfile.TemporaryDirectory() as d:
                os.mkdir(os.path.join(d, name))
                a = _cli_args(output=os.path.join(d, "s.tiff"), **kw)
                rc, _, err = _run_cli(a)
                assert rc == 2 and "existing directory" in err, (name, kw, rc, err)
    with tempfile.TemporaryDirectory() as d:        # single --frame: bare names
        os.mkdir(os.path.join(d, "s.overscan.tiff"))
        rc, _, err = _run_cli(_cli_args(output=os.path.join(d, "s.tiff"), frame=1))
        assert rc == 2 and "existing directory" in err, err
    print("test_cli_derived_output_is_directory_refused OK")


class _FakeSlidesScanner:
    """Stands in for Scanner in the CLI body: records scan() calls and
    returns a small synthetic dual raw with a bright opening."""

    def __init__(self, scans):
        self.scans = scans
        self.park_mode = "semantic"
        self.recalibrate = False
        self.dark_fallback = "strict"
        self.warmup_budget_s = 60.0
        self.last_diag = None
        self.last_cal_data = None

    def check_start_state(self): pass
    def is_magazine_present(self): return True
    def initialize(self, ir, dpi): pass
    def eject(self): self.scans.append("eject")

    def scan(self, frame, ir=None, dpi=None, overscan_mm=None, slide=False):
        from tests.test_dual_overscan import _small_dual_raw
        self.scans.append((frame, ir, dpi, overscan_mm, slide, self.dark_fallback))
        self.last_diag = {"gain_codes": [1, 2, 3], "offset_codes": [4, 5, 6],
                          "dark_b_substituted": False, "dark_b_fallback": None,
                          "calibration": "fresh", "slide": frame}
        raw, w = _small_dual_raw(dpi, 1200, (60, 1140))
        return raw, w, {"width": w, "alternating": True, "dpi": dpi}


def test_cli_slides_write_overscan_pair_named_fN_exit_0():
    """--slides 1-4 --ir @ 3600: one scan(slide=True) per slide with the
    default slide overscan, <stem>-fN.overscan.tiff + <stem>-fN-ir.overscan.tiff
    per slide, no registered product, sidecar coverage not applicable,
    exit 0. --slide N names its files -fN as well."""
    for spec_kw, want in (({"slides": "1-4"}, [1, 2, 3, 4]), ({"slide": 3}, [3])):
        with tempfile.TemporaryDirectory() as d:
            scans: list = []
            a = _cli_args(output=os.path.join(d, "roll.tiff"),
                          dark_fallback="default", **spec_kw)
            rc, out, err = _run_cli(a, session=lambda body: body(_FakeSlidesScanner(scans)))
            assert rc == 0, (rc, err)
            assert scans == [(n, True, 3600, holder.SLIDE_OVERSCAN_MM, True, "default")
                             for n in want], scans
            files = set(os.listdir(d))
            for n in want:
                for name in (f"roll-f{n}.overscan.tiff", f"roll-f{n}-ir.overscan.tiff",
                             f"roll-f{n}.diag.json"):
                    assert name in files, (name, sorted(files))
                assert f"roll-f{n}.tiff" not in files and f"roll-f{n}-ir.tiff" not in files
                sc = json.loads(Path(d, f"roll-f{n}.diag.json").read_text())
                assert sc["coverage"]["applicable"] is False, sc["coverage"]
                assert sc["coverage"]["verified"] is None
                assert sc["cli"]["slides"] == spec_kw.get("slides", str(spec_kw.get("slide")))
                assert sc["cli"]["dark_fallback"] == "default"
                assert sc["cli"]["overscan"] == holder.SLIDE_OVERSCAN_MM
            assert "not applicable" in out and "roll.tiff" not in files
    print("test_cli_slides_write_overscan_pair_named_fN_exit_0 OK")


def test_cli_slides_without_ir_still_write_ir_overscan():
    """600 and 7200 always run the dual engine: a slide scan WITHOUT --ir
    still writes <stem>-fN-ir.overscan.tiff (the pair is the product), and
    IR cleaning still follows --ir / --no-clean only."""
    from of135i import cli
    cleaned: list = []
    orig = cli.image.remove_dust

    def _spy(vis, ir, *, dpi):
        cleaned.append((vis.shape, dpi))
        return vis
    cli.image.remove_dust = _spy
    try:
        for dpi in (600, 7200):
            for ir, no_clean, want_clean in ((False, False, False), (False, True, False),
                                             (True, False, True), (True, True, False)):
                cleaned.clear()
                with tempfile.TemporaryDirectory() as d:
                    scans: list = []
                    a = _cli_args(output=os.path.join(d, "slide.tiff"), slide=1,
                                  dpi=dpi, ir=ir, no_clean=no_clean)
                    rc, _, err = _run_cli(a, session=lambda body: body(_FakeSlidesScanner(scans)))
                    assert rc == 0, (dpi, ir, rc, err)
                    files = set(os.listdir(d))
                    for name in ("slide-f1.overscan.tiff", "slide-f1-ir.overscan.tiff"):
                        assert name in files, (dpi, ir, name, sorted(files))
                    assert scans[0][1] is True and scans[0][4] is True, scans
                    assert bool(cleaned) is want_clean, (dpi, ir, no_clean, cleaned)
                    if want_clean:
                        assert cleaned[0][1] == dpi, cleaned
    finally:
        cli.image.remove_dust = orig
    print("test_cli_slides_without_ir_still_write_ir_overscan OK")


def test_cli_strip_frames_unchanged():
    """--frames still scans strip frames: no slide flag reaches scan(),
    the strip default overscan, and dark_fallback defaults to strict."""
    scans: list = []

    class _Strip(_FakeSlidesScanner):
        def scan(self, frame, ir=None, dpi=None, overscan_mm=None, **kw):
            assert "slide" not in kw, kw
            return super().scan(frame, ir=ir, dpi=dpi, overscan_mm=overscan_mm)

    with tempfile.TemporaryDirectory() as d:
        a = _cli_args(output=os.path.join(d, "s.tiff"), frames="1-2")
        _run_cli(a, session=lambda body: body(_Strip(scans)))
        assert [s[:5] for s in scans] == [(1, True, 3600, holder.OVERSCAN_MM, False),
                                          (2, True, 3600, holder.OVERSCAN_MM, False)], scans
        assert all(s[5] == "strict" for s in scans)
    print("test_cli_strip_frames_unchanged OK")


# ------------------------------------------------------ dark_b fallback


_RESIDUAL = np.tile(np.array([[10, 20, 30], [40, 50, 60]], dtype=np.uint16), (512, 1))
_HEALTHY = np.random.default_rng(1).integers(20000, 26000, (1024, 3), dtype=np.uint16)
# A residual dark_b whose bracket against _HEALTHY would give a plausible
# slope: offset_codes() on it would NOT return _OFFSET_DEFAULT, so seeing
# _OFFSET_DEFAULT on the wire proves the fallback, not the slope<1 branch.
_RESIDUAL_HIGH = np.tile(np.array([[26000, 26010, 26020], [26030, 26040, 26050]],
                                  dtype=np.uint16), (512, 1))


def test_dark_b_for_offsets_modes():
    from tests.test_calibrate import MockUsbIo
    # strict (the default): identical to _healthy_dark_b -> fails closed
    s = Scanner(MockUsbIo({}))
    assert s.dark_fallback == "strict"
    _raises(safety.CalibrationError, s._dark_b_for_offsets, _RESIDUAL)
    # default: residual + nothing healthy -> fallback, never remembered
    s = Scanner(MockUsbIo({}))
    s.dark_fallback = "default"
    out, sub, fb = s._dark_b_for_offsets(_RESIDUAL)
    assert fb == "default_offset_codes" and sub is False and out is _RESIDUAL
    assert s._last_good_dark_b is None
    # healthy passes through and is remembered (no fallback)
    out, sub, fb = s._dark_b_for_offsets(_HEALTHY)
    assert (out is _HEALTHY, sub, fb) == (True, False, None)
    # a later residual is the A10 substitution, unchanged -- not the fallback
    out, sub, fb = s._dark_b_for_offsets(_RESIDUAL)
    assert sub is True and fb is None and np.array_equal(out, _HEALTHY)
    print("test_dark_b_for_offsets_modes OK")


def _offsets_injected(runs):
    inj = next(inj for ph, inj in runs if ph.name == "cal_shading_measure")
    return tuple((inj[f"offset_{c}_hi"][0] << 8) | inj[f"offset_{c}_lo"][0] for c in "rgb")


def _residual_dark_b_recorder(base_cls, *a):
    rec = base_cls(*a)
    orig = rec._buffers_for

    def _buffers_for(phase):
        if phase.name == "cal_dark_b":
            return [_RESIDUAL_HIGH.astype("<u2").tobytes()]
        if phase.name == "cal_dark_a":
            return [_HEALTHY.astype("<u2").tobytes()]
        return orig(phase)
    rec._buffers_for = _buffers_for
    return rec


def test_dark_b_fallback_plain_path_and_cache():
    """Plain 3600: strict fails closed before the white measurement;
    default uses _OFFSET_DEFAULT on the wire and in the record, and the
    NEXT frame (cached calibration) reports the fallback too."""
    from tests.test_overscan import _RecordingScanner
    assert calibrate.dark_is_residual(_RESIDUAL_HIGH)
    assert calibrate.offset_codes(_HEALTHY, _RESIDUAL_HIGH) != calibrate._OFFSET_DEFAULT
    rec = _residual_dark_b_recorder(_RecordingScanner)
    _raises(safety.CalibrationError, rec.s._scan_plain, frame=1)
    assert [p.name for p, _ in rec.runs] == ["cal_dark_a", "cal_dark_b"]

    rec = _residual_dark_b_recorder(_RecordingScanner)
    rec.s.dark_fallback = "default"
    rec.s._scan_plain(frame=1)
    assert _offsets_injected(rec.runs) == calibrate._OFFSET_DEFAULT
    d = rec.s.last_diag
    assert d["dark_b_fallback"] == "default_offset_codes" and d["calibration"] == "fresh"
    assert tuple(d["offset_codes"]) == calibrate._OFFSET_DEFAULT
    assert d["dark_b_substituted"] is False
    rec.s._scan_plain(frame=2)
    d2 = rec.s.last_diag
    assert d2["calibration"] == "cached" and d2["dark_b_fallback"] == "default_offset_codes"
    assert tuple(d2["offset_codes"]) == calibrate._OFFSET_DEFAULT
    print("test_dark_b_fallback_plain_path_and_cache OK")


def test_dark_b_fallback_dual_path_and_strict_unchanged():
    """Dual: the fallback reaches the shading-measure offsets and the
    record; with a healthy dark_b the default mode is indistinguishable
    from strict (same phases, same injections)."""
    from tests.test_dual_overscan import _RecordingDualScanner
    t = dual_tables(600)
    rec = _residual_dark_b_recorder(_RecordingDualScanner, t)
    _raises(safety.CalibrationError, rec.s._scan_dual, t, frame=1)
    rec = _residual_dark_b_recorder(_RecordingDualScanner, t)
    rec.s.dark_fallback = "default"
    rec.s._scan_dual(t, frame=1)
    assert _offsets_injected(rec.runs) == calibrate._OFFSET_DEFAULT
    assert rec.s.last_diag["dark_b_fallback"] == "default_offset_codes"
    assert int(rec.s.last_cal_data["offset_codes"][0]) == 0x010B

    strict, lenient = _RecordingDualScanner(t), _RecordingDualScanner(t)
    lenient.s.dark_fallback = "default"
    strict.s._scan_dual(t, frame=1)
    lenient.s._scan_dual(t, frame=1)
    assert ([(p.name, sorted(i.items())) for p, i in strict.runs]
            == [(p.name, sorted(i.items())) for p, i in lenient.runs])
    assert lenient.s.last_diag["dark_b_fallback"] is None
    assert strict.s.last_diag["dark_b_fallback"] is None
    print("test_dark_b_fallback_dual_path_and_strict_unchanged OK")


def test_cli_dark_b_fallback_provenance_in_sidecar():
    """End to end through the CLI with a REAL residual dark_b: the slide
    scan's calibration takes the fallback, and the written .diag.json and
    .cal.npz carry dark_b_fallback = "default_offset_codes" and the offset
    codes actually used (_OFFSET_DEFAULT) -- under strict the same command
    fails instead."""
    from tests.test_dual_overscan import _RecordingDualScanner
    dpi = 600
    t = dual_tables(dpi)

    class _CalibratingFake(_FakeSlidesScanner):
        def scan(self, frame, ir=None, dpi=None, overscan_mm=None, slide=False):
            rec = _residual_dark_b_recorder(_RecordingDualScanner, t)
            rec.s.dark_fallback = self.dark_fallback
            raw, w, meta = rec.s._scan_dual(t, frame=frame, overscan_mm=overscan_mm,
                                            slide=slide)
            self.last_diag, self.last_cal_data = rec.s.last_diag, rec.s.last_cal_data
            return raw, w, meta

    with tempfile.TemporaryDirectory() as d:
        a = _cli_args(output=os.path.join(d, "r.tiff"), slide=2, dpi=dpi,
                      no_cal_data=False, dark_fallback="default")
        rc, _, err = _run_cli(a, session=lambda body: body(_CalibratingFake([])))
        assert rc == 0, (rc, err)
        sc = json.loads(Path(d, "r-f2.diag.json").read_text())
        assert sc["dark_b_fallback"] == "default_offset_codes", sc.get("dark_b_fallback")
        assert sc["offset_codes"] == list(calibrate._OFFSET_DEFAULT), sc["offset_codes"]
        assert sc["dark_b_substituted"] is False and sc["slide"] == 2
        assert sc["cli"]["dark_fallback"] == "default"
        cal = np.load(sc["cal_data"])
        assert cal["offset_codes"].tolist() == list(calibrate._OFFSET_DEFAULT)
        assert calibrate.dark_is_residual(cal["dark_b"])   # the residual is kept on record

    with tempfile.TemporaryDirectory() as d:
        a = _cli_args(output=os.path.join(d, "r.tiff"), slide=2, dpi=dpi)
        _raises(safety.CalibrationError, _run_cli, a,
                session=lambda body: body(_CalibratingFake([])))
        assert not any(n.endswith(".diag.json") for n in os.listdir(d))
    print("test_cli_dark_b_fallback_provenance_in_sidecar OK")


# ------------------------------------------- per-unit position offset


def test_slide_position_offset_zero_is_the_default_geometry():
    """offset_mm=0 (the default) is the slide geometry exactly: the same
    OverscanGeometry and wire lines as without the argument, and the
    docs/slide-scanning.md ledger, on every profile and slide."""
    for dpi, want in _DEFAULT_LEDGER.items():
        t = dual_tables(dpi)
        for n in range(1, 5):
            base = _slide_geom(n, dpi)
            zero = holder.slide_dual_geometry(
                n, dpi=dpi, lines_per_chunk=t.LINES_PER_CHUNK,
                colour_crop_lines=image.align_shift(dpi),
                default_wire_lines=t.DEFAULT_LINES, offset_mm=0.0)
            assert zero == base, (dpi, n)
            g, wire = zero
            assert (g.feedl, round(g.feedl + wire * (7200 // dpi) / 2)) == want[n]
    print("test_slide_position_offset_zero_is_the_default_geometry OK")


def test_slide_position_offset_composes_on_the_slide_model():
    """A non-zero offset is applied on top of the slide holder's nominal
    position: the result is dual_overscan_geometry on
    SLIDE_FIDUCIAL.shifted(offset), the FEEDL moves by the offset (+-1
    for rounding) and the window (chunks, wire lines, margins) does not."""
    for dpi in DPIS:
        t = dual_tables(dpi)
        for off in (-0.5, 0.3):
            for n in range(1, 4):
                g0, w0 = _slide_geom(n, dpi)
                got = holder.slide_dual_geometry(
                    n, dpi=dpi, lines_per_chunk=t.LINES_PER_CHUNK,
                    colour_crop_lines=image.align_shift(dpi),
                    default_wire_lines=t.DEFAULT_LINES, offset_mm=off)
                want = holder.dual_overscan_geometry(
                    n, dpi=dpi, lines_per_chunk=t.LINES_PER_CHUNK,
                    colour_crop_lines=image.align_shift(dpi),
                    default_wire_lines=t.DEFAULT_LINES,
                    fiducial=holder.SLIDE_FIDUCIAL.shifted(off),
                    overscan_mm=holder.SLIDE_OVERSCAN_MM, holder=holder.SLIDE)
                assert got == want, (dpi, off, n)
                g, w = got
                assert abs((g.feedl - g0.feedl) - off / MM) <= 1, (dpi, off, n)
                assert (g.chunks, w) == (g0.chunks, w0), (dpi, off, n)
                assert g.leading_margin_mm == g0.leading_margin_mm
    print("test_slide_position_offset_composes_on_the_slide_model OK")


def test_slide_position_offset_still_checked():
    """The shifted window keeps every slide check: the offset's own range
    (ValueError) and slide 4's stricter FEEDL + travel bound, which a
    +1 mm offset passes at 1200 dpi (175 steps of margin at offset 0)."""
    t = dual_tables(1200)
    kw = dict(dpi=1200, lines_per_chunk=t.LINES_PER_CHUNK,
              colour_crop_lines=image.align_shift(1200),
              default_wire_lines=t.DEFAULT_LINES)
    for bad in (3.5, -3.5, float("nan")):
        _raises(ValueError, holder.slide_dual_geometry, 1, offset_mm=bad, **kw)
    _raises(safety.FeedlOutOfRangeError, holder.slide_dual_geometry, 4,
            offset_mm=1.0, **kw)
    holder.slide_dual_geometry(4, offset_mm=-1.0, **kw)
    print("test_slide_position_offset_still_checked OK")


def test_slide_wiring_uses_the_scanner_offset():
    """Scanner.position_offset_mm reaches the slide FEEDL on the wire and
    the diag records it; 0 leaves the wire as the default geometry."""
    from tests.test_dual_overscan import _RecordingDualScanner
    for dpi in (600, 3600):
        t = dual_tables(dpi)
        for off in (0.0, -0.5):
            rec = _RecordingDualScanner(t)
            rec.s.position_offset_mm = off
            rec.s._scan_dual(t, frame=2, slide=True)
            g, wire = holder.slide_dual_geometry(
                2, dpi=dpi, lines_per_chunk=t.LINES_PER_CHUNK,
                colour_crop_lines=image.align_shift(dpi),
                default_wire_lines=t.DEFAULT_LINES, offset_mm=off)
            assert _feedl_lines(rec.runs) == (g.feedl, wire), (dpi, off)
            assert rec.s.last_diag["position_offset_mm"] == off
            if off == 0.0:
                assert g.feedl == _DEFAULT_LEDGER[dpi][2][0], dpi
    print("test_slide_wiring_uses_the_scanner_offset OK")


def test_device_scan_slide_offset_refused_before_any_phase():
    """scan(slide=True) checks the offset-shifted window before the
    operation: slide 4 at 1200 dpi with +1 mm is refused, no phase, zero
    writes, session not failed."""
    from tests.test_calibrate import MockUsbIo
    s = Scanner(MockUsbIo({}))
    s.position_offset_mm = 1.0
    s._prepared_for_scan = True
    phases = []
    s._run_phase = lambda ph, **k: phases.append(ph.name) or [b""]  # type: ignore[method-assign]
    s._exec_ops = lambda ops: phases.append("exec") or [b""]       # type: ignore[method-assign]
    _raises(safety.FeedlOutOfRangeError, s.scan, frame=4, dpi=1200, slide=True)
    assert phases == [] and s.session.writes == 0
    assert s.session.state is not safety.SessionState.FAILED
    print("test_device_scan_slide_offset_refused_before_any_phase OK")


def test_cli_slide_offset_validated_before_hardware():
    """CLI: --position-offset is checked with the slide geometry before
    the device opens (exit 2, message names the offset and the slide)."""
    from of135i import cli
    assert cli._validate_overscan(holder.SLIDE_OVERSCAN_MM, [1, 2, 3, 4], dpi=1200,
                                  dual=True, slide=True, offset_mm=-0.5) is None
    msg = cli._validate_overscan(holder.SLIDE_OVERSCAN_MM, [4], dpi=1200,
                                 dual=True, slide=True, offset_mm=1.0)
    assert msg and "--position-offset 1.0 mm" in msg and "slide 4" in msg, msg
    # the refusal names both values and keeps the slide hint when an
    # offset is set; at offset 0 it names --overscan alone
    assert "--overscan %s mm with --position-offset 1.0 mm" % holder.SLIDE_OVERSCAN_MM in msg, msg
    assert "slide default" in msg, msg
    msg0 = cli._validate_overscan(5.0, [4], dpi=1200, dual=True, slide=True, offset_mm=0.0)
    assert msg0 and msg0.startswith("--overscan 5.0 mm is out of range") \
        and "--position-offset" not in msg0 and "slide default" in msg0, msg0
    msgf = cli._validate_overscan(5.0, [4], dpi=1200, dual=True, slide=True, offset_mm=-0.5)
    assert msgf and "--overscan 5.0 mm with --position-offset -0.5 mm" in msgf, msgf
    old = os.environ.pop(cli.POSITION_OFFSET_ENV, None)
    try:
        with tempfile.TemporaryDirectory() as d:
            a = _cli_args(output=os.path.join(d, "roll.tiff"), dpi=1200, slide=4,
                          position_offset=1.0)
            rc, _, err = _run_cli(a)
            assert rc == 2 and "--position-offset" in err, (rc, err)
    finally:
        if old is not None:
            os.environ[cli.POSITION_OFFSET_ENV] = old
    print("test_cli_slide_offset_validated_before_hardware OK")


def test_slide_position_offset_moves_every_feedl_and_is_travel_checked():
    """offset_mm (--position-offset, issue #61) moves every slide FEEDL by
    the same amount and leaves window length, chunks and margins alone; a
    positive offset that pushes slide 4 past the ceiling is refused; a
    negative one is not; an out-of-range offset is a ValueError."""
    for dpi in DPIS:
        for off in (-0.5, 0.25):
            shift = off / MM
            for n in range(1, 5):
                g0, w0 = _slide_geom(n, dpi)
                g1, w1 = _slide_geom(n, dpi, offset_mm=off)
                assert abs((g1.feedl - g0.feedl) - shift) <= 1, (dpi, n, off)
                assert (g1.chunks, g1.delivered_lines, w1) == \
                    (g0.chunks, g0.delivered_lines, w0), (dpi, n, off)
                assert abs(g1.leading_margin_mm - g0.leading_margin_mm) < 1e-9
                assert abs(g1.trailing_margin_mm - g0.trailing_margin_mm) < 1e-6
                assert holder.slide_travel_end(g1.feedl, w1, dpi) \
                    <= holder.FEEDL_CEILING, (dpi, n, off)
        assert _slide_geom(1, dpi, offset_mm=0.0) == _slide_geom(1, dpi)
        # Slide 4 sits 175..311 steps (0.62..1.10 mm) inside the ceiling
        # on every profile, so +1.5 mm must be refused by the travel check;
        # at 600 (259 steps) and 1200 (175) dpi +1.0 mm is refused too.
        _raises(safety.FeedlOutOfRangeError, _slide_geom, 4, dpi, offset_mm=1.5)
        if dpi in (600, 1200):
            _raises(safety.FeedlOutOfRangeError, _slide_geom, 4, dpi, offset_mm=1.0)
        _slide_geom(3, dpi, offset_mm=1.5)
        for bad in (holder.POSITION_OFFSET_MAX_MM + 0.1, float("nan")):
            _raises(ValueError, _slide_geom, 1, dpi, offset_mm=bad)
    print("test_slide_position_offset_moves_every_feedl_and_is_travel_checked OK")


# ------------------------------------------------- device: scan(slide=True)


def _wire_feedl(runs):
    pos = next(inj for ph, inj in runs if ph.name == "position")
    return (pos["feedl_hi"][0] << 16) | (pos["feedl_mid"][0] << 8) | pos["feedl_lo"][0]


def _wire_lines(runs):
    inj = next(inj for ph, inj in runs if ph.name == "scan")
    return (inj["lines_top"][0] << 16) | (inj["lines_hi"][0] << 8) | inj["lines_lo"][0]


def test_scan_dual_slide_commands_the_slide_geometry():
    """_scan_dual(slide=True) commands exactly slide_dual_geometry's FEEDL
    and wire line count for openings 1-4, with and without the per-unit
    offset; the diag records the holder, the slide overscan and the offset.
    Same phases as a strip frame: only the FEEDL and the line count differ."""
    from tests.test_dual_overscan import _RecordingDualScanner
    for dpi in (600, 3600):
        t = dual_tables(dpi)
        strip = _RecordingDualScanner(t)
        strip.s._scan_dual(t, frame=1)
        strip_phases = [ph.name for ph, _ in strip.runs]
        for off in (0.0, -0.5):
            for n in range(1, 5):
                rec = _RecordingDualScanner(t)
                rec.s.position_offset_mm = off
                rec.s._scan_dual(t, frame=n, slide=True)
                g, wire = _slide_geom(n, dpi, offset_mm=off)
                assert _wire_feedl(rec.runs) == g.feedl, (dpi, off, n)
                assert _wire_lines(rec.runs) == wire, (dpi, off, n)
                assert [ph.name for ph, _ in rec.runs] == strip_phases, (dpi, n)
                d = rec.s.last_diag
                assert d["holder"] == "slide" and d["frame"] == n, d.get("holder")
                assert d["overscan_mm"] == holder.SLIDE_OVERSCAN_MM
                assert d["position_offset_mm"] == off and d["feedl"] == g.feedl
        # The strip path's diag is unchanged: no holder key there.
        assert "holder" not in strip.s.last_diag
    print("test_scan_dual_slide_commands_the_slide_geometry OK")


def _armed_scanner():
    """A Scanner whose public scan() gets past its preconditions, with
    every phase recorded instead of sent."""
    from tests.test_calibrate import MockUsbIo
    from of135i.device import Scanner
    s = Scanner(MockUsbIo({}))
    s._prepared_for_scan = True
    runs = []
    s._run_phase = lambda ph, **k: runs.append(ph) or [b""]   # type: ignore[method-assign]
    return s, runs


def test_public_scan_slide_refusals_send_nothing():
    """Every slide refusal happens in the public scan() BEFORE the
    operation: nothing is run, nothing written, the session is not failed
    (it can still scan)."""
    cases = (
        (dict(frame=1, slide=True), ValueError, "dual-light"),            # plain 3600
        (dict(frame=5, ir=True, slide=True), safety.FrameOutOfRangeError, None),
        (dict(frame=0, dpi=600, slide=True), safety.FrameOutOfRangeError, None),
        (dict(frame=1, ir=True, lines=1000, slide=True), ValueError, "lines="),
        (dict(frame=4, dpi=600, overscan_mm=2.5, slide=True), safety.FeedlOutOfRangeError, None),
    )
    for kw, exc, text in cases:
        s, runs = _armed_scanner()
        e = _raises(exc, s.scan, **kw)
        if text:
            assert text in str(e), (kw, e)
        assert not runs and not s.io.writes, kw
        assert s.session.snapshot()["state"] != "failed", kw
        assert s._prepared_for_scan, kw                 # not consumed
    # The per-unit offset is part of the pre-check: +1.5 mm pushes slide 4
    # past the ceiling and is refused before anything runs.
    s, runs = _armed_scanner()
    s.position_offset_mm = 1.5
    _raises(safety.FeedlOutOfRangeError, s.scan, frame=4, dpi=600, slide=True)
    assert not runs and not s.io.writes
    print("test_public_scan_slide_refusals_send_nothing OK")


def test_public_scan_slide_reaches_the_dual_path_with_the_slide_default():
    """scan(slide=True) hands _scan_dual the slide flag and the slide
    default overscan; slide=False (the default) is the strip call as before."""
    calls = []
    for kw in (dict(frame=2, ir=True, slide=True), dict(frame=2, dpi=600, slide=True),
               dict(frame=2, ir=True, overscan_mm=1.2, slide=True), dict(frame=2, ir=True)):
        s, _ = _armed_scanner()
        s._scan_dual = lambda t, **k: calls.append(k) or (b"", 0, {})   # type: ignore[method-assign]
        s.scan(**kw)
    assert calls[0] == dict(frame=2, lines=None, overscan_mm=holder.SLIDE_OVERSCAN_MM, slide=True), calls[0]
    assert calls[1]["overscan_mm"] == holder.SLIDE_OVERSCAN_MM and calls[1]["slide"]
    assert calls[2]["overscan_mm"] == 1.2 and calls[2]["slide"]
    assert calls[3] == dict(frame=2, lines=None, overscan_mm=holder.OVERSCAN_MM, slide=False), calls[3]
    print("test_public_scan_slide_reaches_the_dual_path_with_the_slide_default OK")


# ------------------------------------------------------------ CLI: --holder


def _cli_rc(argv, monkey_session=True):
    """Run `of135i <argv>`; returns (rc, stderr, stdout). The writing
    session is replaced by a tripwire so a test can prove a refusal never
    opened the device."""
    import io
    from contextlib import redirect_stderr, redirect_stdout
    from of135i import cli
    opened = []
    saved = cli._run_writing_session
    if monkey_session:
        cli._run_writing_session = lambda body: opened.append(body) or 0
    try:
        args = cli.build_parser().parse_args(argv)
        err, out = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            rc = args.func(args)
    finally:
        cli._run_writing_session = saved
    return rc, err.getvalue(), out.getvalue(), opened


def test_cli_holder_option_parses_and_strip_stays_the_default():
    from of135i import cli
    p = cli.build_parser()
    assert p.parse_args(["scan", "--frame", "1", "-o", "x.tiff"]).holder == "strip"
    assert p.parse_args(["scan", "--holder", "slide", "--frame", "4", "--ir",
                         "-o", "x.tiff"]).holder == "slide"
    assert cli._parse_frames("1-4", holder.SLIDE) == [1, 2, 3, 4]
    assert cli._parse_frames("1-6") == [1, 2, 3, 4, 5, 6]          # strip default
    e = _raises(ValueError, cli._parse_frames, "3-5", holder.SLIDE)
    assert "mounted-slide holder" in str(e) and "1-4" in str(e), e
    print("test_cli_holder_option_parses_and_strip_stays_the_default OK")


def test_cli_slide_refusals_exit_2_before_the_device_opens(tmp=None):
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        o = f"{d}/s.tiff"
        cases = (
            (["--frame", "1"], "dual-light"),                       # plain 3600
            (["--frame", "5", "--ir"], "1-4"),
            (["--frames", "1-6", "--dpi", "600"], "1-4"),
            (["--frame", "1", "--ir", "--positive"], "--positive"),
            (["--frame", "1", "--ir", "--film", "110"], "110"),
            (["--frame", "4", "--dpi", "600", "--overscan", "2.5"], "slide 4"),
            (["--frame", "4", "--dpi", "1200", "--position-offset", "1.5"], "--position-offset"),
        )
        for extra, text in cases:
            rc, err, _out, opened = _cli_rc(["scan", "--holder", "slide", *extra, "-o", o])
            assert rc == 2, (extra, rc, err)
            assert text in err, (extra, err)
            assert not opened, extra
        # The --positive refusal says why and that nothing was sent.
        _rc, err, _o, _ = _cli_rc(["scan", "--holder", "slide", "--frame", "1", "--ir",
                                  "--positive", "-o", o])
        assert "invert" in err and "nothing was sent" in err.lower(), err
        # Valid slide and strip commands reach the device session.
        for argv in (["--holder", "slide", "--frames", "1-4", "--ir"],
                     ["--holder", "slide", "--frame", "4", "--dpi", "600"],
                     ["--holder", "slide", "--frame", "2", "--ir", "--position-offset", "-0.5"],
                     ["--frame", "6"], ["--frames", "1-6", "--ir"],
                     ["--frame", "1", "--positive"]):
            rc, err, _out, opened = _cli_rc(["scan", *argv, "-o", o])
            assert rc == 0 and len(opened) == 1, (argv, rc, err)
    print("test_cli_slide_refusals_exit_2_before_the_device_opens OK")


def _slide_dual_raw(dpi):
    """A synthetic dual-light raw buffer the size of a slide window."""
    import numpy as np
    t = dual_tables(dpi)
    g, wire = _slide_geom(1, dpi)
    W = t.IMAGE_WIDTH
    lines = np.full(wire, 3000, dtype=np.uint16)
    lines[wire // 4: 3 * wire // 4] = 40000
    buf = np.repeat(np.repeat(lines[:, None], W, axis=1)[:, :, None], 3, axis=2).astype("<u2")
    return buf.tobytes(), W


class _FakeSlideScanner:
    """Stands in for the device inside _cmd_scan's session body."""

    def __init__(self, dpi):
        self.dpi = dpi
        self.calls = []
        self.last_diag = None
        self.last_cal_data = None
        self.position_offset_mm = 0.0

    def check_start_state(self):
        pass

    def is_magazine_present(self):
        return True

    def initialize(self, **k):
        self.calls.append(("initialize", k))

    def scan(self, **k):
        self.calls.append(("scan", k))
        raw, W = _slide_dual_raw(self.dpi)
        self.last_diag = {"gain_codes": [1, 2, 3], "offset_codes": [4, 5, 6],
                          "holder": "slide", "frame": k["frame"]}
        return raw, W, {"width": W, "alternating": True, "dpi": self.dpi}

    def eject(self):
        self.calls.append(("eject", {}))


def test_cli_slide_scan_writes_the_overscan_pair_and_a_slide_sidecar():
    """One opening end to end off hardware: scan(slide=True) with the
    slide default overscan and the unit offset, the full overscan frame(s)
    written, holder recorded. This fixture's lit run (half the window) is
    no mount aperture, so the slide crop (tests/test_slide_crop.py) does
    not verify it: no product, coverage NOT verified, exit 4."""
    import json
    import os
    import tempfile
    from of135i import cli, diag
    os.environ.pop(cli.POSITION_OFFSET_ENV, None)
    fake = _FakeSlideScanner(600)
    saved = cli._run_writing_session
    with tempfile.TemporaryDirectory() as d:
        o = os.path.join(d, "s.tiff")
        try:
            cli._run_writing_session = lambda body: body(fake)
            rc, err, out, _ = _cli_rc(["scan", "--holder", "slide", "--frames", "3",
                                       "--dpi", "600", "--ir", "--no-clean",
                                       "--position-offset", "-0.5", "-o", o],
                                      monkey_session=False)
        finally:
            cli._run_writing_session = saved
        assert rc == 4, (rc, err)
        scans = [k for name, k in fake.calls if name == "scan"]
        assert scans == [dict(frame=3, ir=True, dpi=600,
                              overscan_mm=holder.SLIDE_OVERSCAN_MM, slide=True)], scans
        stem = os.path.join(d, "s-f3")
        assert os.path.exists(stem + ".overscan.tiff")
        assert os.path.exists(stem + "-ir.overscan.tiff")
        assert not os.path.exists(stem + ".tiff") and not os.path.exists(stem + "-ir.tiff")
        side = json.loads(open(diag.sidecar_path(stem + ".tiff")).read())
        assert side["coverage"]["verified"] is False, side["coverage"]
        assert side["coverage"]["method"] == "slide-ir", side["coverage"]
        assert side["cli"]["holder"] == "slide" and side["holder"] == "slide"
        assert side["cli"]["position_offset"] == -0.5
        assert "NOT verified" in err, err
    print("test_cli_slide_scan_writes_the_overscan_pair_and_a_slide_sidecar OK")


def main():
    tests = [
        test_slide_model_matches_documented_numbers,
        test_slide_feedl_grid_every_profile,
        test_slide_ledger_default_every_profile,
        test_slide_geometry_refusals,
        test_slide_position_offset_moves_every_feedl_and_is_travel_checked,
        test_slide_wiring_same_phases_slide_geometry,
        test_device_scan_slide_refusals_send_nothing,
        test_line_count_encode_guard,
        test_device_scan_slide_geometry_refused_before_any_phase,
        test_cli_slide_refusals_open_nothing,
        test_cli_derived_output_is_directory_refused,
        test_cli_slides_write_overscan_pair_named_fN_exit_0,
        test_cli_slides_without_ir_still_write_ir_overscan,
        test_cli_strip_frames_unchanged,
        test_dark_b_for_offsets_modes,
        test_dark_b_fallback_plain_path_and_cache,
        test_dark_b_fallback_dual_path_and_strict_unchanged,
        test_cli_dark_b_fallback_provenance_in_sidecar,
        test_slide_position_offset_zero_is_the_default_geometry,
        test_slide_position_offset_composes_on_the_slide_model,
        test_slide_position_offset_still_checked,
        test_slide_wiring_uses_the_scanner_offset,
        test_device_scan_slide_offset_refused_before_any_phase,
        test_cli_slide_offset_validated_before_hardware,
        test_scan_dual_slide_commands_the_slide_geometry,
        test_public_scan_slide_refusals_send_nothing,
        test_public_scan_slide_reaches_the_dual_path_with_the_slide_default,
        test_cli_holder_option_parses_and_strip_stays_the_default,
        test_cli_slide_refusals_exit_2_before_the_device_opens,
        test_cli_slide_scan_writes_the_overscan_pair_and_a_slide_sidecar,
    ]
    for t in tests:
        t()
    print(f"\n{len(tests)} tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
