"""Configuration for the standalone Harness."""
import os
from importlib.util import find_spec
from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.paths import DEFAULT_VAR_DIR, PROJECT_ROOT, resolve


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    var_dir: str = str(DEFAULT_VAR_DIR)
    pricing_file: str = ""
    ai_provider: str = "deepseek"
    deepseek_api_key: str = ""
    deepseek_thinking: bool = False
    deepseek_model: str = "deepseek-chat"
    deepseek_api_url: str = "https://api.deepseek.com/v1/chat/completions"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.0-flash"
    gemini_api_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    zhipu_api_key: str = ""
    zhipu_model: str = "glm-4.7-flash"
    zhipu_api_url: str = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_api_url: str = "https://api.openai.com/v1/chat/completions"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3"
    custom_api_url: str = ""
    custom_api_key: str = ""
    custom_model: str = ""

    harness_write_approval: bool = True
    harness_preset: str = "standard"
    harness_model: str = ""
    harness_reviewer_model: str = ""
    harness_reviewer_provider: str = ""
    harness_reviewer_api_key: str = ""
    harness_reviewer_timeout_seconds: float = Field(5, gt=0, le=120)
    harness_max_steps: int = Field(32, ge=1)
    harness_stream_timeout_seconds: float = Field(300, gt=0)
    harness_max_tokens: int = Field(8192, ge=1)
    harness_context_budget_tokens: int = Field(48000, ge=1)
    harness_shell_enabled: bool | None = None
    harness_mcp_enabled: bool = True
    harness_mcp_config: str = ""
    # Availability mounts the standalone Windows Desktop MCP server in local sessions.
    harness_desktop_enabled: bool = os.name == "nt" and all(
        find_spec(module) is not None for module in ("win32gui", "pywinauto", "PIL")
    )
    harness_shell_timeout_seconds: int = Field(30, ge=1)
    harness_shell_max_output_bytes: int = Field(32768, ge=1)
    harness_workspace_quota_mb: int = Field(64, ge=1)
    harness_search_url: str = ""
    harness_corpus_enabled: bool = False
    harness_corpus_dir: str = "data/corpus"
    harness_subagent_enabled: bool = True
    harness_subagent_max_depth: int = Field(1, ge=0)
    harness_subagent_max_per_session: int = Field(16, ge=0)
    harness_subagent_max_steps: int = Field(8, ge=1)
    harness_subagent_timeout_seconds: int = Field(300, ge=1)

    @model_validator(mode="after")
    def resolve_paths(self):
        self.var_dir = resolve(self.var_dir)
        self.harness_corpus_dir = resolve(self.harness_corpus_dir)
        if self.pricing_file:
            self.pricing_file = resolve(self.pricing_file)
        if self.harness_mcp_config:
            self.harness_mcp_config = resolve(self.harness_mcp_config)
        if self.harness_desktop_enabled and os.name != "nt":
            raise ValueError("桌面工具目前仅支持 Windows")
        return self

    @property
    def sqlite_path(self) -> Path:
        return Path(self.var_dir) / "harness.sqlite3"

    @property
    def harness_workspace_dir(self) -> str:
        return str(Path(self.var_dir) / "workspaces")


@lru_cache()
def get_settings() -> Settings:
    return Settings()
