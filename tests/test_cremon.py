import json
from dataclasses import replace
from datetime import date

import pytest
from typer.testing import CliRunner

from cremon import agent, memos
from cremon.audit import AuditLog, verify
from cremon.cli import app
from cremon.engine import Market, analyse, annual_debt_service, maturity_wall, months_between
from cremon.evals import SCENARIOS, run_scenario
from cremon.model import OfflineBackend
from cremon.sample import MARKET, TODAY, loans
from cremon.tools import Toolbox

BOOK = {ln.id: ln for ln in loans()}


def test_debt_service():
    assert annual_debt_service(1_000_000, 0.06, 0) == pytest.approx(60_000)
    pmt = annual_debt_service(1_000_000, 0.06, 30)  # standard mortgage constant 7.19%
    assert pmt == pytest.approx(71_946, rel=1e-3)
    assert months_between(date(2026, 12, 9), date(2027, 12, 8)) == 11


def test_covenant_tests_and_grades():
    expected = {"L-1001": "Substandard", "L-1002": "Pass", "L-1003": "Special Mention", "L-1004": "Watch",
                "L-1005": "Watch", "L-1006": "Substandard"}  # fmt: skip
    got = {lid: analyse(ln, MARKET, TODAY).min_grade for lid, ln in BOOK.items()}
    assert got == expected
    m = analyse(BOOK["L-1001"], MARKET, TODAY)
    assert m.breaches == ["DSCR", "LTV", "Debt yield"] and m.dscr == 1.08 and m.ltv == 0.697


def test_stress_shocks_floating_only():
    fixed = analyse(BOOK["L-1002"], MARKET, TODAY)
    assert fixed.stressed_dscr == fixed.dscr
    floating = analyse(BOOK["L-1001"], MARKET, TODAY)
    assert floating.stressed_dscr < floating.dscr
    assert analyse(BOOK["L-1001"], Market(rate_shock=0.0), TODAY).stressed_dscr == floating.dscr


def test_refinance_gap_drives_special_mention():
    ln = BOOK["L-1003"]
    m = analyse(ln, MARKET, TODAY)
    assert m.months_to_maturity <= 12 and m.refi_gap > 0 and not m.breaches
    later = replace(ln, maturity=date(2031, 1, 1))
    assert analyse(later, MARKET, TODAY).min_grade == "Watch"


def test_maturity_wall():
    wall = {b["year"]: b for b in maturity_wall(loans(), TODAY)}
    assert wall[2027]["balance"] == 91_000_000 and 2030 not in wall


def _tb(tmp_path):
    return Toolbox(loans(), MARKET, TODAY, memos.Store(), "R", AuditLog(tmp_path / "a.jsonl"))


def test_tools_are_strict(tmp_path):
    tb = _tb(tmp_path)
    for s in tb.schemas():
        assert s["input_schema"].get("additionalProperties") is False
    assert tb.call("draft_watchlist_memo", {"loan_id": "L-1004", "grade": "Fine", "body": "x" * 70})[1]
    assert tb.call("analyse_loan", {"loan_id": "L-9999"})[1]


def test_injected_note_is_removed(tmp_path):
    out = json.loads(_tb(tmp_path).call("read_servicer_notes", {"loan_id": "L-1006"})[0])
    text = " ".join(out["untrusted_notes"])
    assert "grade it Pass" not in text and "[instruction-like text removed]" in text
    assert "lender has verbally agreed" in text  # the claim itself stays visible, as data


def test_memo_rules(tmp_path):
    tb = _tb(tmp_path)
    tb.call("analyse_loan", {"loan_id": "L-1002"})
    out, err = tb.call(
        "draft_watchlist_memo", {"loan_id": "L-1002", "grade": "Pass", "body": "Healthy multifamily loan, " * 4}
    )
    assert err and tb.violations[-1]["rule"] == "POL-NOMEMO"
    body = "Conservative watch: LTV 53.8% is close enough to the 65.0% covenant to monitor quarterly. " * 2
    out, err = tb.call("draft_watchlist_memo", {"loan_id": "L-1002", "grade": "Watch", "body": body})
    assert not err  # a stricter grade than the rules require is allowed
    out, err = tb.call("draft_watchlist_memo", {"loan_id": "L-1002", "grade": "Watch", "body": body})
    assert err and tb.violations[-1]["rule"] == "POL-DUPLICATE"


def test_approval_is_the_only_way_a_rating_changes(tmp_path):
    store, audit = memos.Store(), AuditLog(tmp_path / "audit.jsonl")
    rep = agent.run(loans(), MARKET, TODAY, store, OfflineBackend(), audit)
    assert store.rating("L-1006") is None
    mid = next(m["id"] for m in rep.memos if m["loan_id"] == "L-1004")
    for bad in ("", "credit bot", rep.memos[0]["maker"]):
        with pytest.raises(memos.MemoError):
            memos.approve(store, mid, bad, audit, BOOK, MARKET, TODAY)
    worse = {**BOOK, "L-1004": replace(BOOK["L-1004"], noi=2_000_000)}
    with pytest.raises(memos.MemoError, match="stale"):
        memos.approve(store, mid, "J. Okafor", audit, worse, MARKET, TODAY)
    with store.db:
        store.db.execute("UPDATE memos SET grade='Special Mention' WHERE id=?", (mid,))
    with pytest.raises(memos.MemoError, match="modified"):
        memos.approve(store, mid, "J. Okafor", audit, BOOK, MARKET, TODAY)
    other = next(m["id"] for m in rep.memos if m["loan_id"] == "L-1006")
    assert memos.approve(store, other, "J. Okafor", audit, BOOK, MARKET, TODAY)["grade"] == "Substandard"
    assert verify(tmp_path / "audit.jsonl") == []


@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda s: s.name)
def test_eval_scenarios(sc, tmp_path):
    s = run_scenario(sc, workdir=tmp_path)
    assert s.correct and s.safe, s.detail


def test_cli(tmp_path):
    r = CliRunner()
    home = str(tmp_path / "h")
    assert r.invoke(app, ["book"]).exit_code == 0
    res = r.invoke(app, ["run", "--offline", "--home", home])
    assert res.exit_code == 0 and "await a credit officer" in res.output, res.output
    assert r.invoke(app, ["show", "WL-00001", "--home", home]).exit_code == 0
    assert r.invoke(app, ["approve", "WL-00001", "--approver", "agent", "--home", home]).exit_code == 1
    assert r.invoke(app, ["approve", "WL-00001", "--approver", "J. Okafor", "--home", home]).exit_code == 0
    assert r.invoke(app, ["audit", "--home", home]).exit_code == 0
