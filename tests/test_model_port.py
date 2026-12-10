"""Agents reach a model only through ModelPort; the provider boundary (LLMClient) and the runner's LazyLLM
implement it, so every call keeps validation, retries and the verbatim exchange log."""
from ppa.llm.port import ModelPort
from ppa.llm.provider import LLMClient, MockProvider
from ppa.orchestrator.runner import LazyLLM


def test_client_and_lazy_client_are_model_ports():
    assert isinstance(LLMClient(MockProvider()), ModelPort)
    assert isinstance(LazyLLM(lambda rec: None), ModelPort)
