"""Plain-assert tests for the ASU access fixes in themis_pipeline (2026-12-02).

    python pipeline/test_asu_access.py            # offline tests
    python pipeline/test_asu_access.py --live     # also query ASU's TES service
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import themis_pipeline as tp  # noqa: E402

PRE = ('source("/themis/lib/dav_lib/library/library_mars.dvrc")\n'
       'opt={from="",to=""}\n'
       'work=uddw(opt.from,isis3struct=1,geom=0,atm=opt.uddw,http=1,force=force)\n')


def _lib(tmp: Path) -> dict:
    (tmp / "bin").mkdir(parents=True)
    (tmp / "bin" / "thm_pre_process.dv").write_text(PRE)
    return {"DV_LIB": str(tmp)}


def test_runbook_script_without_staging_only_swaps_library():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d); env = _lib(d / "lib")
        out = tp.runbook_script(env, "thm_pre_process.dv", d).read_text()
        assert 'source($DV_LIB+"/library_linux.dvrc")' in out and "library_mars" not in out
        assert "system(" not in out


def test_runbook_script_stages_local_rdr_before_uddw():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d); env = _lib(d / "lib")
        rdr = d / "I26171004RDR.QUB"; rdr.write_bytes(b"x")
        out = tp.runbook_script(env, "thm_pre_process.dv", d, stage_rdr=rdr).read_text()
        stage = f"system(\"cp '{rdr}' '\"+$TMPDIR+\"/\"+opt.from+\"RDR.QUB'\")"
        assert stage in out
        assert out.index(stage) < out.index(tp.UDDW_CALL)
        assert out.count(tp.UDDW_CALL) == 1


def test_local_rdr():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        assert tp.local_rdr("I26171004", None) is None
        assert tp.local_rdr("I26171004", d) is None
        (d / "I26171004RDR.QUB").write_bytes(b"")
        assert tp.local_rdr("I26171004", d) is None          # empty file is not a usable RDR
        (d / "I26171004RDR.QUB").write_bytes(b"x")
        assert tp.local_rdr("I26171004", d) == d / "I26171004RDR.QUB"


def test_overlay_count_query_matches_overlay_filters():
    q = tp.overlay_count_query("01ABCD", -20.0, -30.0, 0.25)
    assert q.startswith("select count(*) from tes_4_jmars where ST_contains('01ABCD',fp)")
    for frag in ("orbit_counter_keeper>1583", "orbit_counter_keeper<7000", "latitude between -30.000000 and -20.000000",
                 "emission<10.000000", "incidence<80.000000", "tot_dust<0.150000", "tot_ice<0.080000",
                 "lambert_albedo<0.250000", "target_temperature>255.000000"):
        assert frag in q, frag


def live_tes_db_error():
    """I26171004 (1,141 footprints on 2026-12-01) must not be reported as a database error."""
    err = tp.tes_db_error("I26171004", -32.034, -20.821, 0.25)
    assert err is None, err


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f()
            print("ok", name)
    if "--live" in sys.argv:
        live_tes_db_error()
        print("ok live_tes_db_error")
    print("all tests passed")
