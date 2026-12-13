"""Placeholder. Not in BUILT. Wave 2 replaces run()."""
from ppa.agents.base import Agent, AgentResult


class ContributoryAssetsAgent(Agent):
    name = "contributory_assets"
    title = "Contributory Asset Charges"
    phase = 2
    built = False
    reads = ["files", "supporting", "financials", "deal.base_unit", "deal.currency", "deal.valuation_date"]
    writes = ["intangibles.workforce", "intangibles.contributory_assets"]
    required = ["financials"]

    def run(self, state, ctx) -> AgentResult:
        raise NotImplementedError("contributory_assets is not built")
