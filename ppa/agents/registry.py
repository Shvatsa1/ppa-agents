"""The agents. Order here is display order only; run order comes from the dependency graph in
ppa/orchestrator/graph.py, derived from reads/writes.

Responsibilities, inputs, outputs and checks live in ppa/agents/specs.py. Built agents declare their own
reads/writes (tests/test_specs.py asserts they match the spec); planned agents take them from the spec.
"""
from __future__ import annotations

from ppa.agents.assembly.agent import AssemblyAgent
from ppa.agents.base import Agent, PlannedAgent
from ppa.agents.comparables.agent import ComparablesAgent
from ppa.agents.consideration_fv.agent import ConsiderationFvAgent
from ppa.agents.contributory_assets.agent import ContributoryAssetsAgent
from ppa.agents.customer_contracts.agent import CustomerContractsAgent
from ppa.agents.customer_relationships.agent import CustomerRelationshipsAgent
from ppa.agents.data_entry.agent import DataEntryAgent
from ppa.agents.dcf.agent import DcfAgent
from ppa.agents.spa_reader.agent import SpaReaderAgent
from ppa.agents.wacc.agent import WaccAgent
from ppa.agents.specs import SPECS, AgentSpec

BUILT: dict[str, type[Agent]] = {
    "data_entry": DataEntryAgent,
    "customer_relationships": CustomerRelationshipsAgent,
    "contributory_assets": ContributoryAssetsAgent,
    "dcf": DcfAgent,
    "customer_contracts": CustomerContractsAgent,
    "comparables": ComparablesAgent,
    "wacc": WaccAgent,
    "consideration_fv": ConsiderationFvAgent,
    "spa_reader": SpaReaderAgent,
    "assembly": AssemblyAgent,
}
# What the app runs and shows. The other agents stay in specs.py as the plan (Agent Tracker), not in the app.
# Journey order (spec 01): data_entry, customer_relationships, contributory_assets, dcf,
# customer_contracts, comparables, wacc, consideration_fv, spa_reader.
ACTIVE = ("data_entry", "customer_relationships", "contributory_assets", "dcf",
          "customer_contracts", "comparables", "wacc", "consideration_fv", "spa_reader", "assembly")
# Wave 1 placeholders. Packages exist; they are not built and not run. build/integration adds each name
# to BUILT and ACTIVE when its wave 2 branch is merged.
PLANNED = ()


def _planned(spec: AgentSpec) -> Agent:
    cls = type(f"{spec.name.title().replace('_', '')}Agent", (PlannedAgent,), {
        "name": spec.name, "title": spec.title, "phase": spec.phase, "reads": list(spec.reads),
        "writes": list(spec.writes), "required": list(spec.required), "description": spec.purpose,
    })
    return cls()


def all_agents() -> list[Agent]:
    out: list[Agent] = []
    for spec in SPECS:
        agent = BUILT[spec.name]() if spec.name in BUILT else _planned(spec)
        agent.spec = spec
        agent.title = spec.title
        out.append(agent)
    return out


def agents_by_name() -> dict[str, Agent]:
    return {a.name: a for a in all_agents()}


def active_agents() -> list[Agent]:
    return [a for a in all_agents() if a.name in ACTIVE]
