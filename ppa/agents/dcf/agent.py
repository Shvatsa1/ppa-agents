"""Placeholder. Not in BUILT. Wave 2 replaces run()."""
from ppa.agents.base import Agent, AgentResult


class DcfAgent(Agent):
    name = "dcf"
    title = "DCF / BEV"
    phase = 2
    built = False
    reads = ["financials", "files", "deal.valuation_date", "deal.base_unit", "consideration", "consideration_fv", "comparables", "wacc"]
    writes = ["dcf"]
    required = ["financials", "deal.valuation_date"]

    def run(self, state, ctx) -> AgentResult:
        raise NotImplementedError("dcf is not built")
