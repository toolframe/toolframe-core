"""One operator surface over the same persistent management operations."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import httpx
import uvicorn
from toolframe_sdk import PluginError

from . import __version__
from .config import Application, ConfigFile, management_token
from .diagnostic_actions import annotate_operation, annotate_status, explain, hints
from .network import bind_host, client_host, http_url

_SOURCE_PREFIXES = ("git+", "pypi:", "https://", "path:", "wheel:")
_PENDING_OPERATION_STATES = ("queued", "running", "cancelling")


def _add_json_option(command):
    # Every parser owns the option so it works before or after any subcommand.
    # Suppressed defaults keep a value supplied by a parent parser intact.
    command.add_argument(
        "--json", dest="json", action="store_true", default=argparse.SUPPRESS
    )


def _add_no_wait(command):
    command.add_argument("--no-wait", action="store_true")


def _add_expected_revision(command):
    command.add_argument("--expected-revision")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown options and their values.
        from .redaction import redact

        if "--key" in message or "--token" in message:
            super().error(
                "Credential arguments are not supported. Set TOOLFRAME_MCP_KEY for MCP."
            )
        key = os.environ.get("TOOLFRAME_MCP_KEY")
        super().error(redact(message, {key} if key else set()))


def _add_mcp_commands(commands):
    def add(parent, name, action=None, **kwargs):
        command = parent.add_parser(name, **kwargs)
        _add_json_option(command)
        command.add_argument("--home", type=Path, default=argparse.SUPPRESS)
        command.add_argument(
            "--timeout",
            type=float,
            default=argparse.SUPPRESS,
            help="Request deadline in seconds",
        )
        if action:
            command.set_defaults(action=action)
        return command

    mcp = add(commands, "mcp", help="Query the running application's MCP endpoint")
    mcp.set_defaults(timeout=30)
    actions = mcp.add_subparsers(required=True)
    add(actions, "list", "list", help="List visible tools")
    add(actions, "describe", "describe").add_argument("name", metavar="NAME")
    call = add(actions, "call", "call")
    call.add_argument("name", metavar="NAME")
    call.add_argument(
        "--stdin", action="store_true", required=True, help="Read one JSON object"
    )

    resources = add(actions, "resource", help="List or read resources").add_subparsers(
        required=True
    )
    add(resources, "list", "resources/list")
    add(resources, "templates", "resources/templates/list")
    add(resources, "read", "resources/read").add_argument("name", metavar="URI")

    prompts = add(actions, "prompt", help="List or render prompts").add_subparsers(
        required=True
    )
    add(prompts, "list", "prompts/list")
    get = add(prompts, "get", "prompts/get")
    get.add_argument("name", metavar="NAME")
    get.add_argument(
        "--stdin",
        action="store_true",
        required=True,
        help="Read one JSON object with string values",
    )


def parser():
    result = _Parser(
        prog="toolframe",
        epilog=(
            "Built launcher options: --offline (cached assets only), "
            "--wheelhouse PATH (local wheels), --uv-path PATH (uv executable)."
        ),
    )
    result.add_argument(
        "--version", "-V", action="version", version=f"toolframe {__version__}"
    )
    result.add_argument(
        "--home",
        type=Path,
        default=Path.cwd(),
        help="Application directory containing toolframe.toml; defaults to the current directory",
    )
    _add_json_option(result)
    commands = result.add_subparsers(dest="command", required=True)

    test = commands.add_parser(
        "test",
        help="Test a trusted local plugin in a disposable application",
        description=(
            "Check installation, contracts and readiness without using --home. "
            "Only an explicit --pytest selection runs user tests."
        ),
        allow_abbrev=False,
        exit_on_error=False,
    )
    _add_json_option(test)
    test.add_argument(
        "source",
        nargs="?",
        type=Path,
        default=Path("."),
        help="Plugin directory or wheel (default: .)",
    )
    test.add_argument(
        "--adapter",
        metavar="SPEC",
        help="Trusted package, package==version or local wheel (default: Toolframe Testkit)",
    )
    test.add_argument(
        "--pytest",
        action="append",
        metavar="SELECTOR",
        help="One test file, directory or node ID relative to the current directory",
    )
    test.add_argument("--timeout", type=float, default=120, metavar="SECONDS")
    test.add_argument(
        "--find-links",
        type=Path,
        action="append",
        default=[],
        metavar="DIR",
        help="Local wheel directory (repeatable)",
    )
    test.add_argument(
        "--output-directory",
        type=Path,
        default=Path("build/toolframe-testkit"),
        metavar="DIR",
        help="Parent directory for redacted logs",
    )

    initialize = commands.add_parser("init")
    _add_json_option(initialize)
    initialize.add_argument("--name")
    initialize.add_argument("--template")
    initialize.add_argument(
        "--host",
        type=bind_host,
        help="Save the listen address (IPv4/IPv6 or localhost); default 127.0.0.1 for an empty app",
    )
    initialize.add_argument("--port", type=int, default=9876)

    skill = commands.add_parser("skill", help="Install bundled agent guidance locally")
    _add_json_option(skill)
    skill_commands = skill.add_subparsers(dest="action", required=True)
    skill_install = skill_commands.add_parser("install")
    _add_json_option(skill_install)
    skill_install.add_argument(
        "--output",
        type=Path,
        help="Exact destination directory; defaults to APP/.agents/skills/toolframe-plugin-design under --home",
    )
    skill_install.add_argument(
        "--overwrite",
        action="store_true",
        help="Confirm replacement of customized content; saves a backup ZIP",
    )

    serve = commands.add_parser("serve")
    _add_json_option(serve)
    watch = serve.add_mutually_exclusive_group()
    watch.add_argument(
        "--watch", metavar="PLUGIN_ID", help="Watch only this local plugin for this run"
    )
    watch.add_argument(
        "--watch-all",
        action="store_true",
        help="Watch all local plugin projects for this run",
    )
    serve.add_argument(
        "--watch-events",
        type=Path,
        metavar="PATH",
        help="Append watch progress and results to a JSONL file outside the source tree",
    )
    serve.add_argument(
        "--host",
        type=bind_host,
        help="Override the listen address for this run, e.g. 0.0.0.0 for LAN access",
    )

    _add_mcp_commands(commands)

    context = commands.add_parser(
        "context", help="Inspect selected service and tool contracts"
    )
    _add_json_option(context)
    context.add_argument("--plugin", help="Only this plugin and its tool targets")
    context.add_argument("--tool", help="Only this exact MCP tool name")
    context.add_argument(
        "--schema", action="store_true", help="Print the JSON Schema offline"
    )

    status = commands.add_parser("status")
    _add_json_option(status)
    status.add_argument("--check", action="store_true")
    status.add_argument(
        "--explain",
        action="store_true",
        help="Show application readiness and plugin diagnoses",
    )

    cache = commands.add_parser("cache", help="Manage download and Web build caches")
    _add_json_option(cache)
    cache_commands = cache.add_subparsers(dest="action", required=True)
    clean = cache_commands.add_parser(
        "clean",
        help="Preview or clear selected caches",
        description="Preview both application caches by default. Stop Core before applying.",
        allow_abbrev=False,
    )
    _add_json_option(clean)
    selection = clean.add_mutually_exclusive_group()
    selection.add_argument(
        "target", nargs="?", choices=("uv", "web"), help="Select one application cache"
    )
    selection.add_argument(
        "--shared-uv",
        action="store_true",
        help="Select only the shared uv cache, including other projects and uvx",
    )
    clean.add_argument(
        "--apply",
        action="store_true",
        help="Clear the selected caches after checking for use",
    )

    open_command = commands.add_parser("open")
    _add_json_option(open_command)

    plan = commands.add_parser("plan")
    _add_json_option(plan)
    plan.add_argument(
        "--action",
        choices=("apply", "reload", "enable", "disable", "remove", "stop"),
        default="apply",
    )
    plan.add_argument("--id")
    _add_no_wait(plan)

    export = commands.add_parser("export")
    _add_json_option(export)
    export.add_argument("--output", type=Path)

    apply = commands.add_parser("apply")
    _add_json_option(apply)
    apply.add_argument("--plan-id")
    _add_expected_revision(apply)
    _add_no_wait(apply)

    plugin = commands.add_parser("plugin")
    _add_json_option(plugin)
    plugin_commands = plugin.add_subparsers(dest="action", required=True)

    new = plugin_commands.add_parser(
        "new", help="Generate a new plugin's source locally"
    )
    _add_json_option(new)
    new.add_argument("id", metavar="NAME")
    new.add_argument(
        "--template", help="Complete template ID; defaults to toolframe-core/basic"
    )
    new.add_argument(
        "--from",
        dest="template_source",
        help="Authoring wheel or pypi:PACKAGE==VERSION; does not install a runtime plugin",
    )
    new.add_argument(
        "--parameters",
        type=json.loads,
        help="Additional generator parameters as a JSON object; see template show",
    )
    new.add_argument(
        "--presentation",
        choices=("dashboard", "web"),
        help="Compatibility alias for the corresponding optional Notes template",
    )

    template = commands.add_parser(
        "template",
        help="Discover distribution-provided plugin templates without executing package code",
    )
    _add_json_option(template)
    template_commands = template.add_subparsers(dest="action", required=True)
    for action in ("list", "show"):
        command = template_commands.add_parser(action)
        _add_json_option(command)
        command.add_argument(
            "--from",
            dest="template_source",
            help="Read and cache a wheel or pypi:PACKAGE==VERSION without installing dependencies",
        )
        if action == "show":
            command.add_argument("template", help="Complete distribution/template ID")
        else:
            command.add_argument(
                "--catalog",
                action="store_true",
                help="Show the offline official package directory, separately from local templates",
            )
    new.add_argument(
        "--output",
        type=Path,
        help="Exact destination directory; defaults to APP/plugins/PLUGIN-ID under --home",
    )

    web = commands.add_parser(
        "web", help="Prepare sealed Web plugin wheels without Node/npm"
    )
    _add_json_option(web)
    web_commands = web.add_subparsers(dest="action", required=True)
    prepare_web = web_commands.add_parser("prepare")
    _add_json_option(prepare_web)
    prepare_web.add_argument("source", type=Path)
    prepare_web.add_argument("--offline", action="store_true")

    add = plugin_commands.add_parser("add")
    _add_json_option(add)
    add.add_argument("source")
    add.add_argument("--id")
    add.add_argument("--enable", action="store_true")
    _add_expected_revision(add)
    _add_no_wait(add)

    plugin_action_names = (
        "validate",
        "update",
        "reload",
        "enable",
        "disable",
        "remove",
        "stop",
        "status",
        "logs",
    )
    for name in plugin_action_names:
        command = plugin_commands.add_parser(name)
        _add_json_option(command)
        command.add_argument("id", nargs="?" if name == "status" else None)
        if name == "validate":
            command.add_argument("--runtime", action="store_true")
        if name == "update":
            command.add_argument("--source")
        if name in ("reload", "enable", "disable", "remove", "stop"):
            command.add_argument("--plan-id")
        if name == "stop":
            command.add_argument("--force", action="store_true")
        if name == "status":
            command.add_argument("--check", action="store_true")
        if name not in ("status", "logs"):
            _add_expected_revision(command)
            _add_no_wait(command)

    migration = commands.add_parser("migrate")
    _add_json_option(migration)
    migration_commands = migration.add_subparsers(dest="action", required=True)
    migration_plan = migration_commands.add_parser("plan")
    _add_json_option(migration_plan)
    migration_plan.add_argument("id")
    _add_no_wait(migration_plan)
    migration_apply = migration_commands.add_parser("apply")
    _add_json_option(migration_apply)
    migration_apply.add_argument("id")
    migration_apply.add_argument("--plan-id", required=True)
    _add_expected_revision(migration_apply)
    _add_no_wait(migration_apply)

    operation = commands.add_parser("operation")
    _add_json_option(operation)
    operation_commands = operation.add_subparsers(dest="action", required=True)
    for name in ("status", "cancel"):
        command = operation_commands.add_parser(name)
        _add_json_option(command)
        command.add_argument("id")

    state = commands.add_parser(
        "state", help="Provision or recover a Core PostgreSQL journal"
    )
    _add_json_option(state)
    states = state.add_subparsers(dest="action", required=True)
    setup = states.add_parser("setup")
    for name in ("database", "application-id", "node-id", "output"):
        setup.add_argument("--" + name, required=True)
    inspect = states.add_parser("inspect")
    recover = states.add_parser("recover")
    recover.add_argument("--expected-run", required=True)
    recover.add_argument("--confirm-workers-stopped", action="store_true")
    launch = states.add_parser(
        "run", help="Load a private runtime environment document and exec a command"
    )
    launch.add_argument("--env-file", required=True, type=Path)
    launch.add_argument("argv", nargs=argparse.REMAINDER)
    for command in (setup, inspect, recover, launch):
        _add_json_option(command)
    return result


def _normalize_source(source):
    if source and not source.startswith(_SOURCE_PREFIXES):
        return str(Path(source).resolve())
    return source


def _read_endpoint_file(config):
    fallback = ("127.0.0.1", 9876)
    try:
        value = json.loads((config.home / ".toolframe" / "endpoint.json").read_text())
        host = value["host"]
        port = int(value["port"])
        endpoint = Application(id="endpoint", host=host, port=port)
        return endpoint.host, endpoint.port
    except OSError, TypeError, ValueError, KeyError, json.JSONDecodeError:
        return fallback


def _endpoint(config):
    if (config.home / ".toolframe/endpoint.json").exists():
        return _read_endpoint_file(config)
    try:
        composition, _ = config.read()
    except PluginError:
        return _read_endpoint_file(config)
    application = composition.application
    return application.host, application.port


def _base_url(config):
    host, port = _endpoint(config)
    return http_url(client_host(host), port)


def _emit_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _error_code(error):
    if isinstance(error, PluginError):
        return error.code
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        if response.status_code == 409:
            return "idempotency_conflict"
        if response.status_code == 422:
            return "malformed_input"
        if response.status_code == 503:
            return "runtime"
        payload = _http_error_payload(response)
        return payload.get("code", "http_error")
    if isinstance(error, ValueError):
        return "malformed_input"
    return "runtime"


def _exit_code(code):
    if code in {
        "invalid_config",
        "configuration_invalid",
        "configuration_exists",
        "application_not_initialized",
        "config_invalid",
        "config_missing",
        "malformed_input",
        "invalid_input",
        "invalid_request",
        "template_parameters_invalid",
        "template_id_invalid",
        "authoring_source_invalid",
    }:
        return 2
    if code in {
        "validation",
        "eligibility",
        "migration_required",
        "dependency",
        "dependency_unavailable",
        "sql_unavailable",
        "schema",
        "store_not_declared",
        "plugin_missing",
        "source_invalid",
        "identity_mismatch",
        "package_command_failed",
        "provider_conflict",
        "service_ambiguous",
        "resource_target_invalid",
    } or code.startswith(
        (
            "validation_",
            "eligibility_",
            "dependency_",
            "schema_",
            "authoring_",
            "template_missing",
        )
    ):
        return 3
    if code in {
        "runtime",
        "cleanup",
        "forward_repair",
        "failed_recovered",
        "interrupted",
        "operation_failed",
    } or code.startswith(("runtime_", "cleanup_", "forward_repair_")):
        return 4
    if code in {
        "stale_plan",
        "stale_revision",
        "idempotency_conflict",
        "already_installed",
        "skill_conflict",
        "scaffold_conflict",
        "template_conflict",
    }:
        return 5
    if code == "cancelled":
        return 130
    return 4


def _http_error_payload(response):
    try:
        payload = response.json()
    except TypeError, ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        return payload["error"]
    message = getattr(response, "text", "") or f"HTTP {response.status_code}"
    return {"code": "http_error", "message": message, "details": {}}


def _failure_payload(error):
    if isinstance(error, PluginError):
        return error.as_dict()
    if isinstance(error, httpx.HTTPStatusError):
        return _http_error_payload(error.response)
    if isinstance(error, httpx.HTTPError):
        return {"code": "connection_error", "message": str(error), "details": {}}
    if isinstance(error, ValueError):
        return {"code": "malformed_input", "message": str(error), "details": {}}
    if isinstance(error, OSError):
        return {"code": "io_error", "message": str(error), "details": {}}
    return {"code": "runtime", "message": str(error), "details": {}}


def _response_json(response):
    response.raise_for_status()
    try:
        return response.json()
    except ValueError as error:
        raise ValueError("Management API returned malformed JSON") from error


def _wait_for_operation(client, result):
    while (
        isinstance(result, dict) and result.get("status") in _PENDING_OPERATION_STATES
    ):
        time.sleep(0.2)
        result = _response_json(client.get(f"/_toolframe/v1/operations/{result['id']}"))
    return result


def _operation_exit_code(result, *, no_wait=False):
    if not isinstance(result, dict):
        return 4
    status = result.get("status")
    if status == "succeeded":
        return 0
    if no_wait and status in _PENDING_OPERATION_STATES:
        return 0
    if status == "cancelled":
        return 130
    if status in ("failed_recovered", "interrupted"):
        return 4
    if status == "failed":
        error = result.get("error") or {}
        return _exit_code(error.get("code", "runtime"))
    return 4


def _explain_status(report):
    print("Application:", report.get("application", "unknown"))
    if error := report.get("configuration_error"):
        print(f"Configuration [{error['code']}]: {error['message']}")
        for line in hints(error):
            print(f"  {line}")
    diagnoses = report.get("diagnoses")
    if diagnoses is None:
        print("Plugin diagnoses are unavailable from this Core.")
    elif not diagnoses:
        print("No plugin diagnoses reported.")
    else:
        for diagnosis in diagnoses:
            print(
                f"{diagnosis['plugin_id'] or 'Application'} [{diagnosis['code']}]: {diagnosis['summary']}"
            )
            print(f"  {diagnosis['next_step']}")
            for line in hints(diagnosis):
                print(f"  {line}")


def _status_check(result, *, plugin=False):
    if plugin:
        rows = result if isinstance(result, list) else [result]
        return (
            0
            if rows
            and all(
                bool(row.get("active"))
                and isinstance(row.get("runtime"), dict)
                and row["runtime"].get("state") == "active"
                and row.get("health_fresh") is True
                for row in rows
            )
            else 3
        )
    if not isinstance(result, dict):
        return 3
    if result.get("configuration_error"):
        return 3
    if "ready" in result:
        return 0 if result["ready"] is True else 3
    if result.get("application") in ("not_ready", "degraded"):
        return 3
    if result.get("application") == "ready":
        return 0
    return 3


def _require_application_home(config):
    # Existing journals may need recovery even when their configuration is gone.
    if config.path.exists() or (config.home / "data/core.sqlite").exists():
        return
    from .state import StateSettings

    if StateSettings.from_env().backend == "postgresql":
        return
    raise PluginError(
        "application_not_initialized",
        f"No application configuration at {config.path}. "
        "Run 'toolframe init' in the intended application directory, or select "
        "an existing application with 'toolframe --home PATH serve'.",
        {"home": str(config.home), "configuration": str(config.path)},
    )


def _serve(config, **options):
    try:
        return asyncio.run(_serve_async(config, **options))
    except KeyboardInterrupt:
        # An interrupt before the server takes ownership, or a forced second one.
        return 130


async def _serve_async(
    config, *, listen_host=None, watch=None, watch_all=False, watch_events=None
):
    # Host owns the invalid-config fallback and is the only host constructed by
    # the CLI. Its application is therefore the source of the listen address.
    from contextlib import ExitStack

    from .api import create_app
    from .foreground import ForegroundServer
    from .host import Host
    from .service_logging import console_logging

    if watch_events is not None:
        from .watch_events import check_destination

        check_destination(config.home, watch_events)
    control = await Host.create(config.home, listen_host=listen_host)
    with ExitStack() as outputs:
        try:
            settings = control.composition.logging.with_environment(os.environ)
            console = outputs.enter_context(
                console_logging(settings, home=control.home, redact=control.redact)
            )
            control.attach_console(console)
            control.watch.configure(watch, watch_all, events=watch_events)
            if control.configuration_error:
                console.warning(
                    "Application not ready: configuration is missing or invalid. "
                    "Repair %s to restore service. Management recovery remains available.",
                    config.path,
                )
            server = ForegroundServer(
                uvicorn.Config(
                    create_app(control),
                    host=control.listen_host,
                    port=control.composition.application.port,
                    log_config=None,
                    lifespan="on",
                    access_log=settings.http_access,
                    proxy_headers=False,
                ),
                control,
            )
            await server.serve()
            return 0 if server.stopped_cleanly else 4
        finally:
            await control.close()


def _operation_params(arguments, *, exclude=()):
    excluded = {
        "home",
        "command",
        "action",
        "no_wait",
        "json",
        "check",
        *exclude,
    }
    params = {
        key: value
        for key, value in vars(arguments).items()
        if key not in excluded and value is not None
    }
    if "source" in params:
        params["source"] = _normalize_source(params["source"])
    return params


def _install_skill(arguments, home, *, upgrade_only=False):
    from .skills import install_skill

    def confirm(result):
        print(
            f"Skill at {result['path']} has local changes or no installation record. "
            f"Replace it with bundled version {result['bundled_version']} and save a backup? [y/N] ",
            end="",
            file=sys.stderr,
            flush=True,
        )
        return sys.stdin.readline().strip().lower() in {"y", "yes"}

    return install_skill(
        home,
        output=getattr(arguments, "output", None),
        overwrite=getattr(arguments, "overwrite", False),
        confirm=confirm
        if sys.stdin.isatty() and not getattr(arguments, "json", False)
        else None,
        upgrade_only=upgrade_only,
    )


def run(arguments):
    if arguments.command == "test":
        from .testing import run_test

        return run_test(arguments)

    if arguments.command == "cache":
        from .cache import clean, describe

        report = clean(
            arguments.home,
            "shared-uv" if arguments.shared_uv else arguments.target,
            apply=arguments.apply,
        )
        if getattr(arguments, "json", False):
            _emit_json(report)
        else:
            print(describe(report))
        return 4 if any(t["status"] == "blocked" for t in report["targets"]) else 0

    if arguments.command == "state":
        from .state_admin import run as state_run

        _emit_json(state_run(arguments))
        return 0
    config = ConfigFile(arguments.home)
    if arguments.command == "mcp":
        from . import mcp_cli

        _emit_json(mcp_cli.run(config.home, arguments, sys.stdin))
        return 0
    if arguments.command == "template":
        from .authoring import listing, select

        if arguments.action == "list":
            result = asyncio.run(
                listing(
                    config,
                    source=_normalize_source(arguments.template_source)
                    if arguments.template_source
                    else None,
                    catalog=arguments.catalog,
                )
            )
        else:
            result = asyncio.run(
                select(
                    config,
                    arguments.template,
                    source=_normalize_source(arguments.template_source)
                    if arguments.template_source
                    else None,
                )
            )[1]
        if getattr(arguments, "json", False):
            _emit_json(result)
        else:
            from .scaffold import describe_templates

            print(describe_templates(result))
        return 0
    if arguments.command == "plugin" and arguments.action == "new":
        from .authoring import new_plugin
        from .scaffold import select_template

        result = asyncio.run(
            new_plugin(
                config,
                arguments.id,
                output=arguments.output,
                template=select_template(arguments.template, arguments.presentation),
                source=_normalize_source(arguments.template_source)
                if arguments.template_source
                else None,
                parameters=arguments.parameters,
            )
        )
        if getattr(arguments, "json", False):
            _emit_json(result)
        else:
            print(
                f"Created plugin {result['plugin_id']} at {result['path']} using {result['template']['id']} ({result['template']['version']})"
            )
        return 0
    if arguments.command == "web":
        from .web_build import prepare

        result = asyncio.run(
            prepare(config, arguments.source, offline=arguments.offline)
        )
        _emit_json(result)
        return 0
    if arguments.command == "skill":
        from .skills import installation_message

        result = _install_skill(arguments, config.home)
        if getattr(arguments, "json", False):
            _emit_json(result)
        else:
            print(installation_message(result))
        return (
            5
            if result["confirmation_required"]
            or result.get("reason") == "non_regular_destination"
            else 0
        )
    if arguments.command == "init":
        if arguments.template:
            from .templates import initialize_template

            asyncio.run(
                initialize_template(
                    config,
                    arguments.template,
                    name=arguments.name,
                    host=arguments.host,
                    port=arguments.port,
                )
            )
        else:
            config.initialize(
                name=arguments.name or "Toolframe",
                host=arguments.host or "127.0.0.1",
                port=arguments.port,
            )
        from .skills import installation_message

        skill = _install_skill(arguments, config.home)
        if getattr(arguments, "json", False):
            _emit_json({"configuration": str(config.path), "skill": skill})
        else:
            print(
                f"Initialized {config.path}. Run 'toolframe serve' from {config.home}"
            )
            print(installation_message(skill))
        return 0
    if arguments.command == "serve":
        _require_application_home(config)
        from .skills import installation_message

        try:
            skill = _install_skill(arguments, config.home, upgrade_only=True)
            if skill["status"] == "preserved":
                print(installation_message(skill), file=sys.stderr)
        except (OSError, ValueError, PluginError) as error:
            # Authoring guidance must not prevent management and recovery startup.
            print(
                f"Skill refresh skipped: {error}. Use skill install to retry.",
                file=sys.stderr,
            )
        return _serve(
            config,
            listen_host=arguments.host,
            watch=arguments.watch,
            watch_all=arguments.watch_all,
            watch_events=arguments.watch_events,
        )

    if arguments.command == "context" and arguments.schema:
        from .context import Context

        _emit_json(Context.model_json_schema())
        return 0

    base = _base_url(config)
    if (
        arguments.command in {"context", "status"}
        or getattr(arguments, "action", None) == "status"
    ):
        path = config.home / ".toolframe/management.token"
        token = path.read_text().strip() if path.is_file() else None
        if arguments.command == "context" and not token:
            raise PluginError(
                "authentication_required", "An existing management token is required"
            )
    else:
        token = management_token(config.home)
    if arguments.command == "open":
        print(f"{base}/_toolframe/session?token={urllib.parse.quote(token)}")
        return 0

    with httpx.Client(
        base_url=base,
        headers={"Authorization": f"Bearer {token}"} if token else {},
        timeout=30,
        trust_env=False,
    ) as client:
        if arguments.command == "context":
            params = {
                key: value
                for key in ("plugin", "tool")
                if (value := getattr(arguments, key)) is not None
            }
            _emit_json(
                _response_json(client.get("/_toolframe/v1/context", params=params))
            )
            return 0

        if arguments.command == "export":
            payload = _response_json(client.get("/_toolframe/v1/composition"))
            if not isinstance(payload, dict) or not isinstance(
                payload.get("toml"), str
            ):
                raise ValueError("Composition response did not contain TOML")
            text = payload["toml"]
            if arguments.output:
                try:
                    with arguments.output.open("x", encoding="utf-8") as handle:
                        handle.write(text)
                except OSError as error:
                    raise ValueError(
                        f"Refusing to overwrite or create output {arguments.output}"
                    ) from error
            else:
                sys.stdout.write(text)
            return 0

        if arguments.command == "status" or (
            arguments.command == "plugin" and arguments.action == "status"
        ):
            result = _response_json(client.get("/_toolframe/v1/status"))
            annotate_status(result, arguments.home)
            plugin_status = arguments.command == "plugin"
            if plugin_status and getattr(arguments, "id", None):
                result = next(
                    (
                        item
                        for item in result.get("plugins", [])
                        if item["id"] == arguments.id
                    ),
                    {},
                )
            if getattr(arguments, "explain", False) and not getattr(
                arguments, "json", False
            ):
                _explain_status(result)
            else:
                _emit_json(result)
            if getattr(arguments, "check", False):
                if plugin_status and not getattr(arguments, "id", None):
                    result = result.get("plugins", [])
                return _status_check(result, plugin=plugin_status)
            return 0

        if arguments.command == "plugin" and arguments.action == "logs":
            result = _response_json(
                client.get(f"/_toolframe/v1/plugins/{arguments.id}/logs")
            )
            _emit_json(result)
            return 0

        if arguments.command == "operation":
            path = f"/_toolframe/v1/operations/{arguments.id}"
            if arguments.action == "cancel":
                result = _response_json(client.post(path + "/cancel"))
                _emit_json(result)
                return 0
            result = _response_json(client.get(path))
            _emit_operation(result, arguments)
            if (
                isinstance(result, dict)
                and result.get("status") in _PENDING_OPERATION_STATES
            ):
                return 0
            return _operation_exit_code(result)

        if arguments.command == "plan":
            params = {"action": arguments.action}
            if arguments.id is not None:
                params["id"] = arguments.id
            action = "plan"
        elif arguments.command == "apply":
            params = _operation_params(arguments)
            action = "apply"
        elif arguments.command == "plugin":
            params = _operation_params(arguments)
            action = arguments.action
        elif arguments.command == "migrate":
            params = _operation_params(arguments)
            action = f"migrate-{arguments.action}"
        else:
            raise ValueError(f"Unsupported command {arguments.command}")

        result = _response_json(
            client.post(
                "/_toolframe/v1/operations", json={"action": action, "params": params}
            )
        )
        no_wait = getattr(arguments, "no_wait", False)
        if not no_wait:
            result = _wait_for_operation(client, result)
        _emit_operation(result, arguments)
        return _operation_exit_code(result, no_wait=no_wait)


def _emit_operation(result, arguments):
    annotate_operation(result, arguments.home)
    _emit_json(result)
    if not getattr(arguments, "json", False) and isinstance(result, dict):
        for line in hints(result.get("error") or {}):
            print(line, file=sys.stderr)


def main(argv=None):
    try:
        cli = parser()
        arguments = argparse.Namespace()
        cli.exit_on_error = False
        try:
            cli.parse_args(argv, namespace=arguments)
        except argparse.ArgumentError as error:
            if getattr(arguments, "command", None) != "test":
                cli.error(str(error))
            from .testing import usage_error

            return usage_error("--json" in (sys.argv[1:] if argv is None else argv))
        return run(arguments)
    except (PluginError, httpx.HTTPError, OSError, ValueError) as error:
        value = _failure_payload(error)
        if arguments.command == "mcp" and getattr(arguments, "json", False):
            _emit_json({"error": value})
            return _exit_code(_error_code(error))
        explain(value, arguments.home)
        print(json.dumps({"error": value}, ensure_ascii=False), file=sys.stderr)
        return _exit_code(_error_code(error))


if __name__ == "__main__":
    raise SystemExit(main())
