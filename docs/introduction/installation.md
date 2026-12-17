# Installation

## Choose suitable extras

You can choose required framework and instruments using this table:

| Instrument    | Litestar           | Faststream           | FastAPI           | FastMCP             | Free Bootstrapper, without framework |
|---------------|--------------------|----------------------|-------------------|---------------------|--------------------------------------|
| sentry        | `litestar-sentry`  | `faststream-sentry`  | `fastapi-sentry`  | `sentry` (compose)  | `sentry`                             |
| prometheus    | `litestar-metrics` | `faststream-metrics` | `fastapi-metrics` | `fastmcp-metrics`   | not used                             |
| opentelemetry | `litestar-otl`     | `faststream-otl`     | `fastapi-otl`     | `fastmcp-otl`       | `otl`                                |
| pyroscope     | `pyroscope`        | `pyroscope`          | `pyroscope`       | `pyroscope`         | `pyroscope`                          |
| structlog     | `litestar-logging` | `faststream-logging` | `fastapi-logging` | `logging` (compose) | `logging`                            |
| cors          | no extra           | not used             | no extra          | not used            | not used                             |
| swagger       | no extra           | not used             | no extra          | not used            | not used                             |
| health-checks | no extra           | no extra             | no extra          | no extra            | not used                             |
| all           | `litestar-all`     | `faststream-all`     | `fastapi-all`     | `fastmcp-all`       | `free-all`                           |

* not used - means that the instrument is not implemented in the integration.
* no extra - means that the instrument requires no additional dependencies.

## Install `lite-bootstrap` using your favorite tool with chosen extras

For example, if you want to bootstrap litestar with structlog and opentelemetry instruments:

=== "uv"

      ```bash
      uv add "lite-bootstrap[litestar-logging,litestar-otl]"
      ```

=== "pip"

      ```bash
      pip install "lite-bootstrap[litestar-logging,litestar-otl]"
      ```

=== "poetry"

      ```bash
      poetry add "lite-bootstrap[litestar-logging,litestar-otl]"
      ```

## JSON logging

Logging uses the standard-library JSON serializer. The `orjson` extra is an empty compatibility
alias in 2.1 and will be removed in the next major release. Remove it from your extras and regenerate
your lockfile. If you added a direct `orjson` pin solely for lite-bootstrap, remove that pin too.
