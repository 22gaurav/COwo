"""Decides which step comes next, from nothing but the steps already stored.

    plan -> execute -> (artifact_write) -> contract_check -> (approval_gate) -> summary

Because the decision is a pure function of the database, a run can stop anywhere and continue later, on
another process and with another driver.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from xml.sax.saxutils import escape

from app.models import AgentRun, Branch, RunStep
from app.services.agent_runner.instructions import INSTRUCTIONS
from app.services.agent_runner.work import parse_work

MODEL_STEPS = ("plan", "execute", "summary")
# contract_check + summary, plus the execute step itself.
ROOM_FOR_ANOTHER_ROUND = 3


@dataclass(frozen=True)
class Next:
    """`kind` None means the run is complete."""

    kind: str | None
    out_of_steps: bool = False


@dataclass
class Situation:
    steps: Sequence[RunStep]  # in order
    has_steers: bool
    index: int
    max_steps: int
    room: int = field(init=False)

    def __post_init__(self) -> None:
        self.room = self.max_steps - self.index


def next_step(now: Situation) -> Next:
    kind = _next_kind(now)
    return Next(kind, out_of_steps=kind is not None and now.room <= 0)


def last_work(steps: Sequence[RunStep]) -> RunStep | None:
    return next((s for s in reversed(steps) if s.step_type == "execute" and s.status == "completed"), None)


def _next_kind(now: Situation) -> str | None:
    done = [s for s in now.steps if s.status == "completed"]
    if not done:
        return "plan"
    last = done[-1]
    if last.step_type == "plan":
        return "execute"
    if last.step_type == "execute" and parse_work(last.output_content).block.files:
        return "artifact_write"
    if now.has_steers:
        return "execute"  # someone redirected the agent: that comes before checking or summing up
    match last.step_type:
        case "execute" | "artifact_write":
            return "contract_check"
        case "approval_gate" if last.input_summary.get("outcome") == "fix":
            return "execute"
        case "contract_check" | "approval_gate":
            work = last_work(now.steps)
            more = work is not None and not parse_work(work.output_content).block.done
            return "execute" if more and now.room > ROOM_FOR_ANOTHER_ROUND else "summary"
    return None


def instruction(kind: str, run: AgentRun, branch: Branch, steers: Sequence[dict[str, Any]]) -> str:
    """The end of prompt layer 4. It is not stored as a message, so the cached prefix is not disturbed."""
    parts = [f"<goal>\n{escape(run.goal)}\n</goal>"]
    if branch.owned_paths:
        parts.append(f"This branch may only write files matching: {', '.join(sorted(branch.owned_paths))}.")
    if steers:
        lines = "\n".join(f"{s['seq']}. [{escape(s['author'])}] {escape(s['content'])}" for s in steers)
        parts.append(
            "Teammates redirected you since the last step. Follow these in order; where they disagree, the "
            f"later one wins, and they win over the goal:\n<steer_queue>\n{lines}\n</steer_queue>"
        )
    parts.append(f"You are the {branch.domain_role} team's agent, on step “{kind}”.\n\n{INSTRUCTIONS[kind]}")
    return "\n\n".join(parts)
