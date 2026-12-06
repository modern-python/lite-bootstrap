import contextlib
import dataclasses
import functools
import inspect
import threading
import time
import typing
from _thread import LockType
from collections.abc import AsyncGenerator, Mapping

from lite_bootstrap import import_checker
from lite_bootstrap.bootstrappers.base import BaseBootstrapper
from lite_bootstrap.instruments.healthchecks_instrument import HealthChecksConfig, HealthChecksInstrument
from lite_bootstrap.instruments.logging_instrument import LoggingConfig, LoggingInstrument
from lite_bootstrap.instruments.opentelemetry_instrument import OpenTelemetryAsgiConfig, OpenTelemetryInstrument
from lite_bootstrap.instruments.prometheus_instrument import PrometheusHttpConfig, PrometheusInstrument
from lite_bootstrap.instruments.pyroscope_instrument import PyroscopeConfig, PyroscopeInstrument
from lite_bootstrap.instruments.sentry_instrument import (
    SentryInstrument,
    SentryLeanCaptureConfig,
    disable_sentry_integrations,
    warn_about_sentry_integrations_installed_earlier,
)


if import_checker.is_fastmcp_installed:
    from fastmcp import FastMCP
    from fastmcp.server.http import StarletteWithLifespan
    from fastmcp.server.middleware import Middleware, MiddlewareContext
    from fastmcp.server.providers.addressing import parse_hashed_backend_name
    from starlette import status
    from starlette.middleware import Middleware as StarletteMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.types import ASGIApp

if import_checker.is_fastmcp_opentelemetry_installed:
    from opentelemetry.metrics import get_meter_provider
    from starlette.routing import BaseRoute, Match, Mount, Route
    from starlette.types import Scope

    from lite_bootstrap.helpers.opentelemetry_asgi import build_opentelemetry_middleware

if import_checker.is_fastmcp_installed and import_checker.is_sentry_installed:
    from sentry_sdk.integrations.starlette import StarletteIntegration

    from lite_bootstrap.helpers.starlette_sentry import StarletteSentryCaptureMiddleware

if import_checker.is_structlog_installed:
    import structlog

    fastmcp_access_logger: typing.Final = structlog.get_logger("mcp.access")

if import_checker.is_prometheus_client_installed:
    import prometheus_client

if import_checker.is_prometheus_fastapi_instrumentator_installed:
    from prometheus_fastapi_instrumentator import Instrumentator
    from prometheus_fastapi_instrumentator import metrics as instrumentator_metrics
    from prometheus_fastapi_instrumentator.middleware import PrometheusInstrumentatorMiddleware

    _DEFAULT_METRICS_PARAMETERS: typing.Final = frozenset(inspect.signature(instrumentator_metrics.default).parameters)

    class _FastMcpPrometheusHttpMiddleware(PrometheusInstrumentatorMiddleware):
        def __init__(
            self,
            app: "ASGIApp",
            *,
            inprogress_gauge: "prometheus_client.Gauge",
            **kwargs: typing.Any,  # noqa: ANN401
        ) -> None:
            kwargs["should_instrument_requests_inprogress"] = False
            super().__init__(app, **kwargs)
            self.inprogress = inprogress_gauge
            self.should_instrument_requests_inprogress = True


_TOOL_CALL_STATUS_SUCCESS: typing.Final = "success"
_TOOL_CALL_STATUS_ERROR: typing.Final = "error"

# Set by StarletteInstrumentor too, so an application is never traced twice
_OPENTELEMETRY_INSTRUMENTED_MARKER: typing.Final = "_is_instrumented_by_opentelemetry"


def _make_fastmcp() -> "FastMCP[typing.Any]":
    return FastMCP()


def _postprocess_http_apps(
    application: "FastMCP[typing.Any]",
    postprocess: "typing.Callable[[StarletteWithLifespan], StarletteWithLifespan]",
) -> typing.Callable[[], None]:
    """Pass every ASGI application ``http_app()`` builds through ``postprocess``; return the undo.

    FastMCP builds its ASGI application lazily, when the user calls ``http_app()`` after bootstrap or
    ``run(transport="http")`` calls it, so there is nothing to instrument at bootstrap time.
    """
    previous_override: typing.Final = vars(application).get("http_app")
    build_http_app: typing.Final = application.http_app

    def http_app(*args: typing.Any, **kwargs: typing.Any) -> "StarletteWithLifespan":  # noqa: ANN401
        return postprocess(build_http_app(*args, **kwargs))

    vars(application)["http_app"] = http_app

    def restore() -> None:
        if previous_override is None:
            del application.http_app
        else:
            application.http_app = previous_override

    return restore


def _build_tool_call_metrics(
    registry: "prometheus_client.CollectorRegistry",
) -> tuple["prometheus_client.Counter", "prometheus_client.Histogram"]:
    # The registry rejects a second collector of the same name, so a later bootstrap reuses the first
    registered_collectors: typing.Final = registry._names_to_collectors  # noqa: SLF001
    if "fastmcp_tool_calls_total" in registered_collectors:
        return (
            typing.cast("prometheus_client.Counter", registered_collectors["fastmcp_tool_calls_total"]),
            typing.cast("prometheus_client.Histogram", registered_collectors["fastmcp_tool_call_duration_seconds"]),
        )
    return (
        prometheus_client.Counter(
            "fastmcp_tool_calls_total",
            "Number of MCP tool calls by tool and outcome.",
            ["tool", "status"],
            registry=registry,
        ),
        prometheus_client.Histogram(
            "fastmcp_tool_call_duration_seconds", "Duration of MCP tool calls by tool.", ["tool"], registry=registry
        ),
    )


def build_fastmcp_route_details_from_scope(
    scope: "Scope",
    routes: "typing.Iterable[BaseRoute]",
) -> tuple[str, dict[str, str]]:
    method: typing.Final = str(scope.get("method", "HTTP")).strip()
    for route in routes:
        if isinstance(route, (Route, Mount)) and route.path and route.matches(scope)[0] == Match.FULL:
            return f"{method} {route.path}", {"http.route": route.path}
    # Unmatched paths get no `http.route`: a raw path would let scanners explode span cardinality
    return method, {}


if import_checker.is_fastmcp_installed:

    class FastMcpPrometheusMiddleware(Middleware):
        def __init__(
            self,
            tool_calls_total: "prometheus_client.Counter",
            tool_call_duration_seconds: "prometheus_client.Histogram",
        ) -> None:
            self.tool_calls_total = tool_calls_total
            self.tool_call_duration_seconds = tool_call_duration_seconds

        async def on_call_tool(
            self,
            context: "MiddlewareContext[typing.Any]",
            call_next: "typing.Callable[[MiddlewareContext[typing.Any]], typing.Awaitable[typing.Any]]",
        ) -> typing.Any:  # noqa: ANN401
            tool_name = context.message.name
            fastmcp_context: typing.Final = context.fastmcp_context
            tool = None
            if fastmcp_context is not None:
                tool = await fastmcp_context.fastmcp.get_tool(tool_name)
                if tool is None:
                    hashed_name = parse_hashed_backend_name(tool_name)
                    if hashed_name is not None:
                        tool = await fastmcp_context.fastmcp.get_tool_by_hash(*hashed_name)
                        if tool is not None:
                            tool_name = f"{hashed_name[0]}_{tool.name}"
            if tool is None:
                return await call_next(context)
            start_time: typing.Final = time.perf_counter()
            try:
                result = await call_next(context)
            except Exception:
                self.tool_calls_total.labels(tool=tool_name, status=_TOOL_CALL_STATUS_ERROR).inc()
                raise
            finally:
                self.tool_call_duration_seconds.labels(tool=tool_name).observe(time.perf_counter() - start_time)
            outcome = _TOOL_CALL_STATUS_ERROR if result.is_error else _TOOL_CALL_STATUS_SUCCESS
            self.tool_calls_total.labels(tool=tool_name, status=outcome).inc()
            return result

    class FastMcpLoggingMiddleware(Middleware):
        async def on_message(
            self,
            context: "MiddlewareContext[typing.Any]",
            call_next: "typing.Callable[[MiddlewareContext[typing.Any]], typing.Awaitable[typing.Any]]",
        ) -> typing.Any:  # noqa: ANN401
            start_time = time.perf_counter_ns()
            mcp_fields = {
                "method": context.method,
                "source": context.source,
                "type": context.type,
            }
            try:
                result = await call_next(context)
            except Exception:
                fastmcp_access_logger.exception(
                    context.method or "unknown",
                    mcp=mcp_fields,
                    duration=time.perf_counter_ns() - start_time,
                )
                raise

            fastmcp_access_logger.info(
                context.method or "unknown",
                mcp=mcp_fields,
                duration=time.perf_counter_ns() - start_time,
            )
            return result


@dataclasses.dataclass(kw_only=True, slots=True, frozen=True)
class FastMcpConfig(
    HealthChecksConfig,
    LoggingConfig,
    OpenTelemetryAsgiConfig,
    PrometheusHttpConfig,
    PyroscopeConfig,
    SentryLeanCaptureConfig,
):
    application: "FastMCP[typing.Any]" = dataclasses.field(default_factory=_make_fastmcp)
    logging_access_log_enabled: bool = False
    fastmcp_prometheus_tool_metrics_enabled: bool = True
    prometheus_instrumentator_additional_params: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    prometheus_instrument_additional_params: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    _opentelemetry_exclusions_use_comma_separator: typing.ClassVar[bool] = True
    _sentry_lean_replaced_integrations: typing.ClassVar[Mapping[str, str]] = {"starlette": "StarletteIntegration"}


@dataclasses.dataclass(kw_only=True)
class FastMcpHealthChecksInstrument(HealthChecksInstrument[FastMcpConfig]):
    def bootstrap(self) -> None:
        config = self.bootstrap_config

        @config.application.custom_route(
            config.health_checks_path,
            methods=["GET"],
            name="health_check",
            include_in_schema=config.health_checks_include_in_schema,
        )
        async def health_check_handler(_: "Request") -> "JSONResponse":
            health_status = await self.define_health_status()
            return JSONResponse(
                dict(self.render_health_check_data(health_status=health_status)),
                status_code=status.HTTP_200_OK if health_status else status.HTTP_503_SERVICE_UNAVAILABLE,
            )


@dataclasses.dataclass(kw_only=True)
class FastMcpOpenTelemetryInstrument(OpenTelemetryInstrument[FastMcpConfig]):
    missing_dependency_message = "opentelemetry-instrumentation-asgi is not installed"
    _restore_http_app: typing.Callable[[], None] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    @staticmethod
    def dependencies_installed() -> bool:
        return OpenTelemetryInstrument.dependencies_installed() and import_checker.is_fastmcp_opentelemetry_installed

    def _instrument_http_app(self, http_application: "StarletteWithLifespan") -> "StarletteWithLifespan":
        if getattr(http_application, _OPENTELEMETRY_INSTRUMENTED_MARKER, False):
            return http_application
        http_application.add_middleware(
            build_opentelemetry_middleware,
            infrastructure_paths=self._build_infrastructure_excluded_paths(),
            default_span_details=functools.partial(
                build_fastmcp_route_details_from_scope, routes=http_application.routes
            ),
            excluded_urls=",".join(self._build_excluded_url_patterns("STARLETTE")),
            exclude_spans=self.bootstrap_config.opentelemetry_exclude_spans,
            tracer_provider=self.tracer_provider,
            meter_provider=get_meter_provider(),
        )
        setattr(http_application, _OPENTELEMETRY_INSTRUMENTED_MARKER, True)
        return http_application

    def _bootstrap_telemetry(self) -> None:
        super()._bootstrap_telemetry()
        self._restore_http_app = _postprocess_http_apps(self.bootstrap_config.application, self._instrument_http_app)

    def teardown(self) -> None:
        try:
            super().teardown()
        finally:
            if self._restore_http_app is not None:
                self._restore_http_app()
                self._restore_http_app = None


@dataclasses.dataclass(kw_only=True)
class FastMcpPrometheusInstrument(PrometheusInstrument[FastMcpConfig]):
    missing_dependency_message = "prometheus_client or prometheus_fastapi_instrumentator is not installed"
    _restore_http_app: typing.Callable[[], None] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )
    _default_metrics: typing.Callable[..., typing.Any] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )
    _inprogress_gauges: dict[tuple[str, tuple[str, ...]], "prometheus_client.Gauge"] = dataclasses.field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _inprogress_gauge_lock: LockType = dataclasses.field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )

    @staticmethod
    def dependencies_installed() -> bool:
        return (
            import_checker.is_prometheus_client_installed
            and import_checker.is_prometheus_fastapi_instrumentator_installed
        )

    def _instrument_http_app(
        self, http_application: "StarletteWithLifespan", *, registry: "prometheus_client.CollectorRegistry"
    ) -> "StarletteWithLifespan":
        config: typing.Final = self.bootstrap_config
        instrumentator_params = dict(config.prometheus_instrumentator_additional_params)
        instrumentator_params["registry"] = registry
        instrumentator_params["excluded_handlers"] = [
            *instrumentator_params.get("excluded_handlers", []),
            *self.infrastructure_excluded_patterns(),
        ]
        # A second http_app() would register the default metrics again, which the instrumentator
        # treats as a duplicate and silently skips, so every application shares the first set.
        if self._default_metrics is None:
            default_metrics_params: typing.Final[dict[str, typing.Any]] = {
                name: value
                for name, value in {**instrumentator_params, **config.prometheus_instrument_additional_params}.items()
                if name in _DEFAULT_METRICS_PARAMETERS
            }
            self._default_metrics = instrumentator_metrics.default(**default_metrics_params)
        middleware_count = len(http_application.user_middleware)
        instrumentator = Instrumentator(**instrumentator_params).add(self._default_metrics)
        instrumentator.instrument(http_application, **config.prometheus_instrument_additional_params)
        if (
            instrumentator.should_instrument_requests_inprogress
            and len(http_application.user_middleware) > middleware_count
        ):
            # Upstream creates a global gauge per app; share one in the configured registry instead.
            labels = ("method", "handler") if instrumentator.inprogress_labels else ()
            gauge = self._get_inprogress_gauge(registry, instrumentator.inprogress_name, labels)
            http_application.user_middleware[0] = StarletteMiddleware(
                _FastMcpPrometheusHttpMiddleware,
                inprogress_gauge=gauge,
                **http_application.user_middleware[0].kwargs,
            )
        return http_application

    def _get_inprogress_gauge(
        self, registry: "prometheus_client.CollectorRegistry", name: str, labels: tuple[str, ...]
    ) -> "prometheus_client.Gauge":
        key = (name, labels)
        with self._inprogress_gauge_lock:
            gauge = self._inprogress_gauges.get(key)
            if gauge is None:
                gauge = prometheus_client.Gauge(
                    name,
                    "Number of HTTP requests in progress.",
                    labels,
                    registry=registry,
                    multiprocess_mode="livesum",
                )
                self._inprogress_gauges[key] = gauge
            return gauge

    def bootstrap(self) -> None:
        config = self.bootstrap_config
        registry = config.prometheus_instrumentator_additional_params.get("registry") or prometheus_client.REGISTRY
        if config.is_prometheus_http_metrics_on(
            opentelemetry_records_http_metrics=FastMcpOpenTelemetryInstrument.is_recording_metrics(config)
        ):
            self._restore_http_app = _postprocess_http_apps(
                config.application, functools.partial(self._instrument_http_app, registry=registry)
            )
        if config.fastmcp_prometheus_tool_metrics_enabled:
            config.application.add_middleware(FastMcpPrometheusMiddleware(*_build_tool_call_metrics(registry)))

        @config.application.custom_route(
            config.prometheus_metrics_path,
            methods=["GET"],
            name="metrics",
            include_in_schema=config.prometheus_metrics_include_in_schema,
        )
        async def metrics_handler(_: "Request") -> "Response":
            return Response(
                prometheus_client.generate_latest(registry),
                headers={"content-type": prometheus_client.CONTENT_TYPE_LATEST},
            )

    def teardown(self) -> None:
        if self._restore_http_app is not None:
            self._restore_http_app()
            self._restore_http_app = None


@dataclasses.dataclass(kw_only=True)
class FastMcpSentryInstrument(SentryInstrument[FastMcpConfig]):
    _restore_http_app: typing.Callable[[], None] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    def _build_init_params(self) -> dict[str, typing.Any]:
        init_params: typing.Final = super()._build_init_params()
        if self.bootstrap_config.is_sentry_lean_error_capture_on():
            disable_sentry_integrations(init_params, [StarletteIntegration])
        return init_params

    @staticmethod
    def _capture_errors_of_http_app(http_application: "StarletteWithLifespan") -> "StarletteWithLifespan":
        http_application.add_middleware(StarletteSentryCaptureMiddleware, routes=http_application.routes)
        return http_application

    def bootstrap(self) -> None:
        super().bootstrap()
        if not self.bootstrap_config.is_sentry_lean_error_capture_on():
            return
        warn_about_sentry_integrations_installed_earlier([StarletteIntegration])
        self._restore_http_app = _postprocess_http_apps(
            self.bootstrap_config.application, self._capture_errors_of_http_app
        )

    def teardown(self) -> None:
        try:
            super().teardown()
        finally:
            if self._restore_http_app is not None:
                self._restore_http_app()
                self._restore_http_app = None


@dataclasses.dataclass(kw_only=True)
class FastMcpLoggingInstrument(LoggingInstrument[FastMcpConfig]):
    def bootstrap(self) -> None:
        super().bootstrap()
        if not self.bootstrap_config.logging_access_log_enabled:
            return
        self.bootstrap_config.application.add_middleware(FastMcpLoggingMiddleware())


class FastMcpBootstrapper(BaseBootstrapper["FastMCP[typing.Any]", FastMcpConfig]):
    instruments_types: typing.ClassVar = [
        FastMcpOpenTelemetryInstrument,
        PyroscopeInstrument,
        FastMcpSentryInstrument,
        FastMcpHealthChecksInstrument,
        FastMcpLoggingInstrument,
        FastMcpPrometheusInstrument,
    ]
    not_ready_message = "fastmcp is not installed"

    def is_ready(self) -> bool:
        return import_checker.is_fastmcp_installed

    def __init__(self, bootstrap_config: FastMcpConfig) -> None:
        super().__init__(bootstrap_config)
        application = self.bootstrap_config.application
        self._attach_teardown_once(application, lambda: self._wrap_lifespan(application))

    def _wrap_lifespan(self, application: "FastMCP[typing.Any]") -> None:
        # FastMCP unwinds provider lifespans before its user lifespan.
        user_lifespan = application._lifespan  # noqa: SLF001

        @contextlib.asynccontextmanager
        async def lifespan(server: "FastMCP[typing.Any]") -> AsyncGenerator[typing.Any]:
            with self._teardown_after_lifecycle():
                async with user_lifespan(server) as result:
                    yield result

        application._lifespan = lifespan  # noqa: SLF001

    def _prepare_application(self) -> "FastMCP[typing.Any]":
        return self.bootstrap_config.application
