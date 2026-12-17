"""Tests for application configuration parsing and the config singleton."""

import logging

import pydantic
import pytest

from app import config

VALID_PROFILE = (
    "arn:aws:bedrock:eu-west-2:123456789012:application-inference-profile/test-profile"
)
VALID_MODEL = "anthropic.claude-sonnet-4-6"

# The four reference-data fields are all required, so every direct AppConfig(...)
# construction below needs these too - spread this in alongside CLAUDE_SONNET_MODEL_CONFIG.
VALID_REFERENCE_KWARGS = {
    "REFERENCE_SCHEMES": "Basic Payment Scheme,Not scheme-specific",
    "REFERENCE_AUDIENCES": "Caseworker,Customer",
    "REFERENCE_SYSTEMS": "Siti Agri,CRM",
    "REFERENCE_GUIDANCE_TYPES": "Process guide",
}

# One id per branch of the BedrockGuardrailConfig.id pattern, including the
# colon-bearing forms the pattern permits.
GUARDRAIL_IDS = [
    "",
    "pii-filter",
    "pii.filter-2",
    "foo:bar",
    "a:b:c:d",
    "arn:aws:bedrock:eu-west-2:123456789012:guardrail/pii",
    "arn:aws-cn:bedrock:cn-north-1:123456789012:guardrail/pii",
]


@pytest.fixture
def unset_config_singleton():
    """Clear the cached AppConfig so get_config() rebuilds, then restore it."""
    original = config._config
    config._config = None
    yield
    config._config = original


class TestParseBedrockModelConfig:
    """The packed 'model_id,inference_profile[,guardrail_id:version]' string."""

    def test_parses_model_id_and_inference_profile(self):
        parsed = config._parse_bedrock_model_config(f"{VALID_MODEL},{VALID_PROFILE}")

        assert parsed.model_id == VALID_MODEL
        assert parsed.inference_profile == VALID_PROFILE
        assert parsed.guardrails is None

    def test_strips_whitespace_around_each_part(self):
        parsed = config._parse_bedrock_model_config(
            f"  {VALID_MODEL} , {VALID_PROFILE}  "
        )

        assert parsed.model_id == VALID_MODEL
        assert parsed.inference_profile == VALID_PROFILE

    @pytest.mark.parametrize("guardrail_id", GUARDRAIL_IDS)
    @pytest.mark.parametrize("guardrail_version", ["1", "12345678", "DRAFT"])
    def test_round_trips_every_id_the_model_accepts(
        self, guardrail_id, guardrail_version
    ):
        """The parser must not be stricter than BedrockGuardrailConfig itself.

        An id may contain colons - both the short-id character class and the ARN
        form permit them - while a version never can, so the packed value has to
        split on the last colon rather than the first.
        """
        config.BedrockGuardrailConfig(id=guardrail_id, version=guardrail_version)

        parsed = config._parse_bedrock_model_config(
            f"{VALID_MODEL},{VALID_PROFILE},{guardrail_id}:{guardrail_version}"
        )

        assert parsed.guardrails is not None
        assert parsed.guardrails.id == guardrail_id
        assert parsed.guardrails.version == guardrail_version

    def test_rejects_non_string_input(self):
        with pytest.raises(ValueError, match="must be a string"):
            config._parse_bedrock_model_config(1234)

    @pytest.mark.parametrize("value", ["", "only-a-model-id"])
    def test_rejects_fewer_than_two_parts(self, value):
        with pytest.raises(ValueError, match="at least model_id and inference_profile"):
            config._parse_bedrock_model_config(value)

    def test_wraps_model_validation_failure(self):
        # Underscores fall outside the inference-profile pattern.
        with pytest.raises(ValueError, match="invalid Bedrock model config"):
            config._parse_bedrock_model_config(f"{VALID_MODEL},bad_profile")

    def test_rejects_invalid_guardrail_version(self):
        with pytest.raises(pydantic.ValidationError):
            config._parse_bedrock_model_config(
                f"{VALID_MODEL},{VALID_PROFILE},my-guardrail:not-a-version"
            )

    def test_rejects_guardrail_without_a_version(self):
        with pytest.raises(ValueError, match="guardrail_id:guardrail_version"):
            config._parse_bedrock_model_config(
                f"{VALID_MODEL},{VALID_PROFILE},no-colon-here"
            )


class TestParseReferenceOptions:
    """The packed 'Label One|SHORT,Label Two' string."""

    def test_parses_an_ordered_list_of_labels(self):
        parsed = config._parse_reference_options(
            "Basic Payment Scheme,Not scheme-specific"
        )

        assert parsed == [
            {"label": "Basic Payment Scheme"},
            {"label": "Not scheme-specific"},
        ]

    def test_parses_an_optional_short_label_after_a_pipe(self):
        parsed = config._parse_reference_options(
            "Sustainable Farming Incentive (SFI)|SFI,Countryside Stewardship"
        )

        assert parsed == [
            {"label": "Sustainable Farming Incentive (SFI)", "shortLabel": "SFI"},
            {"label": "Countryside Stewardship"},
        ]

    def test_strips_whitespace_around_each_part(self):
        parsed = config._parse_reference_options("  Siti Agri | SA  ")

        assert parsed == [{"label": "Siti Agri", "shortLabel": "SA"}]

    def test_rejects_non_string_input(self):
        with pytest.raises(ValueError, match="must be a string"):
            config._parse_reference_options(1234)

    def test_rejects_an_empty_string(self):
        with pytest.raises(ValueError, match="at least one entry"):
            config._parse_reference_options("")

    def test_rejects_an_entry_with_an_empty_label(self):
        with pytest.raises(ValueError, match="empty entries"):
            config._parse_reference_options("One,,Two")

    def test_rejects_a_short_label_without_a_label(self):
        with pytest.raises(ValueError, match="empty entries"):
            config._parse_reference_options("|SFI")

    def test_rejects_an_empty_short_label(self):
        with pytest.raises(ValueError, match="empty short label"):
            config._parse_reference_options("Siti Agri|")

    def test_rejects_duplicate_labels_ignoring_case(self):
        with pytest.raises(ValueError, match="duplicate entries"):
            config._parse_reference_options("Siti Agri,siti agri")

    def test_duplicate_short_labels_are_allowed(self):
        parsed = config._parse_reference_options("One|X,Two|X")

        assert [option["shortLabel"] for option in parsed] == ["X", "X"]

    def test_one_empty_entry_fails_the_whole_value(self):
        """Fail-fast, not partial recovery - an empty entry never silently vanishes."""
        with pytest.raises(ValueError, match="empty entries"):
            config._parse_reference_options("Siti Agri,,CRM")


class TestAppConfig:
    """Field defaults and the derived Bedrock configuration."""

    def test_defaults(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.host == "127.0.0.1"
        assert cfg.port == 8085
        assert cfg.mongo_database == "rpa-ai-guidance-hub-api"
        assert cfg.mongo_truststore == "TRUSTSTORE_CDP_ROOT_CA"
        assert cfg.aws_region == "eu-west-2"
        assert cfg.tracing_header == "x-cdp-request-id"
        assert cfg.enable_metrics is False
        assert cfg.feature_sbi_bookmarks is False
        assert cfg.floci_endpoint_url is None
        # Required, so read back from the env default conftest.py seeds, not a
        # field default - source_docs_s3_bucket has none.
        assert cfg.source_docs_s3_bucket == "rpa-ai-guidance-hub-source-docs"
        assert cfg.http_proxy is None

    def test_starts_with_the_retired_search_settings_still_set(self, monkeypatch):
        """Environments set FEATURE_SEARCH_* until their config is tidied."""
        monkeypatch.setenv("FEATURE_SEARCH_ONE_GUIDE", "search-api")
        monkeypatch.setenv("FEATURE_SEARCH_ALL_GUIDES", "search-api")
        monkeypatch.setenv("FEATURE_SEARCH_ALL_TITLES", "search-api")

        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.search_api_base_url == "http://search.test"

    def test_works_two_messages_at_once_unless_told(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.conversions_concurrency == 2  # noqa: PLR2004 - the default

    def test_reads_the_queue_and_how_many_messages_to_work_at_once(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            CONVERSIONS_SQS_QUEUE_URL="http://floci:4566/000000000000/conversions",
            CONVERSIONS_CONCURRENCY="3",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.conversions_sqs_queue_url == (
            "http://floci:4566/000000000000/conversions"
        )
        assert cfg.conversions_concurrency == 3  # noqa: PLR2004

    def test_refuses_to_work_no_messages_at_once(self):
        with pytest.raises(pydantic.ValidationError):
            config.AppConfig(
                CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
                CONVERSIONS_CONCURRENCY="0",
                **VALID_REFERENCE_KWARGS,
            )

    def test_sbi_bookmarks_are_switched_on_by_their_setting(self, monkeypatch):
        monkeypatch.setenv("FEATURE_SBI_BOOKMARKS", "true")

        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.feature_sbi_bookmarks is True

    def test_validator_parses_the_packed_model_config(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.claude_sonnet_model_config.model_id == VALID_MODEL

    def test_bedrock_exposes_the_claude_sonnet_model(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.bedrock.claude_sonnet.model_id == VALID_MODEL
        assert cfg.bedrock.claude_sonnet.inference_profile == VALID_PROFILE

    def test_validator_parses_each_reference_option_list(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
        )

        assert cfg.reference_schemes[0] == {"label": "Basic Payment Scheme"}
        assert cfg.reference_audiences[0] == {"label": "Caseworker"}
        assert cfg.reference_systems[0] == {"label": "Siti Agri"}
        assert cfg.reference_guidance_types[0] == {"label": "Process guide"}

    def test_auth_settings_are_optional_while_auth_is_off(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
            use_auth=False,
            cdp_jwt_issuer=None,
            cdp_jwt_jwks_uri=None,
        )

        assert cfg.use_auth is False

    def test_accepts_auth_with_an_issuer_and_jwks_uri(self):
        cfg = config.AppConfig(
            CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
            **VALID_REFERENCE_KWARGS,
            use_auth=True,
            cdp_jwt_issuer="https://issuer.example",
            cdp_jwt_jwks_uri="https://issuer.example/.well-known/jwks.json",
        )

        assert cfg.use_auth is True

    @pytest.mark.parametrize(
        ("auth_settings", "missing"),
        [
            ((None, None), "CDP_JWT_ISSUER, CDP_JWT_JWKS_URI"),
            ((None, "https://issuer.example/jwks"), "CDP_JWT_ISSUER"),
            (("https://issuer.example", None), "CDP_JWT_JWKS_URI"),
            (("", ""), "CDP_JWT_ISSUER, CDP_JWT_JWKS_URI"),
        ],
    )
    def test_rejects_auth_without_an_issuer_or_jwks_uri(self, auth_settings, missing):
        # Both are passed explicitly: conftest.py seeds CDP_JWT_JWKS_URI in the env.
        issuer, jwks_uri = auth_settings

        with pytest.raises(pydantic.ValidationError, match=rf"not set: {missing} \["):
            config.AppConfig(
                CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
                **VALID_REFERENCE_KWARGS,
                use_auth=True,
                cdp_jwt_issuer=issuer,
                cdp_jwt_jwks_uri=jwks_uri,
            )

    def test_sends_the_search_service_no_token_unless_told(self):
        cfg = _config()

        assert cfg.search_api_auth is config.SearchApiAuth.NONE
        assert cfg.search_api_audience == "rpa_ai_guidance_hub_search"
        assert cfg.web_identity_token_duration_seconds == 300  # noqa: PLR2004
        assert cfg.web_identity_token_early_refresh_ms == 60000  # noqa: PLR2004

    def test_reads_how_to_authenticate_to_the_search_service(self, monkeypatch):
        monkeypatch.setenv("SEARCH_API_AUTH", "web-identity")
        monkeypatch.setenv("SEARCH_API_AUDIENCE", "another_audience")

        cfg = _config()

        assert cfg.search_api_auth is config.SearchApiAuth.WEB_IDENTITY
        assert cfg.search_api_audience == "another_audience"

    @pytest.mark.parametrize(
        "settings",
        [
            pytest.param({"search_api_auth": "basic"}, id="an unknown way"),
            pytest.param({"search_api_audience": ""}, id="no audience"),
            pytest.param(
                {"web_identity_token_duration_seconds": 59}, id="shorter than STS gives"
            ),
            pytest.param(
                {"web_identity_token_duration_seconds": 3601},
                id="longer than STS gives",
            ),
            pytest.param(
                {
                    "web_identity_token_duration_seconds": 60,
                    "web_identity_token_early_refresh_ms": 60000,
                },
                id="replaced as soon as it is issued",
            ),
        ],
    )
    def test_rejects_web_identity_settings_that_cannot_work(self, settings):
        with pytest.raises(pydantic.ValidationError):
            _config(**settings)


def _config(**settings) -> config.AppConfig:
    return config.AppConfig(
        CLAUDE_SONNET_MODEL_CONFIG=f"{VALID_MODEL},{VALID_PROFILE}",
        **VALID_REFERENCE_KWARGS,
        **settings,
    )


@pytest.mark.usefixtures("unset_config_singleton")
class TestGetConfig:
    """The validate-on-construct singleton."""

    def test_builds_and_caches_a_single_instance(self):
        first = config.get_config()
        second = config.get_config()

        assert isinstance(first, config.AppConfig)
        assert first is second

    def test_returns_the_cached_instance_without_rebuilding(self, mocker):
        cached = config.get_config()
        constructor = mocker.patch.object(config, "AppConfig")

        assert config.get_config() is cached
        constructor.assert_not_called()

    def test_refuses_to_build_without_the_queue(self, monkeypatch):
        """Nothing would convert uploads, so the API does not start without it."""
        monkeypatch.delenv("CONVERSIONS_SQS_QUEUE_URL", raising=False)

        with pytest.raises(RuntimeError, match="(?i)conversions_sqs_queue_url"):
            config.get_config()

    def test_refuses_to_build_without_the_search_service(self, monkeypatch):
        """Every environment has a search service, so the API does not start without
        its address."""
        monkeypatch.delenv("SEARCH_API_BASE_URL", raising=False)

        with pytest.raises(RuntimeError, match="(?i)search_api_base_url"):
            config.get_config()

    def test_raises_runtime_error_naming_the_offending_variable(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_SONNET_MODEL_CONFIG", raising=False)

        with pytest.raises(RuntimeError, match="Config validation failed") as exc_info:
            config.get_config()

        # The validation alias is reported, so the message names the env var an
        # operator has to set rather than the internal field name.
        assert "CLAUDE_SONNET_MODEL_CONFIG" in str(exc_info.value)
        assert "Field required" in str(exc_info.value)

    def test_logs_the_validation_failure(self, monkeypatch, caplog):
        monkeypatch.delenv("CLAUDE_SONNET_MODEL_CONFIG", raising=False)

        with (
            caplog.at_level(logging.ERROR, logger="app.config"),
            pytest.raises(RuntimeError),
        ):
            config.get_config()

        assert "Config validation failed" in caplog.text

    def test_does_not_cache_a_failed_construction(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_SONNET_MODEL_CONFIG", raising=False)

        with pytest.raises(RuntimeError):
            config.get_config()

        assert config._config is None

    def test_raises_when_a_reference_option_list_is_missing(self, monkeypatch):
        monkeypatch.delenv("REFERENCE_SCHEMES", raising=False)

        with pytest.raises(RuntimeError, match="Config validation failed") as exc_info:
            config.get_config()

        assert "REFERENCE_SCHEMES" in str(exc_info.value)
        assert "Field required" in str(exc_info.value)

    def test_raises_when_a_reference_option_list_is_malformed(self, monkeypatch):
        monkeypatch.setenv("REFERENCE_SCHEMES", "Basic Payment Scheme,,Other")

        with pytest.raises(RuntimeError, match="Config validation failed") as exc_info:
            config.get_config()

        assert "REFERENCE_SCHEMES" in str(exc_info.value)
