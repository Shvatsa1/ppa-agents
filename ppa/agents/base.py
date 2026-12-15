"""Agent contract (CLAUDE.md section 7).

An agent is a plain Python object, not a process. The orchestrator calls `run(state, ctx)` with a
read-only copy of the deal state; the agent returns updates for its own `writes` paths plus
questions and notes. Model calls happen *inside* `run` through `ctx.llm` (ppa/llm/provider.py) —
with the claude_code provider each call is a fresh, isolated headless `claude -p` subprocess.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from ppa.llm.port import ModelPort
from ppa.io import InputStore, LocalInputs, LocalOutputs, OutputStore
from ppa.state.models import DealState, Question


class AgentResult(BaseModel):
    updates: dict[str, Any] = {}       # dotted path -> value; must sit under one of agent.writes
    questions: list[Question] = []
    notes: list[str] = []
    stopped: bool = False        # it could not do its job (model down, nothing usable read): never shown as done


@dataclass
class RunContext:
    deal_id: str
    run_ts: str
    run_dir: Path                      # data/runs/<deal>/<run_ts>/
    upload_dir: Path                   # data/uploads/<deal>/
    log: Callable[[str], None] = lambda msg: None
    options: dict[str, Any] = field(default_factory=dict)
    llm: ModelPort | None = None       # ppa.llm.provider.LLMClient, created lazily by the runner (LazyLLM)
    inputs: InputStore | None = None   # uploaded files; defaults to the upload folder
    outputs: OutputStore | None = None # run outputs; defaults to the run folder

    def __post_init__(self):
        if self.inputs is None:
            self.inputs = LocalInputs(self.upload_dir)
        if self.outputs is None:
            self.outputs = LocalOutputs(self.run_dir)

    def llm_dir(self, agent: str, call_id: str) -> Path:
        """Clean per-call working folder for an isolated model call (never repo root or home)."""
        p = self.run_dir / "llm" / agent / call_id
        p.mkdir(parents=True, exist_ok=True)
        return p


class Agent(ABC):
    name: str = ""
    title: str = ""
    phase: int = 1                     # 1 = Sprint 1, 2/3 = later milestones
    built: bool = True
    reads: list[str] = []
    writes: list[str] = []
    required: list[str] = []
    description: str = ""
    spec: Any = None                   # ppa.agents.specs.AgentSpec, attached by the registry

    def precheck(self, state: DealState) -> str | None:
        """Return a reason string if the agent cannot run yet (missing inputs), else None."""
        return None

    @abstractmethod
    def run(self, state: DealState, ctx: RunContext) -> AgentResult: ...


class PlannedAgent(Agent):
    """Placeholder for agents scheduled in later milestones: visible on the board, never run."""
    built = False

    def run(self, state: DealState, ctx: RunContext) -> AgentResult:  # pragma: no cover
        raise NotImplementedError(f"{self.name} is planned for phase {self.phase}")
