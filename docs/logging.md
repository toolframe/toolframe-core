# Service logging

The foreground service reads `[logging]` from the application’s `toolframe.toml`
at startup. With the defaults, it writes warnings and errors to stderr.
The startup summary and Ctrl+C status messages go to stdout. Log settings take
effect on the next start of `toolframe` or `toolframe serve`.

To keep the terminal quiet while recording detailed events to a file:

```toml
[logging]
level = "WARNING"
http_access = false
worker_output = false

[logging.stdio]
enabled = true
format = "text"

[logging.file]
enabled = true
level = "DEBUG"
format = "jsonl"
path = ".toolframe/logs/toolframe.log"
rotation = "size_or_daily"
max_bytes = 10485760
max_archives = 10
retention_days = 7
```

Each environment variable overrides its matching field for that process. An
output with no explicit level inherits `logging.level`. To enable terminal
debugging for one run, including when the file disables the terminal:

```sh
TOOLFRAME_LOGGING_STDIO_ENABLED=true TOOLFRAME_LOGGING_STDIO_LEVEL=DEBUG toolframe serve
```

| TOML field under `logging` | Environment variable | Default |
| --- | --- | --- |
| `level` | `TOOLFRAME_LOGGING_LEVEL` | `WARNING` |
| `http_access` | `TOOLFRAME_LOGGING_HTTP_ACCESS` | `false` |
| `worker_output` | `TOOLFRAME_LOGGING_WORKER_OUTPUT` | `false` |
| `stdio.enabled` | `TOOLFRAME_LOGGING_STDIO_ENABLED` | `true` |
| `stdio.level` | `TOOLFRAME_LOGGING_STDIO_LEVEL` | Inherit `level` |
| `stdio.format` | `TOOLFRAME_LOGGING_STDIO_FORMAT` | `text` |
| `file.enabled` | `TOOLFRAME_LOGGING_FILE_ENABLED` | `false` |
| `file.level` | `TOOLFRAME_LOGGING_FILE_LEVEL` | Inherit `level` |
| `file.format` | `TOOLFRAME_LOGGING_FILE_FORMAT` | `jsonl` |
| `file.path` | `TOOLFRAME_LOGGING_FILE_PATH` | `.toolframe/logs/toolframe.log`, relative to the application home |
| `file.rotation` | `TOOLFRAME_LOGGING_FILE_ROTATION` | `size_or_daily` |
| `file.max_bytes` | `TOOLFRAME_LOGGING_FILE_MAX_BYTES` | `10485760` (10 MiB) |
| `file.max_archives` | `TOOLFRAME_LOGGING_FILE_MAX_ARCHIVES` | `10` |
| `file.retention_days` | `TOOLFRAME_LOGGING_FILE_RETENTION_DAYS` | `7` |

## Records

Levels are `DEBUG`, `INFO`, `WARNING`, `ERROR` and `CRITICAL`. Both outputs
accept `text` and `jsonl`. Each JSON line includes a UTC timestamp, level, logger,
message and attributes, with trace and span IDs when available. Terminal text
supports color on a TTY and respects `NO_COLOR`.

Core and Uvicorn report service events. At `DEBUG`, startup records include
the application ID, home, configuration path and listen address. Enable
`http_access` and select `INFO` or `DEBUG` on the desired output to include HTTP
requests. Access log paths omit the query string. Records pass through Core’s
redaction of known credentials before reaching either output. Application code
should keep sensitive business data out of log messages.

Managed workers forward SDK log records, including `context.log`, with their
plugin ID and generation. Core keeps their original message, UTC timestamp,
call-site attributes and trace context. With a worker SDK that supports local
log forwarding, selecting `DEBUG` on either enabled output also enables local
worker DEBUG records. Older worker environments can forward their existing
INFO and higher context records.

Set `worker_output = true` to include other worker stderr and redirected
stdout lines as INFO. The worker's JSON-RPC channel is separate. Forwarding
accepts records up to 1 MiB. Longer lines contribute their final 4096 bytes
when raw output is enabled. `toolframe plugin logs ID` continues to show the worker's last 200
lines, each with up to 4096 bytes, independently of the output settings.

OpenTelemetry export uses its own threshold, `TOOLFRAME_LOGS_LEVEL`.
See [structured log export](tracing.md#export-structured-logs) for that setup.

## Rotation and recovery

Choose `size`, `daily` or `size_or_daily`. Byte limits count UTF-8 output and the
newline. Core starts a new file before writing a record that would take a
nonempty file over the limit. One large record stays intact. Daily rotation
uses UTC and also checks the last write time on restart.

Rotation enforces both archive limits. The age of an archive starts at its last
write. Core checks for expired archives at startup, on rotation and hourly
while idle. Files that expire while the service is stopped are removed on its
next start with file output enabled. Set either retention limit to `0` to
disable that limit. Cleanup matches the service's archive names for this log path.

One running service owns each log path. If the file cannot be opened at
startup, the CLI reports the path and exits with a nonzero status. A write
failure during service emits one stderr diagnostic and retries after 60
seconds. Other outputs and the service continue operating. File recording
resumes with the next event after recovery.
