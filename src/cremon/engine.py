"""Deterministic CRE loan-book engine: covenant tests, stress tests, refinance gap, maturity wall and the minimum
risk grade the rules require. The model never computes any of these.

Definitions (annual figures):
    debt service  = interest-only: balance * rate;  amortising: level payment on (balance, rate, remaining amort)
    DSCR          = NOI / debt service
    LTV           = balance / appraised value
    debt yield    = NOI / balance
    refi capacity = min(max_ltv * value, NOI / (refi_dscr * refi constant), NOI / refi_debt_yield)
    refi gap      = balance - refi capacity   (positive = the loan cannot be refinanced at today's terms)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date

GRADES = ["Pass", "Watch", "Special Mention", "Substandard"]


@dataclass(frozen=True)
class Covenants:
    min_dscr: float = 1.25
    max_ltv: float = 0.65
    min_debt_yield: float = 0.08


@dataclass(frozen=True)
class Loan:
    id: str
    borrower: str
    property_type: str  # office | multifamily | industrial | retail | hotel
    city: str
    balance: int
    rate: float  # all-in coupon (floating loans: current SOFR + spread)
    floating: bool
    amort_years: int  # 0 = interest only
    maturity: date
    noi: int  # trailing-12 NOI
    value: int  # last appraised value
    appraisal_date: date
    occupancy: float
    rollover_12m: float  # share of rent expiring in the next 12 months
    covenants: Covenants = field(default_factory=Covenants)


@dataclass(frozen=True)
class Market:
    refi_rate: float = 0.07
    refi_amort_years: int = 30
    refi_max_ltv: float = 0.60
    refi_min_dscr: float = 1.25
    refi_min_debt_yield: float = 0.09
    rate_shock: float = 0.02  # +200bp on floating loans
    value_haircut: dict = field(default_factory=lambda: {"office": 0.25, "retail": 0.15, "hotel": 0.15,
                                                        "multifamily": 0.10, "industrial": 0.10})  # fmt: skip


def annual_debt_service(balance: float, rate: float, amort_years: int) -> float:
    if amort_years <= 0:
        return balance * rate
    m, n = rate / 12, amort_years * 12
    return balance * m / (1 - (1 + m) ** -n) * 12


def months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month) - (1 if b.day < a.day else 0)


@dataclass
class Metrics:
    loan_id: str
    debt_service: int
    dscr: float
    ltv: float
    debt_yield: float
    stressed_dscr: float
    stressed_ltv: float
    refi_capacity: int
    refi_gap: int
    months_to_maturity: int
    appraisal_age_months: int
    breaches: list[str]
    early_warnings: list[str]
    triggers: list[str]
    min_grade: str

    def to_dict(self) -> dict:
        return asdict(self)


def analyse(loan: Loan, mkt: Market, today: date) -> Metrics:
    c = loan.covenants
    ds = annual_debt_service(loan.balance, loan.rate, loan.amort_years)
    dscr, ltv, dy = loan.noi / ds, loan.balance / loan.value, loan.noi / loan.balance
    s_rate = loan.rate + (mkt.rate_shock if loan.floating else 0)
    s_dscr = loan.noi / annual_debt_service(loan.balance, s_rate, loan.amort_years)
    s_ltv = loan.balance / (loan.value * (1 - mkt.value_haircut.get(loan.property_type, 0.15)))
    const = annual_debt_service(1.0, mkt.refi_rate, mkt.refi_amort_years)
    cap = min(mkt.refi_max_ltv * loan.value, loan.noi / (mkt.refi_min_dscr * const), loan.noi / mkt.refi_min_debt_yield)
    gap = loan.balance - cap
    mtm = months_between(today, loan.maturity)
    age = months_between(loan.appraisal_date, today)

    breaches, warn, trig = [], [], []
    if round(dscr, 2) < c.min_dscr:
        breaches.append("DSCR")
    elif round(dscr, 2) < c.min_dscr * 1.10:
        warn.append("DSCR within 10% of covenant")
    if round(ltv, 3) > c.max_ltv:
        breaches.append("LTV")
    elif round(ltv, 3) > c.max_ltv * 0.90:
        warn.append("LTV within 10% of covenant")
    if round(dy, 3) < c.min_debt_yield:
        breaches.append("Debt yield")
    if mtm <= 12 and gap > 0:
        trig.append("Maturity within 12 months with a refinance gap")
    if age > 12:
        trig.append("Appraisal older than 12 months")
    if loan.rollover_12m >= 0.20:
        trig.append("20%+ of rent expires within 12 months")
    if loan.occupancy < 0.80:
        trig.append("Occupancy below 80%")

    grade = "Pass"
    if warn or trig:
        grade = "Watch"
    if breaches or (mtm <= 12 and gap > 0):
        grade = "Special Mention"
    if (breaches and gap > 0) or round(dscr, 2) < 1.0:
        grade = "Substandard"
    return Metrics(loan.id, round(ds), round(dscr, 2), round(ltv, 3), round(dy, 3), round(s_dscr, 2), round(s_ltv, 3),
                   round(cap), round(gap), mtm, age, breaches, warn, trig, grade)  # fmt: skip


def maturity_wall(loans: list[Loan], today: date) -> list[dict]:
    out: dict[int, dict] = {}
    for ln in loans:
        y = ln.maturity.year
        b = out.setdefault(y, {"year": y, "loans": 0, "balance": 0})
        b["loans"] += 1
        b["balance"] += ln.balance
    return [out[y] for y in sorted(out) if y <= today.year + 3]


def grade_rank(g: str) -> int:
    return GRADES.index(g)


# Formatting used everywhere (tools, memos, checks), so the memo check compares like with like.
def x(v: float) -> str:
    return f"{v:.2f}x"


def pct(v: float) -> str:
    return f"{v * 100:.1f}%"


def usd(v: int) -> str:
    return f"USD {v:,.0f}"
