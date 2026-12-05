# Configuration

## Service name and version

`service_name` and `service_version` default to `None` since 2.0. Left unset:

- OpenTelemetry leaves `service.name` and `service.version` out of the resource, so the SDK takes them from `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES`. With neither set, `service.name` is `unknown_service`.
- Sentry gets no `release` from lite-bootstrap, and sentry-sdk picks one itself, from `SENTRY_RELEASE`, the git revision or CI variables. A `service_version` you set is passed as `release` and wins over all of those.
- Everything else that needs a string uses `"micro-service"` and `"1.0.0"`, as before 2.0: the title and version of an app FastAPI builds for you, Litestar's OpenAPI title and version, Litestar's Prometheus `app_name` label, the health-check body, and Pyroscope's application name when `opentelemetry_service_name` is unset too.

## Debug mode

`service_debug` defaults to `False`. Debug mode puts tracebacks in error responses, so keep it off in production.

- FastAPI: when lite-bootstrap builds the app because no `application` was passed, it sets the app's `debug` to `service_debug`. An app you pass in keeps its own `debug`.
- Litestar: the app runs in debug mode when `service_debug=True` or `AppConfig(debug=True)`. Either one turns it on, and neither turns the other off.
- FastStream, FastMCP and the free bootstrapper don't use it.

## Sentry

Sentry integration uses `sentry_sdk` package under the hood.

To bootstrap Sentry, you must provide at least:

- `sentry_dsn` - tells sentry-sdk where to send the events.

`service_version`, when set, is passed as `release`; see [Service name and version](#service-name-and-version).

Additional parameters can also be supplied through the settings object:

- `sentry_traces_sample_rate` - in the range of 0.0 to 1.0, the percentage chance a given transaction will be sent 
- `sentry_sample_rate` - in the range of 0.0 to 1.0, the sample rate for error events
- `sentry_max_breadcrumbs` - the total amount of breadcrumbs
- `sentry_max_value_length` - the maximum length of each string value before sentry-sdk truncates it
- `sentry_attach_stacktrace` - if True, stack traces are automatically attached to all messages logged
- `sentry_auto_session_tracking` - whether every request opens and closes a Sentry release-health `Session` (default: `False`), measured at ~7.7 µs per request. Set it to `True` if you use Sentry release health: crash-free session and user rates need it.
- `sentry_integrations` - list of integrations to enable
- `sentry_logging_breadcrumb_level` - the minimum standard-library log level recorded as a breadcrumb (default: `logging.WARNING`). See below for how it reaches `LoggingIntegration`.
- `sentry_tags` - key/value string pairs that are both indexed and searchable
- `sentry_additional_params` - additional params, which will be passed to `sentry_sdk.init`, overriding any of the above that map to the same keyword
- `sentry_default_integrations` - whether to use sentry's default integrations (default: `True`)
- `sentry_auto_enabling_integrations` - whether sentry-sdk enables an integration for every installed package it knows, such as SQLAlchemy, asyncpg, redis and httpx (default: `None`, meaning off while Sentry tracing is off). See [Sentry auto-enabling integrations](#sentry-auto-enabling-integrations).
- `sentry_before_send` - optional callback chained after the built-in structlog enricher, passed to `sentry_sdk.init(before_send=...)`
- `sentry_lean_error_capture` - Litestar, FastAPI and FastMCP: report request errors without sentry-sdk's framework integration (default: `None`, meaning on while Sentry tracing is off). See [Litestar](../integrations/litestar.md#sentry), [FastAPI](../integrations/fastapi.md#sentry) and [FastMCP](../integrations/fastmcp.md#sentry).

Read more about sentry_sdk params [here](https://docs.sentry.io/platforms/python/configuration/options/).

Before 2.0, Sentry was the second most expensive instrument in the stack, and its cost came almost
entirely from sentry-sdk's framework integration. Since 2.0, lite-bootstrap replaces that integration on
Litestar, FastAPI and FastMCP while Sentry tracing is off; see [Performance](performance.md).

### Sentry shutdown

Teardown closes the client initialized by the instrument with a two-second flush
timeout. A replacement global client stays untouched. If closing raises, teardown
still clears the owned global binding and propagates the error.

With the SDK's optional `AsyncHttpTransport`, save the initialized client and await
`client.close_async(timeout=2)` before lite-bootstrap's teardown runs. Synchronous
teardown cannot await the async transport's flush and connection-pool cleanup. Use
the default synchronous transport for shutdown managed entirely by lite-bootstrap.

### Sentry logging integration

lite-bootstrap supports sentry-sdk 2.70 and later 2.x and 3.x releases. Unless
`sentry_integrations` already contains a `LoggingIntegration`, lite-bootstrap appends one:

- SDK 2.x: `LoggingIntegration(level=sentry_logging_breadcrumb_level, sentry_logs_level=None)`
- SDK 3.x: `LoggingIntegration(breadcrumb_level=sentry_logging_breadcrumb_level, event_level=logging.ERROR, level=None)`

Both configurations capture `ERROR` records as events, record breadcrumbs at or above the configured
level, and keep Sentry Logs disabled. To opt in on 3.x, supply a logging integration with a Logs
threshold through `level`. On 2.x, the `sentry_logs_level` threshold also avoids formatting records
that the SDK would otherwise discard ([getsentry/sentry-python#7402](https://github.com/getsentry/sentry-python/issues/7402)).

When upgrading to 3.x, review `sentry_additional_params`. SDK 3.0 rejects removed options including
`enable_logs`, `enable_metrics`, `enable_tracing`, `stream_gen_ai_spans`, `trace_ignore_status_codes`,
`event_scrubber`, and `send_default_pii`. Set request data collection through `data_collection` and
configure log capture on the logging integration. `trace_lifecycle` remains available in 3.0. See the [Sentry 3.x migration guide](https://docs.sentry.io/platforms/python/migration/2.x-to-3.x/).

Breadcrumbs start at `WARNING`, so an `INFO` record skips the breadcrumb handler. Recording it would
cost about 6 µs per record. Set `sentry_logging_breadcrumb_level=logging.INFO` to get `INFO` records
back as breadcrumbs on error events, or `None` to drop log breadcrumbs altogether. Both are measured
on the [performance page](performance.md#where-the-time-goes).

Two ways to opt out of the appended integration: supply your own `LoggingIntegration` in
`sentry_integrations`, which lite-bootstrap leaves untouched, or set
`sentry_default_integrations=False`, which suppresses it along with every other default integration.
Under either, `sentry_logging_breadcrumb_level` is ignored and lite-bootstrap warns.

Built-in redaction and `skip_sentry` apply to issue events and breadcrumbs, not opt-in
Sentry Logs. A custom `LoggingIntegration` can send raw JSON and suppressed records
through Logs. Keep Logs disabled or handle redaction and suppression in
`sentry_additional_params["before_send_log"]`, which is passed unchanged. See the
[Sentry Logs contract](../migration/to-2.x.md#opt-in-sentry-logs).

### Sentry auto-enabling integrations

sentry-sdk enables an integration for every installed package it has one for: the web frameworks,
SQLAlchemy, asyncpg, redis, httpx, aiohttp, MCP and others. lite-bootstrap passes
`auto_enabling_integrations` to `sentry_sdk.init`, and `sentry_auto_enabling_integrations` picks it:

- `None`, the default: off while Sentry tracing is off, on while it is on. On Litestar, FastAPI and
  FastMCP it follows [`sentry_lean_error_capture`](#sentry) instead: off with lean capture, on when
  sentry-sdk's framework integration reports request errors, because that integration is
  auto-enabling too.
- `True` or `False`: that value always. An `auto_enabling_integrations` in `sentry_additional_params`
  still wins over both.

With tracing off, those integrations still open a span and record a breadcrumb for every SQL
statement, Redis command or outgoing HTTP request. `SqlalchemyIntegration` measured about 64 µs per
statement on sentry-sdk 2.70, and `RedisIntegration` +27.1 µs per FastStream publish on 2.73.0
([FastStream](https://github.com/modern-python/lite-bootstrap/blob/main/benchmarks/README.md#8d-faststream)). The default integrations stay:
dedupe, excepthook, threading, stdlib, atexit, modules, argv and lite-bootstrap's own
`LoggingIntegration`.

Off, error events lose what those integrations add: SQL, Redis and outgoing-HTTP breadcrumbs, and
anything else an auto-enabled integration attaches. To keep them, set
`sentry_auto_enabling_integrations=True`, or list just the integrations you want in
`sentry_integrations`, for example `[SqlalchemyIntegration()]`.

### Sentry data collection

lite-bootstrap passes an explicit `data_collection` to `sentry_sdk.init`, close to what
`send_default_pii=False` collected: no user identity, HTTP bodies, GraphQL documents, generative AI or
MCP inputs and outputs, database query data or queue message bodies. Request headers, cookies and URL
query parameters are sent with IP- and user-identifying keys filtered. Stack frame variables are sent
with secret-looking names (`password`, `token`, `key`, `session` and the rest of sentry-sdk's
denylist) replaced by `[Filtered]`. The dict is `sentry_instrument.DEFAULT_DATA_COLLECTION`.

To collect more, pass your own `data_collection` in `sentry_additional_params`. It replaces the
default as a whole, so keys you leave out take sentry-sdk's own defaults, which collect more. To
change one key, spread the default: `{**DEFAULT_DATA_COLLECTION, "user_info": True}`. Read more about
the option [here](https://docs.sentry.io/platforms/python/data-management/data-collected/).

`send_default_pii` has no effect while `data_collection` is set, because sentry-sdk lets
`data_collection` take precedence.


## Prometheus

Prometheus is the cheapest of the three non-logging instruments; see [Performance](performance.md).

On FastAPI, Litestar and FastMCP, Prometheus is on by default when its extra is installed,
serving metrics at `prometheus_metrics_path` (default: `/metrics`). Set the path to an empty
string to disable it. Without `prometheus_client`, the default path is a silent opt-out;
a custom path still emits a missing-dependency warning. Explicitly setting `/metrics`
is indistinguishable from leaving the default and is also silent.

FastStream is opt-in: its default path is empty because broker metrics require a
broker-specific middleware class that lite-bootstrap cannot choose automatically.
See [Prometheus FastStream](#prometheus-faststream).

Additional parameters:

- `prometheus_metrics_include_in_schema`.
- `prometheus_http_metrics_enabled` - FastAPI, Litestar and FastMCP only; see below.

### Prometheus HTTP metrics

On FastAPI, Litestar and FastMCP, the Prometheus instrument records every HTTP request, and so does
OpenTelemetry's HTTP instrumentation once `opentelemetry_metrics_endpoint` installs a
`MeterProvider`. Since 2.0 only one of them does. With `prometheus_http_metrics_enabled` left at
`None`, the Prometheus instrument leaves its HTTP middleware out whenever OpenTelemetry records HTTP
metrics: the endpoint is set, and the OpenTelemetry packages and the OTLP metric exporter for
`opentelemetry_exporter_protocol` are installed. The metrics route is still served, for your own
collectors and, on FastMCP, the tool-call metrics. Configuring both then costs 17 to 22 µs less per
request than it did in 1.x.

- `True` keeps the Prometheus HTTP metrics as well, for a service moving dashboards from one
  backend to the other.
- `False` leaves them out even without OpenTelemetry metrics.

### Prometheus Litestar

Prometheus's integration for Litestar requires `prometheus_client` package.

Additional parameters for Litestar integration:

- `prometheus_group_path` - defaults to `True` so the `path` metric label uses the route template (`/users/{id}`) instead of the raw URL, bounding metric cardinality. Set to `False` to record raw paths.
- `prometheus_additional_params` - passed to `litestar.plugins.prometheus.PrometheusConfig`.

### Prometheus FastStream

Prometheus's integration for FastStream requires `prometheus_client` package.

On FastStream `prometheus_metrics_path` defaults to an empty string since 2.0, so the metrics endpoint
is off until you set one. Once set, it serves `prometheus_client.REGISTRY`, the registry FastAPI,
Litestar and FastMCP serve too. That includes the default process and platform collectors and any
collector you register without naming a registry.

- `prometheus_middleware_cls` - the broker metrics middleware, e.g.
  `faststream.redis.prometheus.RedisPrometheusMiddleware`. It is constructed with the instrument's
  registry and added to every broker of the first broker's type. For an application with brokers of
  different types, pass a mapping from broker class to middleware class instead; see
  [multiple brokers](../integrations/faststream.md#multiple-brokers).
- `prometheus_collector_registry` - a `prometheus_client.CollectorRegistry` of your own, served and
  passed to the middleware in place of `prometheus_client.REGISTRY`.

### Prometheus FastAPI

Prometheus's integration for FastAPI uses `prometheus_fastapi_instrumentator` package.

Additional parameters for FastAPI integration:

- `prometheus_instrumentator_additional_params` - passed to `prometheus_fastapi_instrumentator.Instrumentator`
- `prometheus_instrument_additional_params` - passed to `method Instrumentator(...).instrument`
- `prometheus_expose_additional_params` - passed to `Instrumentator(...).expose`. Set the endpoint with `prometheus_metrics_path`.

### Prometheus FastMCP

Prometheus's integration for FastMCP uses the `prometheus_client` and `prometheus_fastapi_instrumentator`
packages, and serves `prometheus_client.REGISTRY` at `prometheus_metrics_path`.

Every ASGI application `application.http_app()` builds counts its requests in `http_requests_total`,
`http_request_duration_seconds` and the instrumentator's other default metrics, labelled by route
(`handler="/mcp"`); requests to unknown paths are grouped into `handler="none"`, and the metrics
route itself is not counted. Those HTTP metrics are left out while OpenTelemetry records its own
([Prometheus HTTP metrics](#prometheus-http-metrics)). Tool calls are counted in `fastmcp_tool_calls_total{tool, status}`, with
`status` either `success` or `error`, and timed in `fastmcp_tool_call_duration_seconds{tool}`.
Calls whose names do not resolve to an available tool are omitted from both tool metrics,
preventing arbitrary names from creating unbounded series. Registered, mounted and transformed
tools retain their client-visible names as labels, including when execution fails.
Hashed app-tool calls use `<hash>_<resolved tool name>` so aliases share one series.

Additional parameters for FastMCP integration:

- `prometheus_instrumentator_additional_params` - passed to `prometheus_fastapi_instrumentator.Instrumentator`;
  `excluded_handlers` defaults to the metrics route.
- `prometheus_instrument_additional_params` - passed to `method Instrumentator(...).instrument`.
- `fastmcp_prometheus_tool_metrics_enabled` - count and time tool calls (default: `True`).


## Opentelemetry

To bootstrap Opentelemetry, you must provide at least one of:

- `opentelemetry_endpoint`, for traces.
- `opentelemetry_metrics_endpoint`, for metrics.
- `opentelemetry_log_traces=True`, to log spans to stdout.

Additional parameters:

- `opentelemetry_service_name` - if provided, will be passed to the `Resource` instead of `service_name`.
- `opentelemetry_container_name` - will be passed to the `Resource`.
- `opentelemetry_endpoint` - will be passed to `OTLPSpanExporter` as endpoint. Under `opentelemetry_exporter_protocol="http"` this is a full URL (e.g. `http://collector:4318/v1/traces`).
- `opentelemetry_namespace` - will be passed to the `Resource`.
- `opentelemetry_exporter_protocol` - OTLP exporter transport: `"grpc"` (default, needs the `otl` extra) or `"http"` (needs the `otl-http` extra, no `grpcio` - installable on free-threaded Python).
- `opentelemetry_insecure` - whether the gRPC OTLP connection is insecure (default: `None`; gRPC only; for `http` the endpoint URL scheme carries security). Left `None`, the exporter decides: `OTEL_EXPORTER_OTLP_TRACES_INSECURE` or `OTEL_EXPORTER_OTLP_METRICS_INSECURE` first, then `OTEL_EXPORTER_OTLP_INSECURE`, then the endpoint's scheme, where only `http://` connects in plaintext. Since 2.0 a schemeless endpoint such as `collector:4317` uses TLS, so write `http://collector:4317` for a plaintext collector, or set the field to `True`, which a `unix://` socket needs too. An `https://` endpoint uses TLS whatever the field says. When the connection is plaintext and the endpoint points at a non-local host, a warning says telemetry is sent unencrypted.
- `opentelemetry_instrumentors` - a list of extra instrumentors.
- `opentelemetry_log_traces` - traces will be logged to stdout.
- `opentelemetry_sampler` - an `opentelemetry.sdk.trace.sampling.Sampler` deciding which traces are recorded. Unset, the SDK's own default applies: `parentbased_always_on`, which records every trace that is not the child of a non-recording remote parent, unless `OTEL_TRACES_SAMPLER` / `OTEL_TRACES_SAMPLER_ARG` say otherwise.
- `opentelemetry_generate_health_check_spans` - trace health-check requests. Defaults to `False`
  since 2.0, so a probe sends no trace, the same as the access log, which never records the
  health-check path. While it is `False`, OpenTelemetry's HTTP metrics also leave health-check
  requests out, because the instrumentation skips an excluded URL entirely. Set it to `True` to
  trace probes, for example to watch their latency.
- `opentelemetry_excluded_urls` - extra regexes for URLs excluded from tracing; the metrics path and (unless health-check spans are enabled) the health-check path are excluded automatically. Litestar searches them in the request path, FastAPI and FastMCP in the full URL. FastAPI and FastMCP raise `ConfigurationError` at config construction if an entry contains a comma because OpenTelemetry uses commas to separate patterns. Litestar accepts commas in config entries. The environment variable OpenTelemetry defines for the framework (`OTEL_PYTHON_LITESTAR_EXCLUDED_URLS`, `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS` or `OTEL_PYTHON_STARLETTE_EXCLUDED_URLS` for FastMCP), falling back to `OTEL_PYTHON_EXCLUDED_URLS`, adds to them.
- `opentelemetry_metrics_endpoint` - will be passed to `OTLPMetricExporter` as endpoint, and turns on the metrics signal. Its own field rather than a flag on `opentelemetry_endpoint`, so upgrading never starts exporting metrics you did not ask for. Under `opentelemetry_exporter_protocol="http"` this is a full URL (e.g. `http://collector:4318/v1/metrics`); `opentelemetry_exporter_protocol` and `opentelemetry_insecure` are shared with traces.

### Tracing without span processors

lite-bootstrap installs an SDK `TracerProvider` only when it adds a span processor:
Pyroscope span correlation, `opentelemetry_log_traces=True`, or a trace endpoint
with its exporter installed. Metrics-only configuration does not create an SDK
tracer provider. A trace endpoint with a missing exporter still warns, but uses
no-op tracing if no other span processor is configured.

Without span processors, framework and custom instrumentors receive a local
`NoOpTracerProvider` unless an external tracer provider is already installed.
An existing external provider is preserved and is never shut down by lite-bootstrap.
Install an external provider before bootstrap if it should record framework spans.
The no-op path leaves the global provider registration slot available, but installing
an external provider afterward does not replace the no-op provider already passed
to framework and custom instrumentors.

Code that previously added a span processor to `get_tracer_provider()` after a
metrics-only bootstrap must instead create and install its own SDK provider before
bootstrap. For metrics-only requests without external tracing, spans do not record
and JSON logs omit `tracing`; there are no `span_id` or `trace_id` values to inject.
Metrics collection is unchanged.

### Startup failure and recovery

A failed `bootstrap()` cleans up started instruments and cannot be retried on the
same bootstrapper. Cleanup does not undo every change to the application.

If startup fails after lite-bootstrap installs a global `TracerProvider` or
`MeterProvider`, restart the process before bootstrapping again. OpenTelemetry
allows each global provider to be set only once. Rollback shuts down the owned
provider but leaves it globally registered; a replacement bootstrapper cannot
replace it, so its configured exporters will not be used. For example, a custom
`opentelemetry_instrumentors` entry that raises during setup can leave tracing in
this state.

A failure before provider registration does not itself require a restart for
OpenTelemetry. Local no-op tracing leaves the global tracer slot untouched;
an existing external tracer provider is preserved. Any
retry still needs a new bootstrapper and, where applicable, a new application.
The same global-provider limitation applies after normal teardown.

### Metrics

Left unset, no `MeterProvider` is installed and the metrics signal stays off. Set it, and the
FastAPI, Litestar, FastStream and FastMCP instrumentations start recording their duration histograms
against it; until then they build those instruments against a no-op provider and the data goes
nowhere.

The export interval is the SDK's, 60 seconds, overridable with `OTEL_METRIC_EXPORT_INTERVAL`.

On FastAPI, Litestar and FastMCP, HTTP request metrics are recorded once. Since 2.0, when this
endpoint is set, the Prometheus instrument stops adding its HTTP middleware and OpenTelemetry's set
is the only one; see [Prometheus HTTP metrics](#prometheus-http-metrics). FastStream is the
exception: both of its broker middlewares are opt-in, so with both configured each message is
counted by both.

```python
config = FastAPIConfig(
    service_name="my-service",
    opentelemetry_endpoint="http://localhost:4317",
    opentelemetry_metrics_endpoint="http://localhost:4317",
)
```

Sampling is the cheapest way to cut what tracing costs: on a benchmark endpoint returning a constant,
`ParentBased(TraceIdRatioBased(0.01))` saved ~55 µs per request against the always-on default.
OpenTelemetry is the most expensive instrument in the stack; see [Performance](performance.md).

```python
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

config = FastAPIConfig(
    service_name="my-service",
    opentelemetry_endpoint="otl",
    opentelemetry_sampler=ParentBased(TraceIdRatioBased(0.01)),
)
```

For FastAPI, Litestar and FastMCP there is additionally:

- `opentelemetry_exclude_spans` - the ASGI events that get no span of their own. Defaults to
  `["receive", "send"]` since 2.0, so each request records only its server span. At 100% sampling
  the two event spans cost about 36 to 66 µs per request on FastAPI and Litestar, and about 98 µs
  per FastMCP tool call. Set it to `[]` to record them again, or to `["receive"]` or `["send"]` to
  keep one kind.

For FastStream there is additionally:

- `opentelemetry_middleware_cls` - the broker telemetry middleware, e.g.
  `faststream.redis.opentelemetry.RedisTelemetryMiddleware`, or a mapping from broker class to
  middleware class (see [multiple brokers](../integrations/faststream.md#multiple-brokers)). You must
  provide it to trace broker messages. Without it the rest of the configuration above still applies: the exporter is built, the
  health-check span is recorded when `opentelemetry_generate_health_check_spans` is True, and any
  `opentelemetry_instrumentors` are applied.

### Resource

The `Resource` is built with the SDK's `Resource.create`, so OpenTelemetry resource detectors work
with no lite-bootstrap setting. Name them, comma-separated, in `OTEL_EXPERIMENTAL_RESOURCE_DETECTORS`;
each name is an entry point in the `opentelemetry_resource_detector` group. The SDK registers
`process`, `os` and `host`; separately installed detector packages register their own names:

```bash
OTEL_EXPERIMENTAL_RESOURCE_DETECTORS=process,os
```

`OTEL_RESOURCE_ATTRIBUTES` is honoured as well.

The attributes lite-bootstrap sets (`service.name`, `service.namespace`, `service.version`,
`container.name`, and `deployment.environment.name` from `service_environment`) are merged last and override anything a detector or environment variable supplies.
`service_name` and `service_version` default to `None`, and an unset attribute is left out, so
`OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES` can supply it.


## Pyroscope

Pyroscope integration uses `pyroscope-io` package under the hood. Install it with the `pyroscope` extra, e.g. `lite-bootstrap[fastapi-all,pyroscope]`.

To bootstrap Pyroscope, you must provide at least:

- `pyroscope_endpoint` - the Pyroscope server address (e.g. `http://pyroscope:4040`).

Additional parameters:

- `pyroscope_sample_rate` - CPU profiling sample rate in Hz (default: `100`).
- `pyroscope_tags` - key/value string pairs attached to all profiles.
- `pyroscope_additional_params` - overrides the prepared arguments passed to `pyroscope.configure`.

When OpenTelemetry is also enabled, a `PyroscopeSpanProcessor` is automatically added to the tracer provider. It tags root spans with a `pyroscope.profile.id` attribute and sets Pyroscope thread tags so that traces and profiles can be linked in the Grafana UI.

`pyroscope-io` publishes no free-threaded wheels, so the `pyroscope` extra cannot install on
free-threaded CPython ([#171](https://github.com/modern-python/lite-bootstrap/issues/171)). Sentry's
continuous profiler is pure Python and runs there; enable it through `sentry_additional_params`:

```python
import sentry_sdk

config = FreeConfig(
    sentry_dsn="https://key@sentry.example.com/1",
    sentry_additional_params={"profile_session_sample_rate": 1.0, "profile_lifecycle": "manual"},
)
FreeBootstrapper(config).bootstrap()
sentry_sdk.profiler.start_profiler()
```

Read more about Sentry's profiling options [here](https://docs.sentry.io/platforms/python/profiling/).

## Structlog

Structlog is bootstrapped by default. To opt out, set `logging_enabled=False`.

Structlog and standard-library records go through one handler on the root logger, which writes each
record to stdout as one JSON line. A logger name structlog uses stays an ordinary stdlib logger: its
stdlib records come out as JSON too, and a handler you add to root sees structlog's records.

Configuring it costs almost nothing; the cost arrives per log record, and most of it is Sentry's.
See [Performance](performance.md).

Additional parameters:

- `logging_enabled` - whether to configure structlog (default: `True`).
- `logging_log_level` - the root logger level set at bootstrap (default: `logging.INFO`).
- `logging_extra_processors`
- `logging_unset_handlers` - logger names whose handlers are cleared at bootstrap. These removals are permanent.
- `logging_record_filters` - standard-library `logging.Filter` instances to attach to named loggers (see below).
- `logging_time_stamper` - a `structlog.processors.TimeStamper` instance controlling timestamp format (default: `TimeStamper(fmt="iso")`). Pass a custom instance to change the format or enable UTC:

```python
import structlog
from lite_bootstrap import FastAPIConfig

config = FastAPIConfig(
    logging_time_stamper=structlog.processors.TimeStamper(fmt="%Y-%m-%d %H:%M:%S", utc=True),
)
```

Teardown removes and closes the root handler installed by lite-bootstrap and restores the root
logger level from before bootstrap. Other root handlers stay attached.

### Filtering standard-library log records

`logging_record_filters` attaches `logging.Filter` instances to loggers by name. A filter sees every
record its logger emits, before any handler renders it, and may rewrite the record or return `False`
to drop it. This lets you demote a third-party error you already handle:

```python
import logging

from lite_bootstrap import FreeBootstrapper, FreeConfig


class ExpectedFailureFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.ERROR and "expected failure" in record.getMessage():
            record.levelno = logging.WARNING
            record.levelname = "WARNING"
        return True


bootstrapper = FreeBootstrapper(
    bootstrap_config=FreeConfig(
        logging_record_filters={"some_library.worker": (ExpectedFailureFilter(),)},
    ),
)
```

- **Set both `levelno` and `levelname`** when changing a level: handlers read them independently.
- **The logger name is exact.** A filter on `some_library` never sees `some_library.worker`, and
  `""` is the root logger, matching only records logged through root itself. That is standard
  `logging` behaviour: a logger consults its own filters, then its ancestors' *handlers*.
- **Teardown removes only what it attached**, leaving filters your application put on the same
  logger in place.

### Structlog Litestar

When using Litestar, the `StructlogPlugin` is automatically registered, which enables `request.logger` inside route handlers:

```python
from litestar import Litestar, Request, get
from lite_bootstrap import LitestarConfig, LitestarBootstrapper


@get("/")
async def handler(request: Request) -> dict[str, str]:
    request.logger.info("handling request")
    return {"status": "ok"}
```

Additional parameters for Litestar's access-log middleware:

- `logging_access_log_enabled` - turn on request/response access logging (default: `False`).
- `litestar_logging_middleware_config` - a caller-supplied `LoggingMiddlewareConfig` that replaces the built-in defaults wholesale. It is ignored, with a warning, unless `logging_access_log_enabled` is `True`.

See [the Litestar integration guide](../integrations/litestar.md#logging) for what gets logged and why access logging defaults to off.

### Structlog FastAPI

FastAPI ships no access log of its own, so lite-bootstrap provides one. It is **off by default**:

- `logging_access_log_enabled` - turn on the structured access log (default: `False`).

See [the FastAPI integration guide](../integrations/fastapi.md#logging) for what gets logged and why
it defaults to off.

### Structlog FastMCP

The per-MCP-message access log is **off by default**:

- `logging_access_log_enabled` - turn on the access log (default: `False`).

See [the FastMCP integration guide](../integrations/fastmcp.md#logging) for what gets logged.

### Structlog FastStream

When using FastStream, the structlog logger is automatically injected into the broker so that all broker
service messages (e.g. "Received", "Processed") are routed through structlog.

The broker log level is controlled independently from the application log level:

- `faststream_log_level` - log level for FastStream broker service messages (default: `logging.WARNING`).

This allows you to suppress broker noise while keeping your application logs at a lower level:

```python
import logging
from lite_bootstrap import FastStreamConfig

config = FastStreamConfig(
    logging_log_level=logging.INFO,  # your application logs
    faststream_log_level=logging.WARNING,  # broker "Received"/"Processed" messages (default)
)
```

## CORS

To bootstrap CORS headers, you must provide `cors_allowed_origins` or `cors_allowed_origin_regex`.

Additional params:

- `cors_allowed_methods` defaults to `["*"]`, allowing all standard HTTP methods.
- `cors_allowed_headers` defaults to `[]`, allowing only the framework’s built-in CORS headers.
- `cors_exposed_headers`
- `cors_allowed_credentials`
- `cors_max_age`

## Swagger

To bootstrap swagger, you have the following parameters:

- `swagger_static_path` - path for offline docs static
- `swagger_path`
- `swagger_offline_docs` - option to turn on offline docs.
- `swagger_additional_params` - Litestar only: extra keyword arguments for `litestar.openapi.OpenAPIConfig`. It cannot repeat `path`, `title`, `version`, `description` or `render_plugins`, which lite-bootstrap already passes.

When lite-bootstrap creates the FastAPI application, set its docs URL with `swagger_path`.

Swagger is on by default at `swagger_path` (default: `/docs`). For Litestar, set `swagger_path` to an empty string to disable it.

## Health checks

Health checks are on by default; set `health_checks_enabled=False` to disable them.

Additional params:

- `health_checks_path`
- `health_checks_include_in_schema`
- `health_checks_probes`: named async callables, each returning `bool`, that the route runs on every request

The health check route on Litestar, FastAPI, FastMCP and FastStream runs every probe concurrently. On FastStream the probes run alongside the broker pings. The route returns 200 with `health_status: true` when everything passes. If any probe returns `False` or raises, the route returns 503 Service Unavailable with the same JSON body and `health_status: false`. Each failed probe logs one warning with its name; the response body does not say which probe failed.

```python
import functools

import sqlalchemy

from lite_bootstrap import LitestarConfig


async def database_probe() -> bool:
    async with engine.connect() as connection:
        await connection.execute(sqlalchemy.text("SELECT 1"))
    return True


config = LitestarConfig(
    health_checks_probes={
        "database": database_probe,
        "outbox-broker": functools.partial(outbox_broker.ping, timeout=5),
    },
)
```

lite-bootstrap puts no timeout on probes, so a probe that hangs makes the route hang too. Give each probe its own timeout, as `functools.partial(broker.ping, timeout=5)` does.

Be careful with probes on dependencies outside the service, such as a database, when the route also serves a Kubernetes liveness probe. During the database outage every pod fails its liveness check and gets restarted, and the restarts add load once the database comes back. Readiness probes are the usual place for dependency checks.

## Skipped instruments

When a bootstrapper is constructed, each registered instrument is checked twice:

1. `is_configured(config)` (classmethod, runs before instantiation) returns False if the user's config indicates this instrument shouldn't run (e.g. `sentry_dsn` empty, `logging_enabled=False`, `pyroscope_endpoint` empty). When False, the instrument is silently skipped and recorded in `bootstrapper.skipped_instruments: list[tuple[type, str]]`. Each entry is the instrument class plus its `not_configured_reason`.

2. `dependencies_installed()` runs only if `is_configured()` returned True. If the instrument's optional package is missing, an `InstrumentDependencyMissingWarning` is emitted, since a configured instrument with a missing dependency is usually a deployment mistake.

After the loop, the bootstrapper emits one INFO-level summary log listing configured + skipped instruments. Default Python logging suppresses INFO; opt in via `logging.basicConfig(level=logging.INFO)`.

Filter the dep-missing warning the same way as any `UserWarning`:

```python
import warnings
from lite_bootstrap import InstrumentDependencyMissingWarning

warnings.filterwarnings("ignore", category=InstrumentDependencyMissingWarning)
```

To inspect skipped instruments programmatically:

```python
bootstrapper = FastAPIBootstrapper(bootstrap_config=config)
for cls, reason in bootstrapper.skipped_instruments:
    print(f"{cls.__name__}: {reason}")
```

To get a human-readable view of the same information at any later point (e.g. for debugging from a REPL or a health endpoint), call `bootstrapper.build_summary()`. It returns the multi-line string that the INFO summary log emits, which helps when log levels are filtered or when you want to render the bootstrapper state inline.
