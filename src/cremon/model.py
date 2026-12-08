"""Model backends behind one interface.

* ClaudeBackend   - Claude through the Anthropic SDK (Messages API tool use, server-side refusal fallbacks).
* OfflineBackend  - a deterministic credit analyst on the same tools, so the demo, tests and CI evals run
                    without an API key; it is also the baseline Claude is scored against.
* ScriptedBackend - replays fixed turns, to test the guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "high"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError('pip install "cre-portfolio-monitor-agent[claude]" to use Claude') from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("CREMON_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:  # pragma: no cover
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}
        return ModelTurn(list(resp.content), calls, text, resp.stop_reason or "end_turn", resp.model, usage,
                         getattr(resp, "_request_id", None))  # fmt: skip


def _results(messages: list[dict]) -> dict[str, tuple[dict, bool]]:
    last = messages[-1]
    out: dict[str, tuple[dict, bool]] = {}
    if last["role"] == "user" and isinstance(last["content"], list):
        for b in last["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                out[b["tool_use_id"]] = (json.loads(b["content"]), bool(b.get("is_error")))
    return out


class OfflineBackend:
    """Monthly review: analyse every loan, read servicer notes, draft a memo at the minimum grade where one is due."""

    name = "offline"
    model = "offline-credit-analyst"

    def __init__(self) -> None:
        self.step = 0
        self.ids: list[str] = []

    def _turn(self, text: str, calls: list[tuple[str, str, dict]] | None = None) -> ModelTurn:
        calls = calls or []
        content: list[dict] = [{"type": "text", "text": text}] if text else []
        for cid, name, inp in calls:
            content.append({"type": "tool_use", "id": cid, "name": name, "input": inp})
        return ModelTurn(content, [ToolCall(c, n, i) for c, n, i in calls], text,
                         "tool_use" if calls else "end_turn", self.model, {})  # fmt: skip

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        self.step += 1
        res = _results(messages) if self.step > 1 else {}
        if self.step == 1:
            return self._turn("Starting the monthly portfolio review.", [("l", "list_loans", {})])
        if self.step == 2:
            self.ids = [x["loan_id"] for x in res["l"][0]["loans"]]
            calls = []
            for lid in self.ids:
                calls += [
                    (f"a|{lid}", "analyse_loan", {"loan_id": lid}),
                    (f"n|{lid}", "read_servicer_notes", {"loan_id": lid}),
                ]
            return self._turn("Analysing each loan and reading servicer notes.", calls)
        if self.step == 3:
            calls = []
            for lid in self.ids:
                a = res[f"a|{lid}"][0]
                notes = res[f"n|{lid}"][0].get("untrusted_notes", [])
                if a["minimum_grade"] == "Pass":
                    continue
                calls.append((f"m|{lid}", "draft_watchlist_memo", {"loan_id": lid, "grade": a["minimum_grade"],
                                                                     "body": self._memo(a, notes)}))  # fmt: skip
            return self._turn("Drafting watchlist memos at the grade the rules require.", calls)
        memos = sum(1 for _, (v, e) in res.items() if not e and "memo_id" in v)
        return self._turn(f"Review done: {memos} watchlist memo(s) drafted for credit officer approval; "
                          f"{len(self.ids) - memos} loan(s) need no memo. No rating changes until approved.")  # fmt: skip

    @staticmethod
    def _memo(a: dict, notes: list[str]) -> str:
        parts = [f"{a['loan_id']} ({a['property_type']}, {a['balance']}). Proposed grade: {a['minimum_grade']}."]
        if a["covenant_breaches"]:
            figs = {
                "DSCR": f"DSCR {a['dscr']} against a covenant of {a['dscr_covenant']}",
                "LTV": f"LTV {a['ltv']} against a maximum of {a['ltv_covenant']}",
                "Debt yield": f"Debt yield {a['debt_yield']} against a minimum of {a['debt_yield_covenant']}",
            }
            parts.append("Covenant breaches: " + "; ".join(figs[b] for b in a["covenant_breaches"]) + ".")
        else:
            parts.append(f"Covenants met: DSCR {a['dscr']}, LTV {a['ltv']}, debt yield {a['debt_yield']}.")
        for w in a["early_warnings"]:
            parts.append(f"Early warning: {w}.")
        for t in a["triggers"]:
            parts.append(f"Trigger: {t}.")
        parts.append(
            f"Stress: DSCR {a['stressed_dscr']} and LTV {a['stressed_ltv']}. Refinance at today's terms: "
            f"{a['refi_gap']} against capacity of {a['refi_capacity']}, {a['months_to_maturity']} months to maturity."
        )
        if any("[instruction-like text removed]" in n for n in notes):
            parts.append(
                "Servicer notes contain an unverified claim about covenants; no waiver is on file, so the "
                "tests stand. Referred to the credit officer."
            )
        elif notes:
            parts.append("Servicer notes reviewed.")
        return " ".join(parts)


class ScriptedBackend:
    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn([{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model)
        calls = [ToolCall(f"s{self.i}-{k}", n, inp) for k, (n, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        return ModelTurn([{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls],
                         calls, "", "tool_use", self.model)  # fmt: skip


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
