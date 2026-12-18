import contextlib
import dataclasses
import inspect
import json
import logging
import logging.handlers
import sys
import typing
import uuid
import warnings
from collections.abc import AsyncGenerator, Generator

import litestar
import pytest
import structlog
from litestar import status_codes
from litestar.config.app import AppConfig
from litestar.middleware.logging import LoggingMiddlewareConfig
from litestar.params import FromPath, JSONBody
from litestar.plugins import InitPluginProtocol
from litestar.plugins.opentelemetry import OpenTelemetryPlugin
from litestar.testing import TestClient
from litestar.types import Scope
from opentelemetry.metrics import get_meter_provider
from opentelemetry.sdk.metrics import MeterProvider as SDKMeterProvider
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace import TracerProvider as SDKTracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, get_tracer, get_tracer_provider

from lite_bootstrap import LitestarBootstrapper, LitestarConfig, import_checker
from lite_bootstrap.bootstrappers import litestar_bootstrapper
from lite_bootstrap.bootstrappers.litestar_bootstrapper import (
    _LITESTAR_DEFAULT_REQUEST_MAX_BODY_SIZE,
    LitestarLoggingInstrument,
    build_litestar_route_details_from_scope,
    build_span_name,
)
from lite_bootstrap.exceptions import ConfigurationError
from lite_bootstrap.instruments.healthchecks_instrument import HealthProbe
from tests.conftest import (
    HEALTH_PROBE_CASES,
    HTTP_METRIC_CASES,
    CustomInstrumentor,
    SentryTestTransport,
    emulate_package_missing,
    emulate_package_missing_with_module_reload,
    in_memory_opentelemetry_metric_reader,
    opentelemetry_http_request_count,
    prometheus_request_count,
)


logger = structlog.getLogger(__name__)


def test_origins_only_cors_allows_json_post_preflight() -> None:
    origin = "https://a.example"
    config = LitestarConfig(cors_allowed_origins=[origin])
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    with TestClient(application) as client:
        response = client.options(
            "/x",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert response.is_success
    assert response.headers["access-control-allow-origin"] == origin
    assert "POST" in response.headers["access-control-allow-methods"].split(", ")
    assert "content-type" in response.headers["access-control-allow-headers"].lower().split(", ")


@pytest.fixture
def litestar_config() -> LitestarConfig:
    return LitestarConfig(
        service_name="microservice",
        service_version="2.0.0",
        service_environment="test",
        service_debug=False,
        cors_allowed_origins=["http://test"],
        health_checks_path="/custom-health/",
        opentelemetry_instrumentors=[CustomInstrumentor()],
        opentelemetry_log_traces=True,
        opentelemetry_generate_health_check_spans=False,
        prometheus_metrics_path="/custom-metrics/",
        sentry_dsn="https://testdsn@localhost/1",
        sentry_additional_params={"transport": SentryTestTransport()},
        swagger_offline_docs=True,
    )


def test_second_litestar_bootstrapper_on_same_config_warns_not_stacks(litestar_config: LitestarConfig) -> None:
    config_a = litestar_config
    LitestarBootstrapper(bootstrap_config=config_a)
    on_shutdown_after_first = len(config_a.application_config.on_shutdown)

    config_b = dataclasses.replace(litestar_config)  # shares the same application_config
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        LitestarBootstrapper(bootstrap_config=config_b)

    matching = [w for w in caught if "already has a lite-bootstrap teardown hook" in str(w.message)]
    assert matching, "expected warning about existing lite-bootstrap teardown hook"
    assert "cannot be used" in str(matching[0].message)
    assert "bootstrap() will raise" in str(matching[0].message)
    assert len(config_a.application_config.on_shutdown) == on_shutdown_after_first, (
        "second bootstrapper must not stack another on_shutdown teardown"
    )


@pytest.mark.parametrize("shutdown_failure", [None, "lifespan", "hook"])
def test_litestar_exports_shutdown_spans_from_hooks_added_after_construction(shutdown_failure: str | None) -> None:
    events: list[str] = []
    tracer = get_tracer(__name__)

    def early_shutdown() -> None:
        with tracer.start_as_current_span("early-shutdown"):
            events.append("early-shutdown")

    async def late_shutdown(app: litestar.Litestar) -> None:
        assert app.state.started
        with tracer.start_as_current_span("late-shutdown"):
            events.append("late-shutdown")
            if shutdown_failure == "hook":
                msg = "user shutdown failed"
                raise RuntimeError(msg)

    @contextlib.asynccontextmanager
    async def lifespan(app: litestar.Litestar) -> AsyncGenerator[None]:
        app.state.started = True
        events.append("lifespan-startup")
        yield
        with tracer.start_as_current_span("lifespan-shutdown"):
            events.append("lifespan-shutdown")
            if shutdown_failure == "lifespan":
                msg = "user shutdown failed"
                raise RuntimeError(msg)

    application_config = AppConfig(on_shutdown=[early_shutdown], lifespan=[lifespan])
    bootstrapper = LitestarBootstrapper(
        bootstrap_config=LitestarConfig(
            application_config=application_config, logging_enabled=False, opentelemetry_log_traces=True
        )
    )
    application_config.on_shutdown.append(late_shutdown)
    application = bootstrapper.bootstrap()
    exporter = InMemorySpanExporter()
    provider = typing.cast("SDKTracerProvider", get_tracer_provider())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    expected_error = (
        pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="user shutdown failed"), allow_unwrapped=True)
        if shutdown_failure
        else contextlib.nullcontext()
    )
    try:
        with expected_error, TestClient(application):
            assert events == ["lifespan-startup"]
        assert not bootstrapper.is_bootstrapped
    finally:
        bootstrapper.teardown()

    assert events == ["lifespan-startup", "lifespan-shutdown", "early-shutdown", "late-shutdown"]
    assert [span.name for span in exporter.get_finished_spans()] == [
        "lifespan-shutdown",
        "early-shutdown",
        "late-shutdown",
    ]


def test_litestar_bootstrap(litestar_config: LitestarConfig) -> None:
    bootstrapper = LitestarBootstrapper(bootstrap_config=litestar_config)
    application = bootstrapper.bootstrap()
    assert bootstrapper.is_bootstrapped
    logger.info("testing logging", key="value")
    assert application.cors_config
    assert application.cors_config.allow_origins == litestar_config.cors_allowed_origins

    with TestClient(app=application) as test_client:
        response = test_client.get(litestar_config.health_checks_path)
        assert response.status_code == status_codes.HTTP_200_OK
        assert response.json() == {
            "health_status": True,
            "service_name": "microservice",
            "service_version": "2.0.0",
        }

        response = test_client.get(litestar_config.prometheus_metrics_path)
        assert response.status_code == status_codes.HTTP_200_OK
        assert response.text

        response = test_client.get(litestar_config.swagger_path)
        assert response.status_code == status_codes.HTTP_200_OK
        response = test_client.get(f"{litestar_config.swagger_static_path}/swagger-ui.css")
        assert response.status_code == status_codes.HTTP_200_OK

    assert not bootstrapper.is_bootstrapped


def test_litestar_bootstrap_twice_returns_the_same_application() -> None:
    bootstrapper = LitestarBootstrapper(LitestarConfig(logging_enabled=False))
    assert bootstrapper.bootstrap() is bootstrapper.bootstrap()


def test_litestar_bootstrapper_not_ready() -> None:
    with emulate_package_missing("litestar"), pytest.raises(RuntimeError, match="litestar is not installed"):
        LitestarBootstrapper(bootstrap_config=LitestarConfig())


@pytest.mark.parametrize(
    "package_name",
    [
        "opentelemetry.trace",
        "sentry_sdk",
        "structlog",
        "prometheus_client",
    ],
)
def test_litestar_bootstrapper_with_missing_instrument_dependency(
    litestar_config: LitestarConfig, package_name: str
) -> None:
    with emulate_package_missing(package_name), pytest.warns(UserWarning, match=package_name.removesuffix(".trace")):
        LitestarBootstrapper(bootstrap_config=litestar_config)


def test_litestar_otel_span_naming(litestar_config: LitestarConfig) -> None:
    @litestar.get("/items/{item_id:int}")
    async def get_item(item_id: FromPath[int]) -> dict[str, int]:
        return {"item_id": item_id}

    config = dataclasses.replace(litestar_config, application_config=AppConfig(route_handlers=[get_item]))
    bootstrapper = LitestarBootstrapper(bootstrap_config=config)
    application = bootstrapper.bootstrap()

    tracer_provider = get_tracer_provider()
    assert isinstance(tracer_provider, SDKTracerProvider)
    exporter = InMemorySpanExporter()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))

    with TestClient(app=application) as client:
        response = client.get("/items/42")
        assert response.status_code == status_codes.HTTP_200_OK

    spans = exporter.get_finished_spans()
    span_names = [s.name for s in spans]
    assert any("GET /items/{item_id}" in name for name in span_names)


def test_litestar_request_logger(litestar_config: LitestarConfig) -> None:
    @litestar.get("/log-test")
    async def log_handler(request: litestar.Request) -> dict[str, str]:
        request.logger.info("test log from handler", key="value")
        return {"status": "ok"}

    config = dataclasses.replace(litestar_config, application_config=AppConfig(route_handlers=[log_handler]))
    bootstrapper = LitestarBootstrapper(bootstrap_config=config)
    application = bootstrapper.bootstrap()

    with TestClient(app=application) as client:
        response = client.get("/log-test")
        assert response.status_code == status_codes.HTTP_200_OK
        assert response.json() == {"status": "ok"}


def _scrape_prometheus_path_labels(config: LitestarConfig, handler_path: str, request_path: str) -> str:
    @litestar.get(handler_path)
    async def _handler(user_id: FromPath[int]) -> dict[str, int]:
        return {"user_id": user_id}

    config = dataclasses.replace(config, application_config=AppConfig(route_handlers=[_handler]))
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()
    with TestClient(app=application) as client:
        client.get(request_path)
        return client.get(config.prometheus_metrics_path).text


def test_litestar_prometheus_group_path_default_uses_route_template(litestar_config: LitestarConfig) -> None:
    # Default prometheus_group_path=True keeps the path label bounded to the route template,
    # so parameterized routes cannot explode metric cardinality.
    metrics = _scrape_prometheus_path_labels(litestar_config, "/gp-default/{user_id:int}", "/gp-default/1")
    assert "/gp-default/{user_id}" in metrics
    assert "/gp-default/1" not in metrics


def test_litestar_prometheus_group_path_false_records_raw_path(litestar_config: LitestarConfig) -> None:
    config = dataclasses.replace(litestar_config, prometheus_group_path=False)
    metrics = _scrape_prometheus_path_labels(config, "/gp-false/{user_id:int}", "/gp-false/7")
    assert "/gp-false/7" in metrics


def test_litestar_prometheus_additional_params_override_group_path(litestar_config: LitestarConfig) -> None:
    # prometheus_additional_params wins over the prometheus_group_path default, without a kwarg collision.
    config = dataclasses.replace(litestar_config, prometheus_additional_params={"group_path": False})
    metrics = _scrape_prometheus_path_labels(config, "/gp-override/{user_id:int}", "/gp-override/9")
    assert "/gp-override/9" in metrics


def test_build_span_name_no_route() -> None:
    assert build_span_name("GET", "") == "GET"


def test_build_litestar_route_details_from_scope_ignores_raw_path() -> None:
    scope = typing.cast("Scope", {"method": "POST", "path": "/fallback/path"})
    name, attrs = build_litestar_route_details_from_scope(scope)
    assert name == "POST"
    assert attrs == {}


def test_build_litestar_route_details_from_scope_no_path() -> None:
    scope = typing.cast("Scope", {"type": "lifespan"})
    name, attrs = build_litestar_route_details_from_scope(scope)
    assert name == "HTTP"
    assert attrs == {}


def test_litestar_bootstrap_without_prometheus_client() -> None:
    # Regression: `import lite_bootstrap` with the `litestar` extra but not
    # prometheus_client crashed because litestar_bootstrapper imported
    # `litestar.plugins.prometheus` (which imports prometheus_client) under the
    # is_litestar_installed guard alone. Evict the cached litestar.plugins.prometheus
    # submodules so the module reload re-runs the real import path (otherwise the
    # cached submodule short-circuits it and the bug is masked).
    prom_submodules = [name for name in list(sys.modules) if name.startswith("litestar.plugins.prometheus")]
    saved = {name: sys.modules.pop(name) for name in prom_submodules}
    try:
        with emulate_package_missing_with_module_reload(
            "prometheus_client",
            ["lite_bootstrap.bootstrappers.litestar_bootstrapper"],
        ):
            assert import_checker.is_prometheus_client_installed is False
    finally:
        sys.modules.update(saved)


def test_litestar_bootstrapper_runs_without_sentry_sdk(litestar_config: LitestarConfig) -> None:
    with emulate_package_missing_with_module_reload(
        "sentry_sdk",
        ["lite_bootstrap.instruments.sentry_instrument", "lite_bootstrap.bootstrappers.litestar_bootstrapper"],
    ):
        with pytest.warns(UserWarning, match="sentry_sdk"):
            bootstrapper = litestar_bootstrapper.LitestarBootstrapper(bootstrap_config=litestar_config)
        bootstrapper.bootstrap()
        bootstrapper.teardown()


class _RecordingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@contextlib.contextmanager
def _recorded_litestar_logs() -> Generator[list[str]]:
    """Record Litestar's rendered log lines.

    Enter this inside the TestClient context: Litestar's StructLoggingConfig runs dictConfig at
    startup, which drops handlers attached to the "litestar" logger earlier.
    """
    handler = _RecordingHandler()
    litestar_logger = logging.getLogger("litestar")
    litestar_logger.addHandler(handler)
    try:
        yield handler.lines
    finally:
        litestar_logger.removeHandler(handler)


def _access_log_records(log_lines: list[str]) -> list[dict[str, typing.Any]]:
    """Return the LoggingMiddleware lines among the recorded structlog lines."""
    records = [json.loads(log_line) for log_line in log_lines]
    return [record for record in records if record.get("event") in {"HTTP Request", "HTTP Response"}]


def _post_password(config: LitestarConfig) -> list[str]:
    """Bootstrap, POST credentials, and return the log lines Litestar emitted for that request."""

    @litestar.post("/login")
    async def _login_handler(data: JSONBody[dict[str, str]]) -> dict[str, str]:
        return data

    config = dataclasses.replace(config, application_config=AppConfig(route_handlers=[_login_handler]))
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()
    with TestClient(app=application) as client, _recorded_litestar_logs() as log_lines:
        response = client.post("/login", json={"username": "user", "password": "hunter2"})
        assert response.status_code == status_codes.HTTP_201_CREATED
    return log_lines


def test_litestar_logging_keeps_lite_bootstrap_root_handler(litestar_config: LitestarConfig) -> None:
    application = LitestarBootstrapper(bootstrap_config=litestar_config).bootstrap()
    with TestClient(app=application):
        root_handlers = logging.getLogger().handlers
        assert not any(isinstance(handler, logging.handlers.QueueHandler) for handler in root_handlers)
        assert any(isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter) for handler in root_handlers)


def test_litestar_access_log_is_written_once(
    litestar_config: LitestarConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    @litestar.get("/ping")
    async def _ping_handler() -> dict[str, bool]:
        return {"ok": True}

    config = dataclasses.replace(
        litestar_config,
        logging_access_log_enabled=True,
        application_config=AppConfig(route_handlers=[_ping_handler]),
    )
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()
    with TestClient(app=application) as client:
        capsys.readouterr()
        assert client.get("/ping").status_code == status_codes.HTTP_200_OK
        assert logging.getLogger("litestar").handlers == []

    access_events = [record["event"] for record in _access_log_records(capsys.readouterr().out.splitlines())]
    assert sorted(access_events) == ["HTTP Request", "HTTP Response"]


def test_litestar_access_logging_disabled_by_default(litestar_config: LitestarConfig) -> None:
    log_lines = _post_password(litestar_config)

    assert _access_log_records(log_lines) == []
    assert not any("hunter2" in log_line for log_line in log_lines)


def test_litestar_access_logging_opt_in_emits_access_logs(litestar_config: LitestarConfig) -> None:
    log_lines = _post_password(dataclasses.replace(litestar_config, logging_access_log_enabled=True))

    events = [record["event"] for record in _access_log_records(log_lines)]
    assert "HTTP Request" in events
    assert "HTTP Response" in events


def test_litestar_access_logging_logs_metadata_only(litestar_config: LitestarConfig) -> None:
    log_lines = _post_password(dataclasses.replace(litestar_config, logging_access_log_enabled=True))

    assert not any("hunter2" in log_line for log_line in log_lines)
    records = _access_log_records(log_lines)
    assert records
    for record in records:
        assert not {"body", "headers", "cookies", "query"} & record.keys()
    request_records = [record for record in records if record["event"] == "HTTP Request"]
    assert request_records
    assert request_records[0]["path"] == "/login"
    assert request_records[0]["method"] == "POST"


def test_litestar_access_logging_excludes_infrastructure_paths(litestar_config: LitestarConfig) -> None:
    config = dataclasses.replace(litestar_config, logging_access_log_enabled=True)
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    with TestClient(app=application) as client, _recorded_litestar_logs() as log_lines:
        assert client.get(config.swagger_path).status_code == status_codes.HTTP_200_OK
        assert client.get(f"{config.swagger_static_path}/swagger-ui.css").status_code == status_codes.HTTP_200_OK
        assert client.get(config.health_checks_path).status_code == status_codes.HTTP_200_OK
        assert client.get(config.prometheus_metrics_path).status_code == status_codes.HTTP_200_OK

    assert _access_log_records(log_lines) == []


def test_litestar_access_logging_keeps_lookalike_paths(litestar_config: LitestarConfig) -> None:
    @litestar.get("/custom-healthy")
    async def lookalike_handler() -> dict[str, str]:
        return {"status": "ok"}

    config = dataclasses.replace(
        litestar_config,
        logging_access_log_enabled=True,
        application_config=AppConfig(route_handlers=[lookalike_handler]),
    )
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    with TestClient(app=application) as client, _recorded_litestar_logs() as log_lines:
        assert client.get("/custom-healthy").status_code == status_codes.HTTP_200_OK

    request_records = [record for record in _access_log_records(log_lines) if record["event"] == "HTTP Request"]
    assert [record["path"] for record in request_records] == ["/custom-healthy"]


def test_litestar_access_logging_custom_config_replaces_defaults(litestar_config: LitestarConfig) -> None:
    custom_config = LoggingMiddlewareConfig(
        request_log_fields=("path", "query"),
        response_log_fields=("status_code",),
    )
    log_lines = _post_password(
        dataclasses.replace(
            litestar_config,
            logging_access_log_enabled=True,
            litestar_logging_middleware_config=custom_config,
        )
    )

    request_records = [record for record in _access_log_records(log_lines) if record["event"] == "HTTP Request"]
    assert request_records
    assert "query" in request_records[0]
    assert "method" not in request_records[0]


def test_litestar_logging_middleware_config_without_flag_warns(litestar_config: LitestarConfig) -> None:
    with pytest.warns(UserWarning, match="logging_access_log_enabled") as caught:
        dataclasses.replace(litestar_config, litestar_logging_middleware_config=LoggingMiddlewareConfig())

    assert caught[0].filename == __file__


def test_litestar_access_logging_excluded_paths_drops_degenerate_and_duplicates(
    litestar_config: LitestarConfig,
) -> None:
    # swagger_path is empty (dropped), swagger_static_path is a bare "/" (degenerate, dropped even
    # though swagger_offline_docs is on), and prometheus_metrics_path duplicates health_checks_path
    # once both are stripped of trailing slashes.
    config = dataclasses.replace(
        litestar_config,
        swagger_path="",
        swagger_offline_docs=True,
        swagger_static_path="/",
        health_checks_path="/api/",
        prometheus_metrics_path="/api",
    )
    instrument = LitestarLoggingInstrument(bootstrap_config=config)

    excluded_paths = instrument._build_logging_middleware_excluded_paths()  # noqa: SLF001

    assert excluded_paths == [r"^/api(?:/|$)"]
    middleware_config = instrument._build_logging_middleware_config()  # noqa: SLF001
    assert middleware_config.exclude == excluded_paths


def test_litestar_access_logging_excluded_paths_none_when_all_degenerate(
    litestar_config: LitestarConfig,
) -> None:
    config = dataclasses.replace(
        litestar_config,
        swagger_path="",
        swagger_offline_docs=True,
        swagger_static_path="/",
        health_checks_path="/",
        prometheus_metrics_path="",
    )
    instrument = LitestarLoggingInstrument(bootstrap_config=config)

    assert instrument._build_logging_middleware_excluded_paths() == []  # noqa: SLF001
    assert instrument._build_logging_middleware_config().exclude is None  # noqa: SLF001


def test_litestar_bootstrap_fills_unset_request_max_body_size(litestar_config: LitestarConfig) -> None:
    @litestar.post("/echo")
    async def echo_handler(data: JSONBody[dict[str, str]]) -> dict[str, str]:
        return data

    config = dataclasses.replace(litestar_config, application_config=AppConfig(route_handlers=[echo_handler]))
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    with TestClient(app=application) as client:
        response = client.post("/echo", json={"key": "value"})

    assert response.status_code == status_codes.HTTP_201_CREATED
    assert response.json() == {"key": "value"}
    assert application.request_max_body_size == _LITESTAR_DEFAULT_REQUEST_MAX_BODY_SIZE


def test_litestar_bootstrap_keeps_explicit_request_max_body_size(litestar_config: LitestarConfig) -> None:
    explicit_max_body_size = 42

    @litestar.post("/echo")
    async def echo_handler(data: JSONBody[dict[str, str]]) -> dict[str, str]:
        return data  # pragma: no cover -- body exceeds the limit before this runs

    config = dataclasses.replace(
        litestar_config,
        application_config=AppConfig(route_handlers=[echo_handler], request_max_body_size=explicit_max_body_size),
    )
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    with TestClient(app=application) as client:
        response = client.post("/echo", json={"key": "value" * explicit_max_body_size})

    assert response.status_code == status_codes.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    assert application.request_max_body_size == explicit_max_body_size


def test_litestar_bootstrap_keeps_explicit_unlimited_request_max_body_size(litestar_config: LitestarConfig) -> None:
    config = dataclasses.replace(litestar_config, application_config=AppConfig(request_max_body_size=None))
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    with TestClient(app=application):
        assert application.request_max_body_size is None


@pytest.mark.parametrize(
    ("application_config", "config_kwargs", "expected_debug"),
    [
        pytest.param(AppConfig(), {}, False, id="default"),
        pytest.param(AppConfig(debug=False), {}, False, id="app-config-debug-off"),
        pytest.param(AppConfig(debug=True), {}, True, id="app-config-debug-on"),
        pytest.param(AppConfig(), {"service_debug": True}, True, id="service-debug-on"),
    ],
)
def test_litestar_debug_follows_app_config_and_service_debug(
    application_config: AppConfig, config_kwargs: dict[str, typing.Any], expected_debug: bool
) -> None:
    config = LitestarConfig(application_config=application_config, **config_kwargs)
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    assert application.debug is expected_debug


def test_litestar_default_request_max_body_size_matches_litestar() -> None:
    """Guard: our constant must stay equal to the default Litestar's own __init__ applies."""
    litestar_default = inspect.signature(litestar.Litestar.__init__).parameters["request_max_body_size"].default

    assert litestar_default == _LITESTAR_DEFAULT_REQUEST_MAX_BODY_SIZE


def test_second_litestar_bootstrapper_bootstrap_raises(litestar_config: LitestarConfig) -> None:
    first = LitestarBootstrapper(bootstrap_config=litestar_config)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        second = LitestarBootstrapper(bootstrap_config=dataclasses.replace(litestar_config))

    try:
        application = first.bootstrap()

        with pytest.raises(ConfigurationError, match="LitestarBootstrapper"):
            second.bootstrap()

        with TestClient(app=application) as client:
            assert client.get(litestar_config.health_checks_path).status_code == status_codes.HTTP_200_OK
    finally:
        first.teardown()


def test_litestar_otel_excludes_infrastructure_paths_normalized_by_litestar(
    litestar_config: LitestarConfig,
) -> None:
    """REGRESSION #248: Litestar strips the trailing slash before the middleware sees the path.

    `health_checks_path="/custom-health/"` reaches `OpenTelemetryMiddleware` as
    `http://host/custom-health`, so an exclude entry carrying the slash never matched and the
    health check was traced anyway. The lookalike route guards the obvious over-correction:
    `ExcludeList` regex-searches unanchored, so a bare `/custom-health` prefix would also
    silence `/custom-healthy`.
    """

    @litestar.get("/custom-healthy")
    async def lookalike_handler() -> dict[str, str]:
        return {"status": "ok"}

    config = dataclasses.replace(litestar_config, application_config=AppConfig(route_handlers=[lookalike_handler]))
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    tracer_provider = get_tracer_provider()
    assert isinstance(tracer_provider, SDKTracerProvider)
    exporter = InMemorySpanExporter()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))

    with TestClient(app=application) as client:
        assert client.get(config.health_checks_path).status_code == status_codes.HTTP_200_OK
        assert client.get(config.prometheus_metrics_path).status_code == status_codes.HTTP_200_OK
        assert client.get("/custom-healthy").status_code == status_codes.HTTP_200_OK

    span_names = [span.name for span in exporter.get_finished_spans()]
    assert "GET /custom-health" not in span_names
    assert "GET /custom-metrics" not in span_names
    assert "GET /custom-healthy" in span_names


def test_litestar_otel_keeps_caller_supplied_excluded_urls_as_regexes(litestar_config: LitestarConfig) -> None:
    """`opentelemetry_excluded_urls` entries are OpenTelemetry regexes, so anchoring must not touch them."""

    @litestar.get("/items/{item_id:int}")
    async def get_item(item_id: FromPath[int]) -> dict[str, int]:
        return {"item_id": item_id}

    config = dataclasses.replace(
        litestar_config,
        application_config=AppConfig(route_handlers=[get_item]),
        opentelemetry_excluded_urls=[r"/items/\d{1,2}$"],
    )
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    tracer_provider = get_tracer_provider()
    assert isinstance(tracer_provider, SDKTracerProvider)
    exporter = InMemorySpanExporter()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))

    with TestClient(app=application) as client:
        assert client.get("/items/42").status_code == status_codes.HTTP_200_OK

    assert exporter.get_finished_spans() == ()


def _bootstrap_with_span_exporter(config: LitestarConfig) -> tuple[litestar.Litestar, InMemorySpanExporter]:
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()
    tracer_provider = get_tracer_provider()
    assert isinstance(tracer_provider, SDKTracerProvider)
    exporter = InMemorySpanExporter()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    return application, exporter


def _server_spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    return [span for span in exporter.get_finished_spans() if span.kind == SpanKind.SERVER]


@pytest.mark.parametrize("root_path", ["", "/api"])
@pytest.mark.parametrize(("health_path", "metrics_path"), [("/health", "/metrics"), ("/", "/metrics/")])
def test_litestar_otel_excludes_only_exact_infrastructure_endpoints(
    health_path: str, metrics_path: str, root_path: str
) -> None:
    @litestar.get(["/health/details", "/metrics/report", "/items/42", "/items/abc"])
    async def work() -> str:
        return "ok"

    config = LitestarConfig(
        application_config=AppConfig(route_handlers=[work]),
        logging_enabled=False,
        opentelemetry_log_traces=True,
        health_checks_path=health_path,
        prometheus_metrics_path=metrics_path,
        opentelemetry_excluded_urls=[r"/items/\d+$"],
    )
    application, exporter = _bootstrap_with_span_exporter(config)
    paths = sorted({health_path, metrics_path, f"{health_path.rstrip('/')}/", f"{metrics_path.rstrip('/')}/"})
    paths.extend(["/health/details", "/metrics/report", "/items/42", "/items/abc"])

    with TestClient(app=application, root_path=root_path) as client:
        for path in paths:
            assert client.get(path).status_code == status_codes.HTTP_200_OK

    assert sorted(span.name for span in _server_spans(exporter)) == [
        "GET /health/details",
        "GET /items/abc",
        "GET /metrics/report",
    ]


def test_litestar_prometheus_excludes_infrastructure_and_user_paths() -> None:
    suffix = uuid.uuid4().hex
    normal_path = f"/health-{suffix}/report"
    excluded_path = f"/excluded-{suffix}"
    config = LitestarConfig(
        health_checks_path=f"/health-{suffix}",
        prometheus_metrics_path=f"/metrics-{suffix}",
        prometheus_additional_params={"exclude": f"^{excluded_path}$"},
    )

    async def items() -> list[int]:
        return [1]

    config.application_config.route_handlers.extend(
        [litestar.get(normal_path)(items), litestar.get(excluded_path)(items)]
    )
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()
    with TestClient(application) as client:
        for path in (config.health_checks_path, config.prometheus_metrics_path, excluded_path, normal_path):
            assert client.get(path).is_success

    for path in (config.health_checks_path, config.prometheus_metrics_path, excluded_path):
        assert prometheus_request_count("litestar_requests_total", "path", path) == 0
    assert prometheus_request_count("litestar_requests_total", "path", normal_path) == 1


def _http_request_counts(config: LitestarConfig) -> tuple[int, float]:
    """Return the OpenTelemetry and Prometheus request counts after one request."""
    path: typing.Final = f"/items-{uuid.uuid4().hex}"

    async def get_items() -> list[int]:
        return [1]

    config = dataclasses.replace(config, application_config=AppConfig(route_handlers=[litestar.get(path)(get_items)]))
    with in_memory_opentelemetry_metric_reader() as reader:
        bootstrapper = LitestarBootstrapper(bootstrap_config=config)
        application = bootstrapper.bootstrap()
    try:
        with TestClient(app=application) as client:
            assert client.get(path).status_code == status_codes.HTTP_200_OK
        return opentelemetry_http_request_count(reader), prometheus_request_count(
            "litestar_requests_total", "path", path
        )
    finally:
        bootstrapper.teardown()


@pytest.mark.parametrize(("overrides", "expected"), HTTP_METRIC_CASES)
def test_litestar_http_metrics_are_recorded_once(
    litestar_config: LitestarConfig, overrides: dict[str, typing.Any], expected: tuple[int, int]
) -> None:
    assert _http_request_counts(dataclasses.replace(litestar_config, **overrides)) == expected


def test_litestar_prometheus_still_serves_metrics_while_opentelemetry_records_http_metrics(
    litestar_config: LitestarConfig,
) -> None:
    config = dataclasses.replace(litestar_config, opentelemetry_metrics_endpoint="localhost:4317")
    with in_memory_opentelemetry_metric_reader():
        bootstrapper = LitestarBootstrapper(bootstrap_config=config)
        application = bootstrapper.bootstrap()
    try:
        with TestClient(app=application) as client:
            assert client.get(config.prometheus_metrics_path).status_code == status_codes.HTTP_200_OK
    finally:
        bootstrapper.teardown()


def test_litestar_otel_registers_litestars_own_plugin(litestar_config: LitestarConfig) -> None:
    config = dataclasses.replace(litestar_config, opentelemetry_metrics_endpoint="localhost:4317")
    bootstrapper = LitestarBootstrapper(bootstrap_config=config)

    try:
        bootstrapper.bootstrap()

        plugins = [plugin for plugin in config.application_config.plugins if isinstance(plugin, OpenTelemetryPlugin)]
        assert len(plugins) == 1
        assert plugins[0].config.tracer_provider is get_tracer_provider()
        assert plugins[0].config.meter_provider is get_meter_provider()
        assert isinstance(get_meter_provider(), SDKMeterProvider)
    finally:
        bootstrapper.teardown()


def test_litestar_otel_keeps_user_plugins(litestar_config: LitestarConfig) -> None:
    class UserPlugin(InitPluginProtocol):
        def on_app_init(self, app_config: AppConfig) -> AppConfig:
            return app_config

    config = dataclasses.replace(litestar_config, application_config=AppConfig(plugins=[UserPlugin()]))
    application = LitestarBootstrapper(bootstrap_config=config).bootstrap()

    assert any(isinstance(plugin, UserPlugin) for plugin in application.plugins.init)
    assert any(isinstance(plugin, OpenTelemetryPlugin) for plugin in application.plugins.init)


def test_litestar_otel_span_carries_route_template(litestar_config: LitestarConfig) -> None:
    @litestar.get("/users/{user_id:int}")
    async def get_user(user_id: FromPath[int]) -> dict[str, int]:
        return {"user_id": user_id}

    config = dataclasses.replace(litestar_config, application_config=AppConfig(route_handlers=[get_user]))
    application, exporter = _bootstrap_with_span_exporter(config)

    with TestClient(app=application) as client:
        assert client.get("/users/123").status_code == status_codes.HTTP_200_OK

    server_spans = _server_spans(exporter)
    assert [span.name for span in server_spans] == ["GET /users/{user_id}"]
    assert server_spans[0].attributes is not None
    assert server_spans[0].attributes["http.route"] == "/users/{user_id}"


def _span_kinds_for_one_request(config: LitestarConfig) -> list[SpanKind]:
    @litestar.get("/items")
    async def get_items() -> list[int]:
        return [1]

    config = dataclasses.replace(config, application_config=AppConfig(route_handlers=[get_items]))
    application, exporter = _bootstrap_with_span_exporter(config)

    with TestClient(app=application) as client:
        assert client.get("/items").status_code == status_codes.HTTP_200_OK

    return sorted((span.kind for span in exporter.get_finished_spans()), key=lambda kind: kind.value)


def test_litestar_otel_exclude_spans_defaults_to_only_the_server_span(litestar_config: LitestarConfig) -> None:
    assert _span_kinds_for_one_request(litestar_config) == [SpanKind.SERVER]


def test_litestar_otel_exclude_spans_emptied_records_the_event_spans(litestar_config: LitestarConfig) -> None:
    config = dataclasses.replace(litestar_config, opentelemetry_exclude_spans=[])

    assert SpanKind.INTERNAL in _span_kinds_for_one_request(config)


def test_litestar_otel_unmatched_path_span_is_named_by_method_only(litestar_config: LitestarConfig) -> None:
    """A 404 never reaches the route stack, so its span must not carry the raw path that scanners vary."""
    application, exporter = _bootstrap_with_span_exporter(litestar_config)

    with TestClient(app=application) as client:
        assert client.get("/missing/abc").status_code == status_codes.HTTP_404_NOT_FOUND

    server_spans = _server_spans(exporter)
    assert [span.name for span in server_spans] == ["GET"]
    assert server_spans[0].attributes is not None
    assert "http.route" not in server_spans[0].attributes


def test_litestar_otel_honors_excluded_urls_from_environment(
    litestar_config: LitestarConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_PYTHON_LITESTAR_EXCLUDED_URLS", "/from-env")

    @litestar.get("/from-env")
    async def from_env() -> None: ...

    @litestar.get("/other")
    async def other() -> None: ...

    config = dataclasses.replace(litestar_config, application_config=AppConfig(route_handlers=[from_env, other]))
    application, exporter = _bootstrap_with_span_exporter(config)

    with TestClient(app=application) as client:
        client.get("/from-env")
        client.get("/other")

    assert [span.name for span in _server_spans(exporter)] == ["GET /other"]


def test_litestar_otel_traces_everything_when_nothing_is_excluded(litestar_config: LitestarConfig) -> None:
    """An empty exclude list compiles to a pattern matching every path, so it must never reach the plugin."""

    @litestar.get("/traced")
    async def traced() -> None: ...

    config = dataclasses.replace(
        litestar_config,
        application_config=AppConfig(route_handlers=[traced]),
        prometheus_metrics_path="",
        opentelemetry_generate_health_check_spans=True,
    )
    application, exporter = _bootstrap_with_span_exporter(config)

    with TestClient(app=application) as client:
        client.get("/traced")

    assert [span.name for span in _server_spans(exporter)] == ["GET /traced"]


@pytest.mark.parametrize(("probe", "expected_status", "expected_health_status"), HEALTH_PROBE_CASES)
def test_litestar_health_check_runs_probes(
    litestar_config: LitestarConfig,
    probe: HealthProbe,
    expected_status: int,
    expected_health_status: bool,
) -> None:
    config = dataclasses.replace(litestar_config, health_checks_probes={"cache": probe})
    bootstrapper = LitestarBootstrapper(bootstrap_config=config)
    application = bootstrapper.bootstrap()
    with TestClient(app=application) as test_client:
        response = test_client.get(config.health_checks_path)

    assert response.status_code == expected_status
    assert response.json() == {
        "health_status": expected_health_status,
        "service_name": "microservice",
        "service_version": "2.0.0",
    }


def test_litestar_openapi_and_prometheus_fall_back_to_default_service_name() -> None:
    application = LitestarBootstrapper(bootstrap_config=LitestarConfig()).bootstrap()
    assert application.openapi_config is not None
    assert application.openapi_config.title == "micro-service"
    assert application.openapi_config.version == "1.0.0"
    with TestClient(app=application) as client:
        client.get("/health/")
        assert 'app_name="micro-service"' in client.get("/metrics").text


def test_litestar_swagger_path_conflict_names_canonical_setting() -> None:
    config = LitestarConfig(swagger_additional_params={"path": "/custom"})
    with pytest.raises(ConfigurationError, match="swagger_path"):
        LitestarBootstrapper(config).bootstrap()
