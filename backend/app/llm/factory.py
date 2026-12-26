"""
Factory that resolves the active `LLMProvider` implementation from config.

This is the single place in the codebase that knows about concrete provider
classes. Everything else (agents, services, API routes) depends only on
`app.llm.base.LLMProvider`.
"""
from functools import lru_cache
from importlib import import_module
from typing import Callable, Dict

from app.config import Settings, get_settings
from app.llm.base import LLMProvider, LLMProviderError

_REGISTRY: Dict[str, Callable[[Settings], LLMProvider]] = {}


def register_provider(name: str, factory: Callable[[Settings], LLMProvider]) -> None:
    """Registers a provider factory under a configuration key.

    Kept as a public function (rather than a hardcoded dict literal) so a
    future agent module can register an additional provider without editing
    this file.
    """
    _REGISTRY[name] = factory


def _builtin_provider(name: str, class_name: str) -> Callable[[Settings], LLMProvider]:
    """Load a provider's SDK on first use. Together the SDKs take about 60 MB of memory."""
    def create(settings: Settings) -> LLMProvider:
        module = import_module(f"app.llm.providers.{name}_provider")
        return getattr(module, class_name)(settings)

    return create


def _register_builtin_providers() -> None:
    register_provider("azure_openai", _builtin_provider("azure_openai", "AzureOpenAIProvider"))
    register_provider("openai", _builtin_provider("openai", "OpenAIProvider"))
    register_provider("anthropic", _builtin_provider("anthropic", "AnthropicProvider"))
    register_provider("gemini", _builtin_provider("gemini", "GeminiProvider"))
    register_provider("bedrock", _builtin_provider("bedrock", "BedrockProvider"))


_register_builtin_providers()


@lru_cache
def get_llm_provider(provider_override: str | None = None) -> LLMProvider:
    """Returns the configured LLM provider instance (cached per process).

    Args:
        provider_override: if given, bypasses `settings.LLM_PROVIDER` - used
            by the Settings page / API config endpoint to test a provider
            before saving it as the default.
    """
    settings = get_settings()
    provider_key = provider_override or settings.LLM_PROVIDER
    if provider_key == "router":
        from app.llm.router import ModelRouter
        from app.llm.metering import UsageMeter
        return ModelRouter(settings, _get_model_provider, UsageMeter(settings, persist=True))
    factory = _REGISTRY.get(provider_key)
    if factory is None:
        raise LLMProviderError(
            f"Unknown LLM provider '{provider_key}'. Registered providers: "
            f"{list(_REGISTRY.keys())}"
        )
    from app.llm.metering import MeteredProvider, UsageMeter

    return MeteredProvider(factory(settings), UsageMeter(settings, persist=True))
@lru_cache
def _get_model_provider(provider_key: str, model: str) -> LLMProvider:
    factory = _REGISTRY.get(provider_key)
    if factory is None or provider_key == "router":
        raise LLMProviderError(f"Unknown routed LLM provider '{provider_key}'")
    settings = get_settings()
    # "configured" preserves the provider's existing model/deployment. This
    # is especially important for Azure, where deployment names are chosen by
    # the account owner and cannot be inferred from a public model ID.
    if model == "configured":
        return factory(settings)
    settings = settings.model_copy(update={"LLM_MODEL": model})
    if provider_key == "azure_openai":
        settings = settings.model_copy(update={"AZURE_OPENAI_DEPLOYMENT": model})
    return factory(settings)
