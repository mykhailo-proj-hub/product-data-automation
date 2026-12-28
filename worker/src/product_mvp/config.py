from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "local"
    log_level: str = "INFO"
    database_url: SecretStr = Field(repr=False)
    p1_table_projection_enabled: bool = True
    p1_projector_url: SecretStr | None = Field(default=None, repr=False)
    p1_scrubber_url: SecretStr | None = Field(default=None, repr=False)
    p1_project_id: str | None = None
    p1_run_id: int | None = Field(default=None, gt=0)

    google_enabled: bool = False
    writeback_allowed_targets: tuple[str, ...] = ()
    writeback_transport_enabled: bool = False
    writeback_profile: Literal["LEGACY", "TEST_MVP_CREATED_FILES_V1"] = "LEGACY"
    writeback_test_mvp_allowed_targets: tuple[str, ...] = ()
    google_test_mvp_token_file: Path = Path(
        "/run/secrets/google-token-test-mvp/google_token.json"
    )
    m01_runtime_base_context: str = ""
    google_oauth_client_file: Path = Path(
        "/run/secrets/google_oauth_client.json"
    )
    google_token_file: Path = Path(
        "/run/secrets/google-token/google_token.json"
    )
    google_expected_email: str = ""
    google_request_timeout_seconds: int = 30
    google_header_scan_max_rows: int = 30
    google_header_sample_data_rows: int = 10
    google_schema_max_columns: int = 300
    google_part_scan_max_rows: int = 10_000
    google_grid_read_max_cells: int = 50_000

    ai_enabled: bool = False
    runtime_bridge_enabled: bool = False
    runtime_bridge_live_enabled: bool = False
    collection_runtime_mode: Literal["DISABLED", "HTTP_HTML_V1", "HTTP_DOCUMENT_V2"] = "DISABLED"
    collection_document_installation_file: Path | None = None
    collection_document_request_key_file: Path | None = Field(default=None,repr=False)
    collection_document_receipt_key_file: Path | None = Field(default=None,repr=False)
    collection_storage_root: Path = Path("/app/storage/m02")
    collection_storage_root_id: str = Field(default="m02-local-v1", min_length=1, max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    collection_poll_seconds: int = Field(default=2, ge=1, le=30)
    collection_worker_slots: int = Field(default=1, ge=1, le=8)
    runtime_bridge_token_file: Path = Path("/run/secrets/runtime_bridge_token")
    project_config_root: Path = Path("/app/config/projects")
    openai_api_key_file: Path = Path("/run/secrets/openai_api_key")
    # Paid M02 search fallback (PAR-Q02, Tavily); off unless explicitly enabled.
    search_enabled: bool = False
    tavily_api_key_file: Path = Path("/run/secrets/tavily_api_key")
    openai_primary_model: str = "gpt-5.6-luna"
    openai_escalation_model: str = "gpt-5.6-terra"
    openai_escalation_target_percent: int = 15
    openai_escalation_hard_cap_percent: int = 20
    openai_budget_warning_usd: float = 10.0
    openai_budget_critical_usd: float = 15.0
    openai_budget_hard_stop_usd: float = 20.0
    openai_max_output_tokens: int = 2_000
    openai_primary_input_price_per_million: float = 0.20
    openai_primary_cached_input_price_per_million: float = 0.02
    openai_primary_output_price_per_million: float = 1.20
    openai_escalation_input_price_per_million: float = 2.00
    openai_escalation_cached_input_price_per_million: float = 0.20
    openai_escalation_output_price_per_million: float = 12.00

    browser_concurrency: int = 1
    rules_xlsx_path: Path = Path(
        "/app/reference/rules/Правила_заповнення_товарних_полів.xlsx"
    )
    column_selection_csv_path: Path = Path(
        "/app/reference/product_column_selection.csv"
    )
    historical_sheets_root: Path = Path("/app/reference/google_sheets_csv")
    benchmark_root: Path = Path("/app/benchmarks")
    storage_root: Path = Path("/app/storage")

    @model_validator(mode="after")
    def validate_safety_limits(self) -> "Settings":
        # Validate explicit test configuration before any credential-file check.
        if self.writeback_profile != "LEGACY":
            from product_mvp.integrations.google.writeback_policy import configured_policy
            configured_policy(self)
        if self.search_enabled:
            raise HTTPException(status_code=503, detail={'code': 'SEARCH_ACCOUNTING_UNAVAILABLE'})
        if self.collection_runtime_mode != "DISABLED" and not self.collection_storage_root.is_absolute():
            raise ValueError("Enabled collection requires an absolute COLLECTION_STORAGE_ROOT")
        if self.collection_runtime_mode == "HTTP_DOCUMENT_V2" and any(path is None or not path.is_absolute() for path in (
                self.collection_document_installation_file,self.collection_document_request_key_file,self.collection_document_receipt_key_file)):
            raise ValueError("Document runtime requires explicit absolute installation and private channel key files")
        if self.ai_enabled and not self.openai_api_key_file.is_file():
            raise ValueError("AI_ENABLED=true requires a local OPENAI_API_KEY_FILE")

        if self.google_enabled and not self.google_token_file.is_file():
            raise ValueError(
                "GOOGLE_ENABLED=true requires a local Google token in secrets/"
            )
        if self.google_enabled and not self.google_expected_email.strip():
            raise ValueError("GOOGLE_ENABLED=true requires GOOGLE_EXPECTED_EMAIL")

        if not 5 <= self.google_request_timeout_seconds <= 120:
            raise ValueError("Google request timeout must be between 5 and 120 seconds")
        if not 1 <= self.google_header_scan_max_rows <= 100:
            raise ValueError("Google header scan must be between 1 and 100 rows")
        if not 1 <= self.google_header_sample_data_rows <= 50:
            raise ValueError("Google header data sample must be between 1 and 50 rows")
        if not 1 <= self.google_schema_max_columns <= 1000:
            raise ValueError("Google schema scan must be between 1 and 1000 columns")
        if not 1 <= self.google_part_scan_max_rows <= 100_000:
            raise ValueError("Google Part # scan must be between 1 and 100000 rows")
        if not 1_000 <= self.google_grid_read_max_cells <= 100_000:
            raise ValueError(
                "Google bounded grid read must be between 1000 and 100000 cells"
            )

        if not (
            0
            <= self.openai_escalation_target_percent
            <= self.openai_escalation_hard_cap_percent
            <= 20
        ):
            raise ValueError("Terra routing must satisfy 0 <= target <= hard cap <= 20")

        if not 200 <= self.openai_max_output_tokens <= 10_000:
            raise ValueError("OpenAI max output tokens must be between 200 and 10000")

        prices = (
            self.openai_primary_input_price_per_million,
            self.openai_primary_cached_input_price_per_million,
            self.openai_primary_output_price_per_million,
            self.openai_escalation_input_price_per_million,
            self.openai_escalation_cached_input_price_per_million,
            self.openai_escalation_output_price_per_million,
        )
        if any(price < 0 for price in prices):
            raise ValueError("OpenAI token prices cannot be negative")

        if not (
            0
            < self.openai_budget_warning_usd
            < self.openai_budget_critical_usd
            < self.openai_budget_hard_stop_usd
        ):
            raise ValueError("OpenAI budget thresholds must be strictly increasing")

        if self.browser_concurrency not in (1, 2):
            raise ValueError("Local browser concurrency must be 1 or 2")

        return self

    def openai_api_key_value(self) -> SecretStr:
        if not self.ai_enabled:
            raise RuntimeError("OpenAI integration is disabled")
        value = self.openai_api_key_file.read_text(encoding="utf-8").strip()
        if not value:
            raise ValueError("OpenAI API key file is empty")
        return SecretStr(value)

    def public_safety_config(self) -> dict[str, object]:
        return {
            "app_env": self.app_env,
            "google_enabled": self.google_enabled,
            "google_access_mode": "read_only",
            "google_account_locked": bool(self.google_expected_email.strip()),
            "ai_enabled": self.ai_enabled,
            "openai_primary_model": self.openai_primary_model,
            "openai_escalation_model": self.openai_escalation_model,
            "openai_escalation_target_percent": self.openai_escalation_target_percent,
            "openai_escalation_hard_cap_percent": self.openai_escalation_hard_cap_percent,
            "openai_budget_thresholds_usd": {
                "warning": self.openai_budget_warning_usd,
                "critical": self.openai_budget_critical_usd,
                "hard_stop": self.openai_budget_hard_stop_usd,
            },
            "openai_max_output_tokens": self.openai_max_output_tokens,
            "browser_concurrency": self.browser_concurrency,
            "original_sheet_writeback_enabled": False,
            "secrets_exposed": False,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
