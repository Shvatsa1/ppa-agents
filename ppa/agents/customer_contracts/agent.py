"""Placeholder. Not in BUILT. Wave 2 replaces run()."""
from ppa.agents.base import Agent, AgentResult


class CustomerContractsAgent(Agent):
    name = "customer_contracts"
    title = "Customer Contracts"
    phase = 2
    built = False
    reads = ["files", "supporting", "financials", "intangibles.customer_relationships", "deal.valuation_date", "deal.base_unit", "deal.currency", "deal.fiscal_year_end"]
    writes = ["intangibles.customer_contracts"]
    required = ["deal.valuation_date", "deal.fiscal_year_end"]

    def run(self, state, ctx) -> AgentResult:
        raise NotImplementedError("customer_contracts is not built")
