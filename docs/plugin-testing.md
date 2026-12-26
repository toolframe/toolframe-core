# Testing a plugin

Run `toolframe test` in a trusted plugin project to check installation, contracts
and readiness in a disposable application. No initialized app or running server
is required. The default run skips pytest discovery and business calls.

Use a Core build that lists `test` in its help. The default adapter requires
`toolframe-testkit[pytest]==0.3.0`. If that version is unavailable on PyPI, put
its wheel in a local directory and pass `--find-links` to the command.

```sh
toolframe test --find-links ../wheels --json
```

Testkit starts a private home on a loopback port, installs the local project
and verifies the active candidate. It can supply `toolframe-sql-sqlite==0.4.2`
for plugins that need the standard SQL service. Plugins that need custom
providers or application configuration may require another adapter. Each run
removes its temporary app and adapter environment and retains redacted logs in
a unique directory under `build/toolframe-testkit/`.

## Select a test

Save this example as `tests/test_records.py` in the current project.

```python
def test_ready(toolframe_application):
    assert toolframe_application.status()["ready"]
```

```sh
toolframe test . --pytest tests/test_records.py::test_ready --find-links ../wheels --json
```

The fixture supplies the same running application that passed the installation
checks. To test behavior, use the plugin's public contract and synthetic data
in that application. A readiness check alone cannot demonstrate a business
outcome or data retention after an upgrade.

## Command options

```text
toolframe test [SOURCE] [--adapter SPEC] [--pytest SELECTOR] [--timeout SECONDS]
               [--find-links DIR]... [--output-directory DIR] [--json]
```

| Argument | Behavior |
| --- | --- |
| `SOURCE` | Local plugin directory or wheel. Defaults to the current directory. |
| `--pytest` | One existing file, directory or node ID, relative to the caller's working directory even when testing a wheel. Pytest flags and argument files are rejected. |
| `--find-links` | Add a local wheel directory for the adapter and plugin dependencies. Repeat for more directories. `TOOLFRAME_WHEELHOUSE` or the native launcher's `--wheelhouse` adds another directory. |
| `--output-directory` | Parent directory for per-run logs, relative to the working directory. Use an ignored build path outside application state. |
| `--timeout` | Positive finite seconds, default 120. Adapter installation and the test run each have this budget. |
| `--adapter` | Select a trusted package name, exact `NAME==VERSION` or local `.whl` file. |
| `--json` | Print one validated result object on stdout. Without this flag, Core prints a summary and any log path to stdout on success or stderr on failure. |

The native launcher prepares Core first. [Runtime setup](runtime.md) describes
uv selection and launcher options. The Python entry point `toolframe-core test`
uses `TOOLFRAME_UV` or uv on PATH. Core installs only the chosen adapter and its
dependencies into a fresh environment for this command. Ordinary Core
installation, help, `init` and `serve` do not install a test adapter.

Testkit applies the run budget to application setup, checks and any selected
pytest run. Core allows an additional ten seconds for Testkit to clean up
before interrupting an unresponsive adapter. On Ctrl-C, Core first asks the
adapter to stop. It allows up to ten seconds for Testkit or one second for a
replacement to return a final report, then stops remaining processes in its
process group. Forced cleanup can add time beyond the test budget.

Core ignores `--home` for this command. It gives the installer and adapter a
temporary home and working directory, a separate uv cache and a restricted
environment. Application credentials, database settings and pytest options
are excluded. Testkit disables automatic pytest plugin loading. Use only
trusted packages, plugins, tests and wheel directories. They execute with
your OS permissions and can access external systems.

## Adapter protocol v1

An independent adapter needs no Core or Testkit dependency. Provide a
`toolframe-test-adapter` console script in the selected distribution. Core
checks who owns the entry point, then runs the installed script directly
with no arguments. It never searches PATH for the script or retries with
a different adapter.

Read a single UTF-8 JSON object from stdin. All fields are required. Use the
supplied paths because the process works in a private temporary directory.

| Request field | Value |
| --- | --- |
| `schema_version` | Integer `1`. |
| `source`, `cwd` | Absolute plugin path and original working directory. |
| `core_command` | Nonempty argv array starting with an absolute executable path. Append Core arguments without a shell. Preserve the virtual environment's Python symlink. |
| `find_links` | Array of absolute local wheel directories. |
| `output_directory` | Absolute parent directory. Create a unique subdirectory per run and retain only redacted diagnostics. |
| `timeout` | Positive number of seconds for the run. |
| `pytest` | Caller-supplied selector string or `null`. |
| `uv` | Absolute executable path or `null`. Core supplies the executable it used. |

Own the lifetime of any application and descendants, including processes
started in separate sessions. Handle interruption, clean up private state and
write exactly one UTF-8 JSON object to stdout. Keep stdout within 64 KiB.
Core discards raw installer output and adapter stderr. Never put credentials,
tracebacks, pytest output or unredacted logs in the report.

```json
{
  "schema_version": 1,
  "status": "passed",
  "exit_code": 0,
  "summary": "Installation, contract and readiness checks passed.",
  "log_directory": null,
  "plugin_id": "greeting",
  "checks": ["installation", "contract", "readiness"]
}
```

Include all five fields through `log_directory`. Core also accepts a
`plugin_id` string and a `checks` array of strings. Use nonempty, printable
single-line text up to 512 characters for the summary, plugin ID and each
check. Supply an absolute log directory path of up to 4096 printable
characters or `null`. Core discards other fields.

Core rejects the whole report if any of these strings contains a recognizable
credential assignment, including a passphrase or an `Authorization` header
in repeatedly escaped JSON. Messages that only mention a field name, such
as `Password checks passed`, are safe.
Adapters must still remove private values before writing reports and logs.
A malformed report, inconsistent status or mismatched process exit yields
an error.

| Status | Integer exit code | Meaning |
| --- | ---: | --- |
| `passed` | 0 | All requested checks passed. |
| `failed` | 1 | A test assertion failed. |
| `error` | 2 | Invalid input, preparation or startup failure, no tests collected, or an adapter protocol error. |
| `timeout` | 124 | The deadline expired. |
| `interrupted` | 130 | The run was interrupted. |

Return the same code from the adapter process. An external timeout or Ctrl-C
takes precedence over a late result. Core keeps the valid log path if available.
If an interruption or timeout leaves no adapter logs, Core writes a status-only
diagnostic when the output directory is writable. Core returns `null` if that
diagnostic path fails the same safety checks.
