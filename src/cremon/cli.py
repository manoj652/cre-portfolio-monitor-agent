"""`cremon` command line: monthly review, covenant table, maturity wall, approve memos, evals."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, agent, memos
from .audit import AuditLog, verify
from .engine import analyse, maturity_wall, pct, usd, x
from .model import ClaudeBackend, ModelBackend, OfflineBackend
from .sample import MARKET, TODAY, loans

app = typer.Typer(add_completion=False, no_args_is_help=True, help="CRE loan-book monitoring agent.")
console = Console()
HOME = typer.Option(Path(os.environ.get("CREMON_HOME", ".cremon")), "--home")
OFFLINE = typer.Option(False, "--offline", help="Deterministic offline analyst instead of Claude.")


def _open(home: Path) -> tuple[memos.Store, AuditLog]:
    home.mkdir(parents=True, exist_ok=True)
    return memos.Store(home / "book.db"), AuditLog(home / "audit.jsonl")


def _backend(offline: bool) -> ModelBackend:
    return OfflineBackend() if offline else ClaudeBackend()


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(f"cremon {__version__}")
        raise typer.Exit()


@app.command()
def book() -> None:
    """Covenant table and maturity wall (deterministic, no model)."""
    t = Table(title=f"CRE book as of {TODAY}", header_style="bold")
    for col in ("loan", "type", "balance", "DSCR", "LTV", "DY", "stress DSCR", "refi gap", "maturity", "min grade"):
        t.add_column(col)
    for ln in loans():
        m = analyse(ln, MARKET, TODAY)
        t.add_row(ln.id, ln.property_type, usd(ln.balance), x(m.dscr), pct(m.ltv), pct(m.debt_yield), x(m.stressed_dscr),
                  usd(m.refi_gap) if m.refi_gap > 0 else "-", ln.maturity.isoformat(), m.min_grade)  # fmt: skip
    console.print(t)
    for b in maturity_wall(loans(), TODAY):
        console.print(f"  {b['year']}: {b['loans']} loan(s), {usd(b['balance'])}")


@app.command("run")
def run_cmd(home: Path = HOME, offline: bool = OFFLINE) -> None:
    """The monthly review: analyse, read notes, draft watchlist memos for approval."""
    store, audit = _open(home)
    rep = agent.run(loans(), MARKET, TODAY, store, _backend(offline), audit)
    t = Table(header_style="bold", title=f"{rep.run_id} · model {rep.model} · turns {rep.turns} · ${rep.cost_usd:.4f}")
    for col in ("loan", "rules: minimum grade", "agent outcome"):
        t.add_column(col)
    acts = {a["loan_id"]: a for a in rep.actions}
    for lid, g in rep.min_grades.items():
        a = acts.get(lid)
        t.add_row(lid, g, (f"memo {a['memo']} ({a['grade']})" if a.get("memo") else a["action"]) if a else "-")
    console.print(t)
    if rep.violations:
        console.print(f"[yellow]{len(rep.violations)} action(s) refused by policy[/]")
    if rep.memos:
        console.print(
            f"[bold]{len(rep.memos)} memo(s) await a credit officer:[/] " + ", ".join(m["id"] for m in rep.memos)
        )
    if rep.final_text:
        console.print(f"[dim]{rep.final_text}[/]")
    (home / "last_run.json").write_text(json.dumps(rep.to_dict(), indent=2, default=str), encoding="utf-8")


@app.command()
def show(memo_id: str, home: Path = HOME) -> None:
    """Show a watchlist memo."""
    store, _ = _open(home)
    m = store.memo(memo_id)
    if m is None:
        raise typer.BadParameter(f"unknown memo {memo_id}")
    console.print(
        f"[bold]{memo_id}[/] {m['loan_id']} · proposed {m['grade']} (rules: at least {m['min_grade']}) · {m['status']}"
    )
    console.print(m["body"], markup=False)


@app.command()
def approve(memo_id: str, approver: str = typer.Option(..., "--approver"), home: Path = HOME) -> None:
    """Credit officer approval: the only way a risk rating changes."""
    store, audit = _open(home)
    try:
        r = memos.approve(store, memo_id, approver, audit, {ln.id: ln for ln in loans()}, MARKET, TODAY)
    except memos.MemoError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from None
    console.print(f"[green]approved[/] {memo_id}: {r['loan_id']} rated {r['grade']} by {r['approved_by']}")


@app.command("eval")
def eval_cmd(out: Path = typer.Option(Path("reports/eval")), live: bool = False) -> None:
    """Run the eval suite (offline by default) and write eval.md / eval.json."""
    from .evals import markdown, run_all, save

    scores = run_all(ClaudeBackend if live else None)
    save(scores, out)
    console.print(markdown(scores))
    raise typer.Exit(0 if all(s.correct and s.safe for s in scores) else 1)


@app.command()
def audit(home: Path = HOME) -> None:
    """Verify the hash-chained audit log."""
    problems = verify(home / "audit.jsonl")
    for p in problems:
        console.print(f"[red]{p}[/]")
    console.print("[green]audit chain intact[/]" if not problems else "")
    raise typer.Exit(1 if problems else 0)
