import dataclasses
import logging
import os
import re
import sys
import typing
import warnings
from unittest.mock import patch

import pytest
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter as OTLPGrpcMetricExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter as OTLPHttpMetricExporter
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.metrics import get_meter_provider, set_meter_provider
from opentelemetry.sdk.metrics import MeterProvider as SDKMeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.trace import TracerProvider as SDKTracerProvider
from opentelemetry.sdk.trace import sampling
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import set_tracer_provider

import lite_bootstrap.instruments.opentelemetry_instrument as otel_module
from lite_bootstrap import import_checker
from lite_bootstrap.exceptions import InstrumentDependencyMissingWarning, TeardownError
from lite_bootstrap.instruments.opentelemetry_instrument import (
    InstrumentorWithParams,
    OpenTelemetryConfig,
    OpenTelemetryInstrument,
)
from tests.conftest import (
    CustomInstrumentor,
    emulate_package_missing_with_module_reload,
    in_memory_opentelemetry_metric_reader,
    warning_source_files,
)


def test_opentelemetry_instrument() -> None:
    opentelemetry_instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_instrumentors=[
                InstrumentorWithParams(instrumentor=CustomInstrumentor(), additional_params={"key": "value"}),
                CustomInstrumentor(),
            ],
            opentelemetry_log_traces=True,
        )
    )
    try:
        opentelemetry_instrument.bootstrap()
    finally:
        opentelemetry_instrument.teardown()


def test_opentelemetry_instrument_empty_instruments() -> None:
    opentelemetry_instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_log_traces=True,
        )
    )
    try:
        opentelemetry_instrument.bootstrap()
    finally:
        opentelemetry_instrument.teardown()


_SAMPLER_ENV_VARS: typing.Final = ("OTEL_TRACES_SAMPLER", "OTEL_TRACES_SAMPLER_ARG")


@pytest.mark.parametrize("dependency", ["lite_bootstrap_missing_instrumentor_target>=1", "typing-extensions<0"])
def test_opentelemetry_reports_custom_instrumentor_dependency_errors(
    dependency: str, caplog: pytest.LogCaptureFixture
) -> None:
    class UnavailableInstrumentor(BaseInstrumentor):
        def instrumentation_dependencies(self) -> typing.Collection[str]:
            return (dependency,)

        def _instrument(self, **kwargs: object) -> None: ...

        def _uninstrument(self, **kwargs: object) -> None: ...

    custom = UnavailableInstrumentor()
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True, opentelemetry_instrumentors=[custom])
    )
    try:
        with caplog.at_level(logging.ERROR, logger="opentelemetry.instrumentation.instrumentor"):
            instrument.bootstrap()
        assert not custom.is_instrumented_by_opentelemetry
        assert any(record.levelno == logging.ERROR and dependency in record.message for record in caplog.records)
    finally:
        instrument.teardown()


@pytest.fixture
def without_sampler_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_var in _SAMPLER_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)


@pytest.mark.usefixtures("without_sampler_env")
def test_opentelemetry_sampler_reaches_tracer_provider() -> None:
    sample_rate = 0.01
    sampler = sampling.ParentBased(sampling.TraceIdRatioBased(sample_rate))
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True, opentelemetry_sampler=sampler),
    )
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        assert instrument._tracer_provider.sampler is sampler  # noqa: SLF001
    finally:
        instrument.teardown()


@pytest.mark.usefixtures("without_sampler_env")
def test_opentelemetry_sampler_unset_keeps_sdk_default() -> None:
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True))
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        assert instrument._tracer_provider.sampler is sampling.DEFAULT_ON  # noqa: SLF001
    finally:
        instrument.teardown()


def test_opentelemetry_sampler_unset_honours_sampler_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "traceidratio")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.25")
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True))
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        sampler = instrument._tracer_provider.sampler  # noqa: SLF001
        assert isinstance(sampler, sampling.TraceIdRatioBased)
        env_rate = 0.25
        assert sampler.rate == env_rate
    finally:
        instrument.teardown()


def test_opentelemetry_sampler_wins_over_sampler_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "traceidratio")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.25")
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_log_traces=True,
            opentelemetry_sampler=sampling.ALWAYS_OFF,
        ),
    )
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        assert instrument._tracer_provider.sampler is sampling.ALWAYS_OFF  # noqa: SLF001
    finally:
        instrument.teardown()


@pytest.mark.parametrize(
    ("config", "expected_service_name"),
    [
        (OpenTelemetryConfig(opentelemetry_log_traces=True), "from-env"),
        (OpenTelemetryConfig(opentelemetry_log_traces=True, service_name="configured"), "configured"),
        (
            OpenTelemetryConfig(
                opentelemetry_log_traces=True, service_name="configured", opentelemetry_service_name="otel-configured"
            ),
            "otel-configured",
        ),
    ],
)
def test_opentelemetry_service_name_falls_back_to_otel_service_name(
    monkeypatch: pytest.MonkeyPatch, config: OpenTelemetryConfig, expected_service_name: str
) -> None:
    monkeypatch.setenv("OTEL_SERVICE_NAME", "from-env")
    instrument = OpenTelemetryInstrument(bootstrap_config=config)
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        assert instrument._tracer_provider.resource.attributes["service.name"] == expected_service_name  # noqa: SLF001
    finally:
        instrument.teardown()


@pytest.mark.parametrize(("service_version", "expected_service_version"), [("2.3.4", "2.3.4"), (None, "from-env")])
def test_opentelemetry_service_version_falls_back_to_otel_resource_attributes(
    monkeypatch: pytest.MonkeyPatch, service_version: str | None, expected_service_version: str
) -> None:
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.version=from-env")
    config = OpenTelemetryConfig(opentelemetry_log_traces=True)
    if service_version is not None:
        config = dataclasses.replace(config, service_version=service_version)
    instrument = OpenTelemetryInstrument(bootstrap_config=config)
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        assert instrument._tracer_provider.resource.attributes["service.version"] == expected_service_version  # noqa: SLF001
    finally:
        instrument.teardown()


@pytest.mark.parametrize(("service_environment", "expected"), [("prod", "prod"), (None, None)])
def test_opentelemetry_resource_carries_deployment_environment(
    service_environment: str | None, expected: str | None
) -> None:
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(service_environment=service_environment, opentelemetry_log_traces=True)
    )
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        assert instrument._tracer_provider.resource.attributes.get("deployment.environment.name") == expected  # noqa: SLF001
    finally:
        instrument.teardown()


def test_opentelemetry_resource_detectors_enrich_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPERIMENTAL_RESOURCE_DETECTORS", "process")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment=from-env")
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True))
    try:
        instrument.bootstrap()
        assert instrument._tracer_provider is not None  # noqa: SLF001
        attributes = instrument._tracer_provider.resource.attributes  # noqa: SLF001
        assert attributes["process.pid"] == os.getpid()
        assert attributes["deployment.environment"] == "from-env"
    finally:
        instrument.teardown()


def test_opentelemetry_instrument_teardown_shuts_down_tracer_provider() -> None:
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True),
    )
    instrument.bootstrap()
    tracer_provider = instrument._tracer_provider  # noqa: SLF001
    assert tracer_provider is not None

    with patch.object(tracer_provider, "shutdown") as mock_shutdown:
        instrument.teardown()

    mock_shutdown.assert_called_once_with()
    assert instrument._tracer_provider is None  # noqa: SLF001


def test_opentelemetry_instrument_teardown_resets_tracer_provider_when_shutdown_raises() -> None:
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True),
    )
    instrument.bootstrap()
    tracer_provider = instrument._tracer_provider  # noqa: SLF001
    assert tracer_provider is not None

    with (
        patch.object(tracer_provider, "shutdown", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError, match="boom"),
    ):
        instrument.teardown()

    assert instrument._tracer_provider is None  # noqa: SLF001


@pytest.mark.parametrize("disabled", [False, True])
def test_opentelemetry_preserves_logger_configuration(monkeypatch: pytest.MonkeyPatch, disabled: bool) -> None:
    instrumentor_logger = logging.getLogger("opentelemetry.instrumentation.instrumentor")
    trace_logger = logging.getLogger("opentelemetry.trace")
    monkeypatch.setattr(instrumentor_logger, "disabled", disabled)
    monkeypatch.setattr(trace_logger, "disabled", disabled)

    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True),
    )
    try:
        instrument.bootstrap()
        assert instrumentor_logger.disabled is disabled
        assert trace_logger.disabled is disabled
    finally:
        instrument.teardown()
    assert instrumentor_logger.disabled is disabled
    assert trace_logger.disabled is disabled


@pytest.mark.parametrize(
    "endpoint",
    [
        "localhost:4317",
        "127.0.0.1:4317",
        "[::1]:4317",
        "http://localhost:4317",
        "https://127.0.0.1:4317",
    ],
)
def test_opentelemetry_config_no_warning_for_local_endpoints(endpoint: str) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        OpenTelemetryConfig(opentelemetry_endpoint=endpoint, opentelemetry_insecure=True)


@pytest.mark.parametrize("endpoint", ["https://collector.example.com:4317", "HTTPS://collector.example.com:4317"])
def test_opentelemetry_config_no_warning_for_https_endpoints(endpoint: str) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        OpenTelemetryConfig(opentelemetry_endpoint=endpoint, opentelemetry_metrics_endpoint=endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "collector.example.com:4317",
        "http://collector.example.com:4317",
        "grpc://collector.example.com:4317",
    ],
)
def test_opentelemetry_config_warns_for_remote_endpoints(endpoint: str) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        OpenTelemetryConfig(opentelemetry_endpoint=endpoint, opentelemetry_insecure=True)
    matching = [w for w in caught if "unencrypted" in str(w.message)]
    assert matching, f"endpoint {endpoint!r}: {[str(w.message) for w in caught]}"


def test_opentelemetry_config_no_warning_when_insecure_false() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        OpenTelemetryConfig(
            opentelemetry_endpoint="https://collector.example.com:4317",
            opentelemetry_insecure=False,
        )


def test_opentelemetry_config_no_warning_when_endpoint_unset() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        OpenTelemetryConfig(opentelemetry_log_traces=True)


def test_opentelemetry_config_no_warning_for_unix_socket_endpoint() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        OpenTelemetryConfig(
            opentelemetry_endpoint="unix:///var/run/otel.sock",
            opentelemetry_insecure=True,
        )


_INSECURE_ENV_VARS: typing.Final = (
    "OTEL_EXPORTER_OTLP_INSECURE",
    "OTEL_EXPORTER_OTLP_TRACES_INSECURE",
    "OTEL_EXPORTER_OTLP_METRICS_INSECURE",
)
_SIGNAL_INSECURE_ENV_VAR: typing.Final = "OTEL_EXPORTER_OTLP_{signal}_INSECURE"
_REMOTE_HTTP: typing.Final = "http://collector.example.com:4317"
_REMOTE_SCHEMELESS: typing.Final = "collector.example.com:4317"


@pytest.fixture
def without_insecure_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_var in _INSECURE_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)


@pytest.mark.usefixtures("without_insecure_env")
@pytest.mark.parametrize("signal", ["traces", "metrics"])
@pytest.mark.parametrize(
    ("endpoint", "insecure", "env", "expected_plaintext"),
    [
        pytest.param(_REMOTE_HTTP, None, {}, True, id="http-scheme"),
        pytest.param(_REMOTE_SCHEMELESS, None, {}, False, id="schemeless"),
        pytest.param("https://collector.example.com:4317", True, {}, False, id="https-forces-tls"),
        pytest.param(_REMOTE_SCHEMELESS, True, {}, True, id="field-on"),
        pytest.param(_REMOTE_HTTP, False, {}, False, id="field-off"),
        pytest.param(_REMOTE_HTTP, None, {"OTEL_EXPORTER_OTLP_INSECURE": "false"}, False, id="generic-env-off"),
        pytest.param(_REMOTE_SCHEMELESS, None, {"OTEL_EXPORTER_OTLP_INSECURE": "true"}, True, id="generic-env-on"),
        pytest.param(_REMOTE_HTTP, None, {_SIGNAL_INSECURE_ENV_VAR: "false"}, False, id="signal-env-off"),
        pytest.param(_REMOTE_SCHEMELESS, None, {_SIGNAL_INSECURE_ENV_VAR: "true"}, True, id="signal-env-on"),
        pytest.param(
            _REMOTE_SCHEMELESS,
            None,
            {_SIGNAL_INSECURE_ENV_VAR: "true", "OTEL_EXPORTER_OTLP_INSECURE": "false"},
            True,
            id="signal-env-wins",
        ),
        pytest.param(_REMOTE_HTTP, True, {_SIGNAL_INSECURE_ENV_VAR: "false"}, True, id="field-wins"),
    ],
)
def test_insecure_warning_fires_exactly_when_the_grpc_exporter_sends_plaintext(
    signal: typing.Literal["traces", "metrics"],
    endpoint: str,
    insecure: bool | None,
    env: dict[str, str],
    expected_plaintext: bool,
) -> None:
    signal_env = {env_var.format(signal=signal.upper()): value for env_var, value in env.items()}
    endpoint_field = "opentelemetry_endpoint" if signal == "traces" else "opentelemetry_metrics_endpoint"
    fields: dict[str, typing.Any] = {endpoint_field: endpoint}
    if insecure is not None:
        fields["opentelemetry_insecure"] = insecure

    with patch.dict(os.environ, signal_env):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            config = OpenTelemetryConfig(**fields)
        instrument = OpenTelemetryInstrument(bootstrap_config=config)
        exporter = instrument._build_span_exporter() if signal == "traces" else instrument._build_metric_exporter()  # noqa: SLF001
    assert exporter is not None
    try:
        assert exporter._insecure is expected_plaintext  # noqa: SLF001  # ty: ignore[missing-attribute]
        assert any("unencrypted" in str(w.message) for w in caught) is expected_plaintext
    finally:
        exporter.shutdown()


def test_opentelemetry_teardown_aggregates_instrumentor_and_shutdown_errors() -> None:
    class BoomInstrumentor(BaseInstrumentor):
        def instrumentation_dependencies(self) -> typing.Collection[str]:
            return []

        def _instrument(self, **_kwargs: object) -> None: ...

        def _uninstrument(self, **_kwargs: object) -> None:
            msg = "instrumentor boom"
            raise RuntimeError(msg)

    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_instrumentors=[BoomInstrumentor()],
            opentelemetry_log_traces=True,
        ),
    )
    instrument.bootstrap()
    tracer_provider = instrument._tracer_provider  # noqa: SLF001
    assert tracer_provider is not None

    with (
        patch.object(tracer_provider, "shutdown", side_effect=RuntimeError("shutdown boom")),
        pytest.raises(TeardownError) as excinfo,
    ):
        instrument.teardown()

    error_msgs = [str(err) for _, err in excinfo.value.errors]
    assert any("instrumentor boom" in m for m in error_msgs), error_msgs
    assert any("shutdown boom" in m for m in error_msgs), error_msgs
    assert instrument._tracer_provider is None  # noqa: SLF001


# The grpc otlp exporter's dotted submodules are already cached in sys.modules from
# earlier imports of this very module (both in normal test collection and by the
# reload below), so a plain "opentelemetry.exporter" -> None emulation would take the
# "already in sys.modules" fast path and never exercise the parent-import bug; evict
# the cached leaf/intermediate entries first to force a real resolution.
_GRPC_EXPORTER_SUBMODULES = (
    "opentelemetry.exporter.otlp.proto.grpc.trace_exporter",
    "opentelemetry.exporter.otlp.proto.grpc",
    "opentelemetry.exporter.otlp.proto",
    "opentelemetry.exporter.otlp",
)


def test_opentelemetry_instrument_survives_missing_grpc_exporter() -> None:
    # opentelemetry-api (+sdk) present but the grpc otlp exporter package absent must
    # not crash importing opentelemetry_instrument (e.g. lite-bootstrap[fastmcp],
    # which pulls bare opentelemetry-api transitively without any exporter package).
    saved_submodules = {name: sys.modules.pop(name) for name in _GRPC_EXPORTER_SUBMODULES if name in sys.modules}
    try:
        with emulate_package_missing_with_module_reload(
            "opentelemetry.exporter",
            ["lite_bootstrap.instruments.opentelemetry_instrument"],
        ):
            assert import_checker.is_otlp_grpc_exporter_installed is False
    finally:
        sys.modules.update(saved_submodules)


def test_opentelemetry_instrument_survives_missing_sdk() -> None:
    # opentelemetry-api present but opentelemetry-sdk absent (e.g. lite-bootstrap[fastmcp],
    # which pulls bare opentelemetry-api transitively) must not crash importing
    # opentelemetry_instrument, whose guarded block imports opentelemetry.sdk.* symbols.
    with emulate_package_missing_with_module_reload(
        "opentelemetry.sdk",
        ["lite_bootstrap.instruments.opentelemetry_instrument"],
    ):
        assert import_checker.is_opentelemetry_sdk_installed is False
        assert OpenTelemetryInstrument.dependencies_installed() is False


def test_bootstrap_warns_when_endpoint_set_without_grpc_exporter() -> None:
    # SDK present but the grpc exporter absent, with an endpoint configured: bootstrap()
    # must warn (configured-but-missing) rather than silently skip OTLP export.
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_endpoint="localhost:4317"))
    try:
        with (
            patch.object(import_checker, "is_otlp_grpc_exporter_installed", False),
            pytest.warns(InstrumentDependencyMissingWarning, match="gRPC OTLP exporter"),
        ):
            instrument.bootstrap()
    finally:
        instrument.teardown()


def test_bootstrap_http_protocol_uses_http_exporter() -> None:
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_endpoint="http://collector:4318/v1/traces",
            opentelemetry_exporter_protocol="http",
        )
    )
    try:
        with patch.object(otel_module, "OTLPHttpSpanExporter") as mock_http:
            instrument.bootstrap()
        mock_http.assert_called_once_with(endpoint="http://collector:4318/v1/traces")
    finally:
        instrument.teardown()


def test_bootstrap_grpc_protocol_uses_grpc_exporter() -> None:
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_endpoint="localhost:4317"))
    try:
        with patch.object(otel_module, "OTLPGrpcSpanExporter") as mock_grpc:
            instrument.bootstrap()
        mock_grpc.assert_called_once_with(endpoint="localhost:4317", insecure=None)
    finally:
        instrument.teardown()


def test_bootstrap_warns_when_endpoint_set_without_http_exporter() -> None:
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_endpoint="http://collector:4318/v1/traces",
            opentelemetry_exporter_protocol="http",
        )
    )
    try:
        with (
            patch.object(import_checker, "is_otlp_http_exporter_installed", False),
            pytest.warns(InstrumentDependencyMissingWarning, match="HTTP OTLP exporter"),
        ):
            instrument.bootstrap()
    finally:
        instrument.teardown()


def test_http_protocol_does_not_emit_insecure_warning() -> None:
    # The insecure warning is gRPC-only; an http:// non-local endpoint must not warn.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        OpenTelemetryConfig(
            opentelemetry_endpoint="http://remote-collector:4318/v1/traces",
            opentelemetry_exporter_protocol="http",
        )


@pytest.mark.parametrize(
    ("protocol", "endpoint", "flag_name"),
    [
        ("grpc", "localhost:4317", "is_otlp_grpc_exporter_installed"),
        ("http", "http://collector:4318/v1/traces", "is_otlp_http_exporter_installed"),
    ],
)
def test_missing_exporter_warning_points_at_the_caller_of_bootstrap(
    protocol: typing.Literal["grpc", "http"], endpoint: str, flag_name: str
) -> None:
    """INVARIANT: the missing-exporter warning is attributed to the frame that called bootstrap().

    Replacing warn_at_caller with a literal stacklevel breaks it: the literal counts frames that
    only exist by convention, so any helper extracted out of bootstrap() moves the warning one
    frame deeper, onto lite_bootstrap's own source, and nothing but this test notices. Both
    transports are pinned because each warns from its own branch and a refactor can reshape one
    without the other. This covers the instrument called on its own; the bootstrapper path, where
    the frame to skip past is lite_bootstrap's own, is pinned in tests/test_fastapi_bootstrap.py.
    """
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_endpoint=endpoint, opentelemetry_exporter_protocol=protocol)
    )
    try:
        with (
            patch.object(import_checker, flag_name, False),
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter("always")
            instrument.bootstrap()
    finally:
        instrument.teardown()

    assert warning_source_files(caught, InstrumentDependencyMissingWarning) == [__file__]


def test_bootstrap_warns_when_a_tracer_provider_is_already_installed() -> None:
    """REGRESSION #227: losing the set-once race leaves a provider nothing will ever feed.

    `set_tracer_provider` is refused when the application installed its own provider first, so the
    exporter, sampler and resource configured here are never used, and the BatchSpanProcessor
    worker thread the instrument started runs idle until teardown. The warning explains which
    configured settings are ignored, beyond the SDK's own provider-override log message.
    """
    application_provider = SDKTracerProvider()
    set_tracer_provider(application_provider)
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True))

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            instrument.bootstrap()
    finally:
        instrument.teardown()

    assert [str(one_warning.message) for one_warning in caught] == [
        "a TracerProvider is already installed; the configured exporter, sampler and resource will not be used"
    ]
    # The frame to blame is the caller's, not lite_bootstrap's own bootstrap().
    assert warning_source_files(caught, UserWarning) == [__file__]


def test_bootstrap_is_silent_when_it_installs_the_tracer_provider() -> None:
    """The warning marks a lost race, so winning one must stay quiet."""
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True))

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            instrument.bootstrap()
    finally:
        instrument.teardown()

    assert warning_source_files(caught, UserWarning) == []


def test_metrics_endpoint_alone_configures_the_instrument() -> None:
    """The metrics signal is the same concern, so asking only for it is asking for the instrument."""
    assert OpenTelemetryInstrument.is_configured(OpenTelemetryConfig(opentelemetry_metrics_endpoint="localhost:4317"))
    assert not OpenTelemetryInstrument.is_configured(OpenTelemetryConfig())


def test_metrics_endpoint_installs_a_meter_provider_carrying_the_resource() -> None:
    """The metrics pipeline is opt-in through its own endpoint and shares the trace resource."""
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            service_name="metrics-svc",
            service_environment="prod",
            opentelemetry_metrics_endpoint="localhost:4317",
        )
    )
    try:
        instrument.bootstrap()

        meter_provider = get_meter_provider()
        assert isinstance(meter_provider, SDKMeterProvider)
        assert meter_provider is instrument._meter_provider  # noqa: SLF001
        assert meter_provider._sdk_config.resource.attributes["service.name"] == "metrics-svc"  # noqa: SLF001
        assert meter_provider._sdk_config.resource.attributes["deployment.environment.name"] == "prod"  # noqa: SLF001
        (reader,) = meter_provider._metric_readers  # noqa: SLF001
        assert isinstance(reader, PeriodicExportingMetricReader)
        assert isinstance(reader._exporter, OTLPGrpcMetricExporter)  # noqa: SLF001
    finally:
        instrument.teardown()


def test_metrics_endpoint_uses_the_http_exporter_for_the_http_protocol() -> None:
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_metrics_endpoint="http://collector:4318/v1/metrics",
            opentelemetry_exporter_protocol="http",
        )
    )
    try:
        instrument.bootstrap()

        meter_provider = instrument._meter_provider  # noqa: SLF001
        assert meter_provider is not None
        (reader,) = meter_provider._metric_readers  # noqa: SLF001
        assert isinstance(reader, PeriodicExportingMetricReader)
        assert isinstance(reader._exporter, OTLPHttpMetricExporter)  # noqa: SLF001
    finally:
        instrument.teardown()


def test_no_metrics_endpoint_installs_no_meter_provider() -> None:
    """Opt-in means a tracing-only config must leave the meter provider global untouched."""
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_log_traces=True))
    try:
        instrument.bootstrap()

        assert instrument._meter_provider is None  # noqa: SLF001
        assert not isinstance(get_meter_provider(), SDKMeterProvider)
    finally:
        instrument.teardown()


def test_teardown_shuts_down_the_meter_provider() -> None:
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_metrics_endpoint="localhost:4317")
    )
    instrument.bootstrap()
    meter_provider = instrument._meter_provider  # noqa: SLF001
    assert meter_provider is not None

    with patch.object(meter_provider, "shutdown") as mock_shutdown:
        instrument.teardown()

    mock_shutdown.assert_called_once_with()
    assert instrument._meter_provider is None  # noqa: SLF001


@pytest.mark.parametrize(
    ("protocol", "endpoint", "flag_name", "expected_extra"),
    [
        ("grpc", "localhost:4317", "is_otlp_grpc_exporter_installed", "lite-bootstrap[otl]"),
        ("http", "http://collector:4318/v1/metrics", "is_otlp_http_exporter_installed", "lite-bootstrap[otl-http]"),
    ],
)
def test_bootstrap_warns_when_metrics_endpoint_set_without_its_exporter(
    protocol: typing.Literal["grpc", "http"], endpoint: str, flag_name: str, expected_extra: str
) -> None:
    """Configured-but-missing is a deployment surprise, so it warns rather than silently skipping."""
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_metrics_endpoint=endpoint, opentelemetry_exporter_protocol=protocol
        )
    )
    try:
        with (
            patch.object(import_checker, flag_name, False),
            pytest.warns(InstrumentDependencyMissingWarning, match=re.escape(expected_extra)),
        ):
            instrument.bootstrap()

        assert instrument._meter_provider is None  # noqa: SLF001
    finally:
        instrument.teardown()


def test_bootstrap_warns_when_a_meter_provider_is_already_installed() -> None:
    """`set_meter_provider` is set-once too, so the metrics pipeline can be orphaned exactly as #227's was."""
    set_meter_provider(SDKMeterProvider())
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(opentelemetry_metrics_endpoint="localhost:4317")
    )

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            instrument.bootstrap()
    finally:
        instrument.teardown()

    assert [str(one_warning.message) for one_warning in caught] == [
        "a MeterProvider is already installed; the configured metrics exporter and resource will not be used"
    ]
    assert warning_source_files(caught, UserWarning) == [__file__]


class TracerCapturingInstrumentor(BaseInstrumentor):
    provider: trace.TracerProvider

    def instrumentation_dependencies(self) -> typing.Collection[str]:
        return []

    def _instrument(self, **kwargs: object) -> None:
        self.provider = typing.cast("trace.TracerProvider", kwargs["tracer_provider"])

    def _uninstrument(self, **kwargs: object) -> None:
        pass


def test_metrics_only_tracing_is_noop_without_installing_an_sdk_provider() -> None:
    custom = TracerCapturingInstrumentor()
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_metrics_endpoint="localhost:4317",
            opentelemetry_instrumentors=[custom],
        )
    )
    with in_memory_opentelemetry_metric_reader():
        try:
            instrument.bootstrap()
            assert not isinstance(trace.get_tracer_provider(), SDKTracerProvider)
            with custom.provider.get_tracer(__name__).start_as_current_span("discarded") as span:
                assert not span.is_recording()
            assert isinstance(get_meter_provider(), SDKMeterProvider)
        finally:
            instrument.teardown()


def test_metrics_only_tracing_preserves_an_external_provider_and_its_lifetime() -> None:
    external = SDKTracerProvider()
    exporter = InMemorySpanExporter()
    external.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(external)
    custom = TracerCapturingInstrumentor()
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_metrics_endpoint="localhost:4317",
            opentelemetry_instrumentors=[custom],
        )
    )
    try:
        with in_memory_opentelemetry_metric_reader(), warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            instrument.bootstrap()
            assert not caught
            assert custom.provider is external
            with custom.provider.get_tracer(__name__).start_as_current_span("external"):
                pass
            instrument.teardown()
        with external.get_tracer(__name__).start_as_current_span("after-teardown"):
            pass
        assert trace.get_tracer_provider() is external
        assert [span.name for span in exporter.get_finished_spans()] == ["external", "after-teardown"]
    finally:
        instrument.teardown()
        external.shutdown()


@pytest.mark.parametrize("protocol", ["grpc", "http"])
def test_configured_exporter_still_records_and_exports_spans(protocol: typing.Literal["grpc", "http"]) -> None:
    exporter = InMemorySpanExporter()
    custom = TracerCapturingInstrumentor()
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_endpoint="localhost:4317",
            opentelemetry_exporter_protocol=protocol,
            opentelemetry_instrumentors=[custom],
        )
    )
    exporter_name = "OTLPGrpcSpanExporter" if protocol == "grpc" else "OTLPHttpSpanExporter"
    try:
        with patch.object(otel_module, exporter_name, return_value=exporter):
            instrument.bootstrap()
        provider = trace.get_tracer_provider()
        assert isinstance(provider, SDKTracerProvider)
        assert custom.provider is provider
        with custom.provider.get_tracer(__name__).start_as_current_span("exported") as span:
            assert span.is_recording()
        provider.force_flush()
        assert [span.name for span in exporter.get_finished_spans()] == ["exported"]
    finally:
        instrument.teardown()


@pytest.mark.parametrize("wrapped", [False, True])
def test_otel_preserves_preexisting_instrumentation(wrapped: bool) -> None:
    external = CustomInstrumentor()
    external.instrument()
    try:
        configured = InstrumentorWithParams(instrumentor=external) if wrapped else external
        instrument = OpenTelemetryInstrument(
            bootstrap_config=OpenTelemetryConfig(opentelemetry_instrumentors=[configured])
        )
        instrument.bootstrap()
        instrument.teardown()
        assert external.is_instrumented_by_opentelemetry
    finally:
        if external.is_instrumented_by_opentelemetry:
            external.uninstrument()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_otel_rolls_back_earlier_instrumentation_when_startup_fails(
    monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool
) -> None:
    primary = ValueError("instrumentation startup failed")
    earlier = CustomInstrumentor()

    class FailingInstrumentor(BaseInstrumentor):
        def instrumentation_dependencies(self) -> typing.Collection[str]:
            return []

        def _uninstrument(self, **kwargs: object) -> None: ...

        def _instrument(self, **_kwargs: object) -> None:
            raise primary

    logger = logging.getLogger("opentelemetry.trace")
    monkeypatch.setattr(logger, "disabled", False)
    instrument = OpenTelemetryInstrument(
        bootstrap_config=OpenTelemetryConfig(
            opentelemetry_log_traces=True,
            opentelemetry_instrumentors=[InstrumentorWithParams(instrumentor=earlier), FailingInstrumentor()],
        )
    )
    shutdown_provider = SDKTracerProvider.shutdown

    def shutdown_then_fail(provider: SDKTracerProvider) -> None:
        shutdown_provider(provider)
        if cleanup_fails:
            message = "provider shutdown failed"
            raise RuntimeError(message)

    with (
        patch.object(SDKTracerProvider, "shutdown", autospec=True, side_effect=shutdown_then_fail) as shutdown,
        pytest.raises(ValueError, match="instrumentation startup failed") as caught,
    ):
        instrument.bootstrap()

    assert caught.value is primary
    if cleanup_fails:
        assert any("provider shutdown failed" in note for note in caught.value.__notes__)
    shutdown.assert_called_once_with(trace.get_tracer_provider())
    assert not earlier.is_instrumented_by_opentelemetry
    assert not logger.disabled


def test_otel_releases_exporter_when_tracer_provider_construction_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", "invalid")
    instrument = OpenTelemetryInstrument(bootstrap_config=OpenTelemetryConfig(opentelemetry_endpoint="localhost:4317"))
    with (
        patch.object(otel_module, "OTLPGrpcSpanExporter", autospec=True) as exporter,
        pytest.raises(ValueError, match="invalid"),
    ):
        instrument.bootstrap()
    exporter.return_value.shutdown.assert_called_once()
