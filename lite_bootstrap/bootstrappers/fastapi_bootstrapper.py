import contextlib
import dataclasses
import time
import typing
import weakref
from collections.abc import AsyncGenerator, Mapping

from lite_bootstrap import import_checker
from lite_bootstrap.bootstrappers.base import BaseBootstrapper
from lite_bootstrap.exceptions import ConfigurationError, collect_teardown_errors
from lite_bootstrap.helpers.fastapi_helpers import enable_offline_docs
from lite_bootstrap.helpers.warn import warn_at_caller
from lite_bootstrap.instruments.cors_instrument import CorsConfig, CorsInstrument
from lite_bootstrap.instruments.healthchecks_instrument import (
    HealthChecksConfig,
    HealthChecksInstrument,
    HealthCheckTypedDict,
)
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
from lite_bootstrap.instruments.swagger_instrument import SwaggerConfig, SwaggerInstrument
from lite_bootstrap.types import UNSET, UnsetType


if typing.TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

if import_checker.is_fastapi_installed:
    import fastapi
    from fastapi.middleware.cors import CORSMiddleware

if import_checker.is_fastapi_installed and import_checker.is_sentry_installed:
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration

    from lite_bootstrap.helpers.starlette_sentry import StarletteSentryCaptureMiddleware

if import_checker.is_structlog_installed:
    import structlog

    fastapi_access_logger: typing.Final = structlog.get_logger("http.access")

if import_checker.is_opentelemetry_installed:
    from opentelemetry.metrics import get_meter_provider

if import_checker.is_fastapi_opentelemetry_installed:
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from starlette.middleware.errors import ServerErrorMiddleware

    from lite_bootstrap.helpers.opentelemetry_asgi import ExcludeInfrastructureTelemetry

if import_checker.is_prometheus_fastapi_instrumentator_installed:
    from prometheus_fastapi_instrumentator import Instrumentator


@dataclasses.dataclass(kw_only=True, slots=True, frozen=True)
class FastAPIConfig(
    CorsConfig,
    HealthChecksConfig,
    LoggingConfig,
    OpenTelemetryAsgiConfig,
    PrometheusHttpConfig,
    PyroscopeConfig,
    SentryLeanCaptureConfig,
    SwaggerConfig,
):
    application: "fastapi.FastAPI | UnsetType" = UNSET
    application_kwargs: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    prometheus_instrumentator_additional_params: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    prometheus_instrument_additional_params: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    prometheus_expose_additional_params: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    logging_access_log_enabled: bool = False
    _opentelemetry_exclusions_use_comma_separator: typing.ClassVar[bool] = True
    _sentry_lean_replaced_integrations: typing.ClassVar[Mapping[str, str]] = {
        "starlette": "StarletteIntegration",
        "fastapi": "FastApiIntegration",
    }

    def __post_init__(self) -> None:
        # @dataclass(slots=True) replaces the class object, breaking bare super().
        super(FastAPIConfig, self).__post_init__()
        if not import_checker.is_fastapi_installed:
            msg = "fastapi is not installed"
            raise ConfigurationError(msg)

        if isinstance(self.application, UnsetType):
            if "docs_url" in self.application_kwargs:
                msg = "Use swagger_path to configure docs_url when lite-bootstrap creates the FastAPI application"
                raise ConfigurationError(msg)
            application = fastapi.FastAPI(docs_url=self.swagger_path, **self.application_kwargs)
            # FastAPIConfig stays frozen for user-facing immutability; __post_init__ needs
            # to set application after construction, so we bypass the freeze here.
            object.__setattr__(self, "application", application)
            application.title = self.service_name_or_default
            application.debug = self.service_debug
            application.version = self.service_version_or_default
        elif self.application_kwargs:
            warn_at_caller("application_kwargs must be used without application")

    @property
    def app(self) -> "fastapi.FastAPI":
        """The application narrowed past the UNSET sentinel that ``__post_init__`` has replaced."""
        if isinstance(self.application, UnsetType):
            msg = "FastAPIConfig.application is UNSET; __post_init__ did not run"
            raise TypeError(msg)
        return self.application


class _AccessLogMiddleware:
    """One structured line per request, pure ASGI."""

    def __init__(self, app: "ASGIApp", *, excluded_paths: tuple[str, ...]) -> None:
        self.app = app
        self.excluded_paths = excluded_paths

    def _is_excluded(self, path: str) -> bool:
        normalized_path = path.rstrip("/")
        return any(
            normalized_path == excluded_path or normalized_path.startswith(f"{excluded_path}/")
            for excluded_path in self.excluded_paths
        )

    @staticmethod
    def _http_fields(scope: "Scope", status_code: int | None) -> dict[str, typing.Any]:
        content_type = ""
        for header_name, header_value in scope.get("headers", ()):
            if header_name == b"content-type":
                content_type = header_value.decode("latin-1")
                break
        return {
            "method": scope.get("method", ""),
            "path": scope.get("path", ""),
            "content_type": content_type,
            "path_params": scope.get("path_params", {}),
            "status_code": status_code,
        }

    async def __call__(self, scope: "Scope", receive: "Receive", send: "Send") -> None:
        if scope["type"] != "http" or self._is_excluded(scope["path"]):
            await self.app(scope, receive, send)
            return

        status_code: int | None = None

        async def send_wrapper(message: "Message") -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        started_at = time.perf_counter_ns()
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            fastapi_access_logger.exception(
                "http_request",
                http=self._http_fields(scope, status_code),
                duration=time.perf_counter_ns() - started_at,
            )
            raise
        fastapi_access_logger.info(
            "http_request",
            http=self._http_fields(scope, status_code),
            duration=time.perf_counter_ns() - started_at,
        )


@dataclasses.dataclass(kw_only=True)
class FastAPILoggingInstrument(LoggingInstrument[FastAPIConfig]):
    def bootstrap(self) -> None:
        super().bootstrap()
        if not self.bootstrap_config.logging_access_log_enabled:
            return
        self.bootstrap_config.app.add_middleware(_AccessLogMiddleware, excluded_paths=self._build_excluded_paths())


@dataclasses.dataclass(kw_only=True, slots=True)
class FastAPICorsInstrument(CorsInstrument[FastAPIConfig]):
    def bootstrap(self) -> None:
        self.bootstrap_config.app.add_middleware(CORSMiddleware, **self.cors_kwargs)


@dataclasses.dataclass(kw_only=True, slots=True)
class FastAPIHealthChecksInstrument(HealthChecksInstrument[FastAPIConfig]):
    def build_fastapi_health_check_router(self) -> "fastapi.APIRouter":
        fastapi_router = fastapi.APIRouter(
            tags=["probes"],
            include_in_schema=self.bootstrap_config.health_checks_include_in_schema,
        )

        @fastapi_router.get(self.bootstrap_config.health_checks_path)
        async def health_check_handler(response: fastapi.Response) -> HealthCheckTypedDict:
            health_status = await self.define_health_status()
            if not health_status:
                response.status_code = fastapi.status.HTTP_503_SERVICE_UNAVAILABLE
            return self.render_health_check_data(health_status=health_status)

        return fastapi_router

    def bootstrap(self) -> None:
        self.bootstrap_config.app.include_router(self.build_fastapi_health_check_router())


@dataclasses.dataclass(kw_only=True)
class FastAPIOpenTelemetryInstrument(OpenTelemetryInstrument[FastAPIConfig]):
    missing_dependency_message = "opentelemetry-instrumentation-fastapi is not installed"
    _owns_app_instrumentation: bool = dataclasses.field(default=False, init=False, repr=False, compare=False)
    _restore_infrastructure_exclusions: typing.Callable[[], None] | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    @staticmethod
    def dependencies_installed() -> bool:
        return OpenTelemetryInstrument.dependencies_installed() and import_checker.is_fastapi_opentelemetry_installed

    def _bootstrap_telemetry(self) -> None:
        super()._bootstrap_telemetry()
        app = self.bootstrap_config.app
        if not getattr(app, "_is_instrumented_by_opentelemetry", False):
            FastAPIInstrumentor.instrument_app(
                app=app,
                tracer_provider=self.tracer_provider,
                meter_provider=get_meter_provider(),
                excluded_urls=",".join(self._build_excluded_url_patterns("FASTAPI")),
                exclude_spans=self.bootstrap_config.opentelemetry_exclude_spans,
            )
            self._owns_app_instrumentation = True
        self._restore_infrastructure_exclusions = self._install_infrastructure_exclusions()

    def _install_infrastructure_exclusions(self) -> typing.Callable[[], None]:
        app = self.bootstrap_config.app
        build_stack = app.build_middleware_stack
        excluded_paths = self._build_infrastructure_excluded_paths()
        owned_wrappers = weakref.WeakSet[ExcludeInfrastructureTelemetry]()

        def wrap(stack: "ASGIApp | None") -> None:
            # FastAPIInstrumentor places its OTel middleware inside an outer error handler.
            if isinstance(stack, ServerErrorMiddleware) and isinstance(stack.app, OpenTelemetryMiddleware):
                wrapper = ExcludeInfrastructureTelemetry(stack.app, excluded_paths)
                owned_wrappers.add(wrapper)
                stack.app = wrapper

        def build_middleware_stack() -> "ASGIApp":
            stack = build_stack()
            wrap(stack)
            return stack

        def restore() -> None:
            if app.build_middleware_stack is build_middleware_stack:
                vars(app)["build_middleware_stack"] = build_stack
            stack = app.middleware_stack
            if (
                isinstance(stack, ServerErrorMiddleware)
                and isinstance(stack.app, ExcludeInfrastructureTelemetry)
                and stack.app in owned_wrappers
            ):
                stack.app = stack.app.app

        vars(app)["build_middleware_stack"] = build_middleware_stack
        wrap(app.middleware_stack)
        return restore

    def _teardown_owned_resources(self) -> None:
        with collect_teardown_errors() as teardown_errors:
            if self._restore_infrastructure_exclusions is not None:
                with teardown_errors.capture("FastAPI infrastructure exclusions"):
                    self._restore_infrastructure_exclusions()
                self._restore_infrastructure_exclusions = None
            if self._owns_app_instrumentation:
                self._owns_app_instrumentation = False
                with teardown_errors.capture("FastAPIInstrumentor"):
                    FastAPIInstrumentor.uninstrument_app(self.bootstrap_config.app)
            with teardown_errors.capture("OpenTelemetry"):
                super()._teardown_owned_resources()


@dataclasses.dataclass(kw_only=True)
class FastAPIPrometheusInstrument(PrometheusInstrument[FastAPIConfig]):
    missing_dependency_message = "prometheus_fastapi_instrumentator is not installed"

    @staticmethod
    def dependencies_installed() -> bool:
        return (
            import_checker.is_prometheus_client_installed
            and import_checker.is_prometheus_fastapi_instrumentator_installed
        )

    def bootstrap(self) -> None:
        config = self.bootstrap_config
        application = config.app
        if "endpoint" in config.prometheus_expose_additional_params:
            msg = "Use prometheus_metrics_path to configure the Prometheus endpoint"
            raise ConfigurationError(msg)
        instrumentator_params = dict(config.prometheus_instrumentator_additional_params)
        instrumentator_params["excluded_handlers"] = [
            *instrumentator_params.get("excluded_handlers", []),
            *self.infrastructure_excluded_patterns(),
        ]
        instrumentator = Instrumentator(**instrumentator_params)
        if config.is_prometheus_http_metrics_on(
            opentelemetry_records_http_metrics=FastAPIOpenTelemetryInstrument.is_recording_metrics(config)
        ):
            instrumentator.instrument(application, **config.prometheus_instrument_additional_params)
        instrumentator.expose(
            application,
            endpoint=config.prometheus_metrics_path,
            include_in_schema=config.prometheus_metrics_include_in_schema,
            **config.prometheus_expose_additional_params,
        )


@dataclasses.dataclass(kw_only=True, slots=True)
class FastAPISentryInstrument(SentryInstrument[FastAPIConfig]):
    def _build_init_params(self) -> dict[str, typing.Any]:
        init_params: typing.Final = super(FastAPISentryInstrument, self)._build_init_params()
        if self.bootstrap_config.is_sentry_lean_error_capture_on():
            disable_sentry_integrations(init_params, [StarletteIntegration, FastApiIntegration])
        return init_params

    def bootstrap(self) -> None:
        super(FastAPISentryInstrument, self).bootstrap()
        if not self.bootstrap_config.is_sentry_lean_error_capture_on():
            return
        warn_about_sentry_integrations_installed_earlier([StarletteIntegration, FastApiIntegration])
        self.bootstrap_config.app.add_middleware(StarletteSentryCaptureMiddleware)


@dataclasses.dataclass(kw_only=True)
class FastAPISwaggerInstrument(SwaggerInstrument[FastAPIConfig]):
    def bootstrap(self) -> None:
        config = self.bootstrap_config
        application = config.app
        if application.docs_url is not None and config.swagger_path != application.docs_url:
            warn_at_caller(f"swagger_path differs from docs_url, {application.docs_url} will be used for docs path")
        if config.swagger_offline_docs:
            enable_offline_docs(application, static_path=config.swagger_static_path)


class FastAPIBootstrapper(BaseBootstrapper["fastapi.FastAPI", FastAPIConfig]):
    instruments_types: typing.ClassVar = [
        FastAPICorsInstrument,
        FastAPIOpenTelemetryInstrument,
        PyroscopeInstrument,
        FastAPISentryInstrument,
        FastAPIHealthChecksInstrument,
        FastAPILoggingInstrument,
        FastAPIPrometheusInstrument,
        FastAPISwaggerInstrument,
    ]
    not_ready_message = "fastapi is not installed"

    @contextlib.asynccontextmanager
    async def lifespan_manager(self, _: "fastapi.FastAPI") -> AsyncGenerator[dict[str, typing.Any]]:
        with self._teardown_after_lifecycle():
            yield {}

    def __init__(self, bootstrap_config: FastAPIConfig) -> None:
        super().__init__(bootstrap_config)
        application = self.bootstrap_config.app
        self._attach_teardown_once(application, lambda: self._wrap_lifespan(application))

    def _wrap_lifespan(self, application: "fastapi.FastAPI") -> None:
        user_lifespan = application.router.lifespan_context

        @contextlib.asynccontextmanager
        async def merged_lifespan(app: "fastapi.FastAPI") -> AsyncGenerator[Mapping[str, typing.Any]]:
            async with self.lifespan_manager(app) as bootstrap_state, user_lifespan(app) as user_state:
                yield {**bootstrap_state, **(user_state or {})}

        application.router.lifespan_context = merged_lifespan

    def is_ready(self) -> bool:
        return import_checker.is_fastapi_installed

    def _prepare_application(self) -> "fastapi.FastAPI":
        return self.bootstrap_config.app
