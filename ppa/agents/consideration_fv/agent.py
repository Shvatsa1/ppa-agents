"""Placeholder. Not in BUILT. Wave 2 replaces run()."""
from ppa.agents.base import Agent, AgentResult


class ConsiderationFvAgent(Agent):
    name = "consideration_fv"
    title = "Earn-out & Consideration FV"
    phase = 2
    built = False
    reads = ["consideration", "deal.valuation_date", "deal.base_unit", "deal.currency", "financials", "comparables", "wacc", "files"]
    writes = ["consideration_fv"]
    required = ["deal.valuation_date"]

    def run(self, state, ctx) -> AgentResult:
        raise NotImplementedError("consideration_fv is not built")
