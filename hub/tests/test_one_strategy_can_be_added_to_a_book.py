"""A newly approved strategy can be assigned without re-exporting the book.

An import REPLACES the selection, and that is the right default: a magic
the file does not mention is one the slave stops taking, which is the only
reading of "this is the portfolio" that cannot quietly leave a strategy
running after it was taken out.

It is the wrong default for how strategies actually arrive. 310001 came
through the pipeline on its own -- approved 2026-12-05, its own live set
recorded the next day -- and had to be assigned to a slave already running
an ETH book. Replace would mean re-exporting that book to add one line,
and the mistake that invites is exporting a stale copy of it.

So ADD merges, and stays opt-in. The cost is real: afterwards no single
document describes what the slave takes. `selection_after` in the plan and
`contributors` in the source block are what keep that answerable.
"""
import pytest

from app import portfolio_import as pi


def _doc(*strategies, pid="PF-G1", name="G1 ADD", revision=1):
    return {
        "schema": "gtc.portfolio-import/1",
        "portfolio": {"id": pid, "name": name, "revision": revision},
        "strategies": [
            {"magic": m, "risk_scale": r} for m, r in strategies
        ],
    }


def _book(*pairs, pid="PF-ETH", name="ETH-COPIER TST", revision=2):
    """A slave already running an imported portfolio."""
    cfg = {"sizing": {"mode": "pct_risk"}, "routes": [{"symbol": "XAUUSD"}]}
    cfg["magic_filter"] = {
        "allow": [{"magic": m} for m, _ in pairs],
        "source": {"kind": pi.SOURCE_KIND, "portfolio_id": pid,
                   "portfolio": name, "revision": revision,
                   "imported_at": "2026-11-19T03:35:50Z"},
    }
    cfg["risk_scale_by_magic"] = {str(m): r for m, r in pairs}
    return cfg


# ---------------- adding one ------------------------------------------

def test_the_new_strategy_joins_what_is_already_there():
    """The case this exists for: 310001 onto a slave running three ETH."""
    cfg = _book((120002, 0.5), (121002, 0.5), (121003, 1.0))
    out = pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)
    assert sorted(e["magic"] for e in out["magic_filter"]["allow"]) == [
        120002, 121002, 121003, 310001]


def test_the_existing_scales_survive():
    cfg = _book((120002, 0.5), (121003, 1.0))
    out = pi.apply(cfg, pi.parse(_doc((310001, 0.25))), mode=pi.MODE_ADD)
    assert out["risk_scale_by_magic"] == {
        "120002": 0.5, "121003": 1.0, "310001": 0.25}


def test_a_magic_in_both_takes_the_file_s_scale():
    """The document is the newer decision about the strategies it names."""
    cfg = _book((120002, 1.0))
    out = pi.apply(cfg, pi.parse(_doc((120002, 0.5))), mode=pi.MODE_ADD)
    assert out["risk_scale_by_magic"] == {"120002": 0.5}
    assert [e["magic"] for e in out["magic_filter"]["allow"]] == [120002], \
        "the magic was listed twice"


def test_nothing_else_in_the_config_is_touched():
    cfg = _book((120002, 1.0))
    out = pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)
    assert out["sizing"] == cfg["sizing"]
    assert out["routes"] == cfg["routes"]


def test_a_hand_written_label_on_an_entry_is_kept():
    """Read from the config as written rather than rebuilt from the parsed
    filter, so a note somebody put on an entry survives."""
    cfg = _book((120002, 1.0))
    cfg["magic_filter"]["allow"][0]["note"] = "ETH daily, halved on purpose"
    out = pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)
    kept = [e for e in out["magic_filter"]["allow"] if e["magic"] == 120002]
    assert kept and kept[0].get("note") == "ETH daily, halved on purpose"


# ---------------- the refusal that matters ----------------------------

def test_adding_onto_every_magic_is_refused():
    """A slave with no selection takes EVERY strategy. Writing this file
    as its selection is the largest possible restriction wearing the word
    "add", so it is refused rather than guessed at."""
    cfg = {"sizing": {}}
    with pytest.raises(ValueError, match="opposite of adding"):
        pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)


def test_the_plan_says_so_before_the_button_is_pressed():
    """plan() is what the UI calls to SHOW the refusal, so it must survive
    the case rather than raise in it."""
    p = pi.plan({"sizing": {}}, pi.parse(_doc((310001, 1.0))), pi.MODE_ADD)
    assert p["refused"]
    assert "replacement instead" in p["refused"]


def test_replace_onto_every_magic_is_still_allowed():
    """It is the honest way to say it, and it is what narrows_from_every_magic
    has always warned about."""
    out = pi.apply({"sizing": {}}, pi.parse(_doc((310001, 1.0))))
    assert [e["magic"] for e in out["magic_filter"]["allow"]] == [310001]
    p = pi.plan({"sizing": {}}, pi.parse(_doc((310001, 1.0))))
    assert p["narrows_from_every_magic"] is True
    assert p["refused"] is None


# ---------------- the plan has to show the whole book -----------------

def test_the_plan_reports_the_resulting_selection_not_the_delta():
    """After an additive import no document describes the slave, so a
    preview of only what this file adds would be accurate and useless."""
    cfg = _book((120002, 0.5), (121003, 1.0))
    p = pi.plan(cfg, pi.parse(_doc((310001, 1.0))), pi.MODE_ADD)
    assert p["selection_after"] == [120002, 121003, 310001]
    assert p["magics_added"] == [310001]


def test_an_additive_plan_removes_nothing():
    cfg = _book((120002, 0.5), (121003, 1.0))
    p = pi.plan(cfg, pi.parse(_doc((310001, 1.0))), pi.MODE_ADD)
    assert p["magics_removed"] == []
    assert p["keeps_unmentioned_magics"] is True


def test_a_replacing_plan_still_names_what_it_drops():
    cfg = _book((120002, 0.5), (121003, 1.0))
    p = pi.plan(cfg, pi.parse(_doc((310001, 1.0))))
    assert p["magics_removed"] == [120002, 121003]
    assert p["keeps_unmentioned_magics"] is False


# ---------------- provenance ------------------------------------------

def test_the_mode_is_recorded_on_the_selection():
    cfg = _book((120002, 1.0))
    out = pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)
    assert out["magic_filter"]["source"]["mode"] == pi.MODE_ADD


def test_every_contributing_import_is_credited():
    """"Where did 310001 come from" has to have an answer once the book is
    assembled from more than one file."""
    cfg = _book((120002, 0.5), (121003, 1.0))
    out = pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)
    contribs = out["magic_filter"]["source"]["contributors"]
    assert [c.get("portfolio") for c in contribs] == ["ETH-COPIER TST", "G1 ADD"]
    assert contribs[-1]["magics"] == [310001]
    # the pre-contributors selection is credited with what it was holding
    assert contribs[0]["magics"] == [120002, 121003]


def test_a_second_addition_extends_the_credits():
    cfg = _book((120002, 1.0))
    once = pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)
    twice = pi.apply(once, pi.parse(_doc((320001, 1.0), pid="PF-X", name="XAU H1")),
                     mode=pi.MODE_ADD)
    contribs = twice["magic_filter"]["source"]["contributors"]
    assert [c.get("portfolio") for c in contribs] == [
        "ETH-COPIER TST", "G1 ADD", "XAU H1"]


def test_a_replacement_wipes_the_credits_with_the_book():
    """It is one document's book again, so the old provenance is gone with
    the strategies it described."""
    cfg = _book((120002, 1.0))
    added = pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode=pi.MODE_ADD)
    replaced = pi.apply(added, pi.parse(_doc((120002, 1.0), pid="PF-NEW", name="FRESH")))
    assert "contributors" not in replaced["magic_filter"]["source"]
    assert replaced["magic_filter"]["source"]["mode"] == pi.MODE_REPLACE


def test_an_unknown_mode_is_refused():
    cfg = _book((120002, 1.0))
    with pytest.raises(ValueError, match="mode must be one of"):
        pi.apply(cfg, pi.parse(_doc((310001, 1.0))), mode="merge")
