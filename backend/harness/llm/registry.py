"""Provider selection: settings in, `ModelAdapter` out."""
from core.config import get_settings
from core.errors import ConfigurationError
from core.providers import provider_config, require_configured
from harness.llm.base import ModelAdapter
from harness.llm.openai_compatible import OpenAICompatibleAdapter

settings = get_settings()


def build_adapter(model: str = "") -> ModelAdapter:
    """Adapter for the configured provider.

    `HARNESS_MODEL` overrides the provider's own default, so the workbench can
    run a stronger model than the sidebar chat without a second API key.
    """
    cfg = provider_config()
    require_configured(cfg)
    return OpenAICompatibleAdapter(cfg, model=model or settings.harness_model)


def build_reviewer() -> ModelAdapter | None:
    """Opt in by model name. Never reuse the main key for a different endpoint."""
    model = settings.harness_reviewer_model.strip()
    if not model:
        return None
    provider = (settings.harness_reviewer_provider.strip() or settings.ai_provider).lower()
    if provider not in {"deepseek", "gemini", "zhipu", "openai", "custom"}:
        raise ConfigurationError("独立审查模型需要已知的 OpenAI 兼容供应商")
    cfg = provider_config(provider)
    if settings.harness_reviewer_api_key:
        cfg["key"] = settings.harness_reviewer_api_key
    if not cfg["url"] or not cfg["key"]:
        raise ConfigurationError(f"请检查独立审查供应商 {provider} 的 API URL 和 API Key")
    return OpenAICompatibleAdapter(cfg, model=model)
