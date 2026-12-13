"""Placeholder. Not in BUILT. Wave 2 replaces run()."""
from ppa.agents.base import Agent, AgentResult


class ComparablesAgent(Agent):
    name = "comparables"
    title = "Comparables"
    phase = 2
    built = False
    reads = ["files", "deal.valuation_date", "deal.currency", "financials", "supporting"]
    writes = ["comparables"]
    required = ["deal.valuation_date"]

    def run(self, state, ctx) -> AgentResult:
        raise NotImplementedError("comparables is not built")
