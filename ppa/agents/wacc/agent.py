"""Placeholder. Not in BUILT. Wave 2 replaces run()."""
from ppa.agents.base import Agent, AgentResult


class WaccAgent(Agent):
    name = "wacc"
    title = "WACC"
    phase = 2
    built = False
    reads = ["files", "deal.valuation_date", "deal.currency", "financials", "intangibles.customer_relationships", "supporting", "comparables"]
    writes = ["wacc"]
    required = ["deal.valuation_date"]

    def run(self, state, ctx) -> AgentResult:
        raise NotImplementedError("wacc is not built")
