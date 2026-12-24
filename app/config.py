import enum
import logging
from typing import Annotated

import pydantic
import pydantic_settings

logger = logging.getLogger(__name__)


class BedrockGuardrailConfig(pydantic.BaseModel):
    id: str = pydantic.Field(
        ...,
        pattern=r"^(|([a-z0-9-:.]+)|(arn:aws(-[^:]+)?:bedrock:[a-z0-9-]{1,20}:[0-9]{12}:guardrail/[a-z0-9-:.]+))$",
    )
    version: str = pydantic.Field(..., pattern=r"^(([0-9]{1,8})|(DRAFT))$")


class BedrockModelConfig(pydantic.BaseModel):
    model_id: str
    inference_profile: str = pydantic.Field(
        ...,
        pattern=r"^((arn:aws:bedrock:(|[0-9a-z-]{0,20}):(|[0-9]{12}):(inference-profile|application-inference-profile)/[a-zA-Z0-9-:.]+)|([a-zA-Z0-9-:.]+))$",
    )
    guardrails: BedrockGuardrailConfig | None = None


class BedrockConfig(pydantic.BaseModel):
    claude_sonnet: BedrockModelConfig = pydantic.Field(
        ..., description="Bedrock Claude Sonnet model configuration"
    )


def _parse_bedrock_model_config(v: str) -> BedrockModelConfig:
    """Parse Bedrock model config from string format.

    Expected format: 'model_id,inference_profile[,guardrail_id:guardrail_version]'
    """
    if not isinstance(v, str):
        msg = "Bedrock model config must be a string in the format 'model_id,inference_profile[,guardrail_id:guardrail_version]'"
        raise ValueError(msg)

    s = v.strip()
    parts = [p.strip() for p in s.split(",")]

    if len(parts) < 2:
        msg = "Bedrock model config must have at least model_id and inference_profile"
        raise ValueError(msg)

    (model_id, inference_profile) = parts[0:2]

    guardrails = None

    if len(parts) > 2:
        # A guardrail version is only ever digits or DRAFT, so it never contains
        # a colon - the last one separates it from an id that may contain several.
        (guardrail_id, separator, guardrail_version) = parts[2].rpartition(":")

        if not separator:
            msg = "guardrail must be in the format 'guardrail_id:guardrail_version'"
            raise ValueError(msg)

        guardrails = BedrockGuardrailConfig(
            id=guardrail_id,
            version=guardrail_version,
        )

    try:
        return BedrockModelConfig(
            model_id=model_id,
            inference_profile=inference_profile,
            guardrails=guardrails,
        )
    except pydantic.ValidationError as e:
        msg = f"invalid Bedrock model config: {e}"
        raise ValueError(msg) from e


def _parse_reference_options(v: str) -> list[dict[str, str]]:
    """Parse a packed 'Label One|SHORT,Label Two' string into option dicts.

    Expected format: comma-separated entries, each 'label' or 'label|short label'.
    The label is the identity of an option, so duplicate labels (ignoring case)
    are rejected; the optional short label is display-only and need not be unique.
    """
    if not isinstance(v, str):
        msg = (
            "Reference option list must be a string in the format "
            "'Label One|SHORT,Label Two'"
        )
        raise ValueError(msg)

    if not v.strip():
        msg = "Reference option list must contain at least one entry"
        raise ValueError(msg)

    options: list[dict[str, str]] = []

    for entry in v.split(","):
        label, separator, short_label = (part.strip() for part in entry.partition("|"))
        if not label:
            msg = "reference option list must not contain empty entries"
            raise ValueError(msg)

        option = {"label": label}
        if separator:
            if not short_label:
                msg = f"reference option {label!r} has an empty short label"
                raise ValueError(msg)
            option["shortLabel"] = short_label
        options.append(option)

    if len({option["label"].casefold() for option in options}) != len(options):
        msg = "reference option list must not contain duplicate entries"
        raise ValueError(msg)

    return options


class SearchApiAuth(enum.StrEnum):
    """How the API says who it is to the search service."""

    NONE = "none"
    WEB_IDENTITY = "web-identity"


class AppConfig(pydantic_settings.BaseSettings):
    model_config = pydantic_settings.SettingsConfigDict()
    python_env: str | None = None
    host: str = "127.0.0.1"
    port: int = 8085
    log_config: str | None = None
    mongo_uri: str | None = None
    mongo_database: str = "rpa-ai-guidance-hub-api"
    mongo_truststore: str = "TRUSTSTORE_CDP_ROOT_CA"
    floci_endpoint_url: str | None = None
    conversions_sqs_queue_url: str = pydantic.Field(
        ...,
        description=(
            "The URL of the queue that documents to convert go through "
            "(rpa_ai_guidance_hub_conversions)"
        ),
    )
    conversions_concurrency: int = pydantic.Field(
        2,
        ge=1,
        description=(
            "How many documents one instance converts at once: more than one, so "
            "that others still get through while one is slow or failing"
        ),
    )
    source_docs_s3_bucket: str = pydantic.Field(
        ..., description="Bucket cdp-uploader deposits scanned source documents into"
    )
    aws_account: str | None = pydantic.Field(
        ...,
        pattern=r"^[0-9]{12}$",
        description="AWS account ID for Bedrock and other services",
    )
    aws_region: str = pydantic.Field(
        default="eu-west-2", description="AWS region for Bedrock and other services"
    )
    managed_docs_s3_bucket: str = pydantic.Field(
        ...,
        description="Bucket managed document and its pictures are stored in",
    )
    http_proxy: pydantic.HttpUrl | None = None
    enable_metrics: bool = False
    feature_sbi_bookmarks: bool = pydantic.Field(
        default=False,
        description="Whether a guide can be bookmarked to an SBI, as well as to a Case ID",
    )
    search_api_base_url: str = pydantic.Field(
        ...,
        description="The search service's address, for search in one guide and by title",
    )
    search_api_auth: SearchApiAuth = pydantic.Field(
        default=SearchApiAuth.NONE,
        description=(
            "How requests to the search service are authenticated: none, or "
            "web-identity (an AWS STS web identity token as a bearer token)"
        ),
    )
    search_api_audience: str = pydantic.Field(
        default="rpa_ai_guidance_hub_search",
        min_length=1,
        description="Audience of the web identity token sent to the search service",
    )
    web_identity_token_duration_seconds: int = pydantic.Field(
        default=300,
        ge=60,
        le=3600,
        description="How long each web identity token is asked to last",
    )
    web_identity_token_early_refresh_ms: int = pydantic.Field(
        default=60000,
        ge=0,
        description="How long before it expires a web identity token is replaced",
    )
    search_rebuild_concurrency: int = pydantic.Field(
        default=4,
        ge=1,
        description="How many guides a rebuild of the search index gives the search service at once",
    )
    tracing_header: str = "x-cdp-request-id"
    staging_retention_seconds: int = pydantic.Field(
        default=14400,  # 4 hours in seconds
        description="Number of seconds to retain a staged document's minimal parse while awaiting user action",
    )
    guide_batch_retention_seconds: int = pydantic.Field(
        default=86400,  # 24 hours in seconds
        ge=1,
        description="Number of seconds to retain a batch of uploaded guides, and their staged documents, while awaiting review",
    )
    claude_sonnet_model_config: Annotated[
        BedrockModelConfig, pydantic_settings.NoDecode
    ] = pydantic.Field(..., validation_alias="CLAUDE_SONNET_MODEL_CONFIG")
    reference_schemes: Annotated[list[dict[str, str]], pydantic_settings.NoDecode] = (
        pydantic.Field(..., validation_alias="REFERENCE_SCHEMES")
    )
    reference_audiences: Annotated[list[dict[str, str]], pydantic_settings.NoDecode] = (
        pydantic.Field(..., validation_alias="REFERENCE_AUDIENCES")
    )
    reference_systems: Annotated[list[dict[str, str]], pydantic_settings.NoDecode] = (
        pydantic.Field(..., validation_alias="REFERENCE_SYSTEMS")
    )
    reference_guidance_types: Annotated[
        list[dict[str, str]], pydantic_settings.NoDecode
    ] = pydantic.Field(..., validation_alias="REFERENCE_GUIDANCE_TYPES")
    use_auth: bool = pydantic.Field(
        default=False,
        description="Whether to enable authentication for API routes (default: False)",
    )
    cdp_jwt_issuer: str | None = pydantic.Field(
        None, description="JWT issuer for CDP authentication, if any"
    )
    cdp_jwt_jwks_uri: str | None = pydantic.Field(
        None, description="JWKS URL for CDP authentication, if any"
    )

    @pydantic.field_validator("claude_sonnet_model_config", mode="before")
    @classmethod
    def validate_claude_sonnet_config(
        cls: type[AppConfig], v: str
    ) -> BedrockModelConfig:
        return _parse_bedrock_model_config(v)

    @pydantic.field_validator(
        "reference_schemes",
        "reference_audiences",
        "reference_systems",
        "reference_guidance_types",
        mode="before",
    )
    @classmethod
    def validate_reference_options(
        cls: type[AppConfig], v: str
    ) -> list[dict[str, str]]:
        return _parse_reference_options(v)

    @pydantic.model_validator(mode="after")
    def validate_auth_settings(self) -> AppConfig:
        """
        Require the issuer and JWKS URI whenever auth is on.
        """
        if not self.use_auth:
            return self

        missing = [
            name.upper()
            for name in ("cdp_jwt_issuer", "cdp_jwt_jwks_uri")
            if not getattr(self, name)
        ]

        if missing:
            msg = f"USE_AUTH is enabled but these are not set: {', '.join(missing)}"
            raise ValueError(msg)

        return self

    @pydantic.model_validator(mode="after")
    def validate_web_identity_token_settings(self) -> AppConfig:
        """
        Require a token to outlast its early refresh, or none would be reused.
        """
        duration_ms = self.web_identity_token_duration_seconds * 1000

        if self.web_identity_token_early_refresh_ms >= duration_ms:
            msg = (
                "WEB_IDENTITY_TOKEN_EARLY_REFRESH_MS must be shorter than "
                "WEB_IDENTITY_TOKEN_DURATION_SECONDS"
            )
            raise ValueError(msg)

        return self

    @pydantic.computed_field  # type: ignore[misc]
    def bedrock(self) -> BedrockConfig:
        """Bedrock configuration computed from Claude Sonnet model config."""
        return BedrockConfig(claude_sonnet=self.claude_sonnet_model_config)


_config: AppConfig | None = None


def get_config() -> AppConfig:
    global _config

    if _config is not None:
        return _config

    try:
        _config = AppConfig()  # type: ignore[call-arg]
        return _config
    except pydantic.ValidationError as e:
        error_details = [
            {
                "field": ".".join(str(loc) for loc in error["loc"]),
                "type": error["type"],
                "message": error["msg"],
            }
            for error in e.errors()
        ]

        error_strings = [
            f"Field '{error['field']}' {error['message']}" for error in error_details
        ]

        msg = f"Config validation failed with errors: {', '.join(error_strings)}"
        logger.error(msg)
        raise RuntimeError(msg) from None
