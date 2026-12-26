"""TOML is desired state. Every managed edit is revision checked and atomically replaced."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import tempfile
import uuid
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import tomlkit
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from toolframe_sdk import PluginError

from .network import bind_host
from .plugin_settings import check_plugin_request


def validate_plugin_id(identifier: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", identifier):
        raise ValueError(
            "Plugin IDs must be normalized lowercase slugs (1–64 characters)"
        )
    return identifier


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Application(Model):
    id: str
    name: str = "Toolframe"
    host: str = "127.0.0.1"
    port: int = Field(default=9876, ge=0, le=65535)
    public_url: str = ""

    @field_validator("public_url")
    @classmethod
    def public_origin(cls, value):
        if not value:
            return ""
        uri = urlsplit(value)
        if (
            not uri.hostname
            or uri.username
            or uri.password
            or uri.path not in {"", "/"}
            or uri.query
            or uri.fragment
            or uri.port == 0
            or (
                uri.scheme != "https"
                and not (
                    uri.scheme == "http"
                    and uri.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        ):
            raise ValueError(
                "public_url must be an HTTPS origin or HTTP loopback origin"
            )
        return value.rstrip("/")

    @field_validator("host")
    @classmethod
    def listen_address(cls, value):
        return bind_host(value)


class PluginRequest(Model):
    source: str
    enabled: bool = False
    watch: bool = False
    config: dict = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def public_settings(cls, request):
        return check_plugin_request(request)


class RuntimeSettings(Model):
    drain_timeout: float = Field(default=30, gt=0)
    activation_timeout: float = Field(default=30, gt=0)
    max_task_timeout: float = Field(default=3600, ge=30, le=86400, allow_inf_nan=False)
    disposal_timeout: float = Field(default=10, gt=0)
    health_interval: float = Field(default=10, gt=0)
    health_ttl: float = Field(default=30, gt=0)
    watch_debounce_ms: int = Field(default=500, ge=50)

    @field_validator("max_task_timeout", mode="before")
    @classmethod
    def task_timeout_policy(cls, value):
        if isinstance(value, bool):
            raise ValueError("max_task_timeout must be a number of seconds")  # noqa: TRY004 - Pydantic validators report ValueError as validation failures
        return value


LogLevel = Annotated[
    Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    BeforeValidator(lambda value: value.upper() if isinstance(value, str) else value),
]


class LogOutput(Model):
    enabled: bool = True
    format: Literal["text", "jsonl"] = "text"
    level: LogLevel | None = Field(default=None, exclude_if=lambda value: value is None)


class FileLogOutput(LogOutput):
    enabled: bool = False
    format: Literal["text", "jsonl"] = "jsonl"
    path: str = Field(default=".toolframe/logs/toolframe.log", min_length=1)
    rotation: Literal["size", "daily", "size_or_daily"] = "size_or_daily"
    max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    max_archives: int = Field(default=10, ge=0)
    retention_days: int = Field(default=7, ge=0)


class LoggingSettings(Model):
    level: LogLevel = "WARNING"
    http_access: bool = False
    worker_output: bool = False
    stdio: LogOutput = Field(default_factory=LogOutput)
    file: FileLogOutput = Field(default_factory=FileLogOutput)

    def with_environment(self, environ):
        values = self.model_dump()
        for section, model in (("", self), ("stdio", self.stdio), ("file", self.file)):
            target = values[section] if section else values
            for field in type(model).model_fields:
                if field in {"stdio", "file"}:
                    continue
                key = "_".join(
                    part
                    for part in ("TOOLFRAME_LOGGING", section.upper(), field.upper())
                    if part
                )
                if key in environ:
                    target[field] = environ[key]
        try:
            return type(self).model_validate(values)
        except ValidationError as error:
            detail = error.errors()[0]
            key = "TOOLFRAME_LOGGING_" + "_".join(
                str(part).upper() for part in detail["loc"]
            )
            raise PluginError(
                "configuration_invalid", f"{key}: {detail['msg']}"
            ) from error


class PackageSettings(Model):
    find_links: list[str] = Field(default_factory=list)
    index_url: str = "https://pypi.org/simple"
    offline: bool = False


class AccessPolicy(Model):
    mode: Literal["public", "protected"] = "public"
    local_control: bool = True
    auth_provider: str = "auth"
    dashboard_auth: str = "dashboard-auth"
    oidc_provider: str = ""
    # Retain the historical interpretation of existing files without this field.
    # New applications write an explicit closed policy during initialization.
    failure_mode: Literal["public", "closed"] = "public"

    @field_validator("oidc_provider")
    @classmethod
    def oidc_identity(cls, value):
        return validate_plugin_id(value) if value else ""

    @field_validator("auth_provider", "dashboard_auth")
    @classmethod
    def identities(cls, value):
        return validate_plugin_id(value)


class McpAccessPolicy(Model):
    mode: Literal["public", "protected"] = "public"
    auth_provider: str = "mcp-auth"

    @field_validator("auth_provider")
    @classmethod
    def identity(cls, value):
        return validate_plugin_id(value)


class PresentationMount(Model):
    prefix: str

    @field_validator("prefix")
    @classmethod
    def canonical(cls, value):
        from toolframe_sdk.web import public_base

        return public_base(value)


class GatewaySettings(Model):
    mounts: dict[str, PresentationMount] = Field(default_factory=dict)
    landing_target: str = ""


class WebSettings(Model):
    max_body_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    request_timeout: float = Field(default=30, gt=0, le=120, allow_inf_nan=False)
    max_requests: int = Field(default=64, ge=1, le=512)


class Composition(Model):
    schema_version: Literal[1, 2] = 1
    application: Application
    plugins: dict[str, PluginRequest] = Field(default_factory=dict)
    bindings: dict[str, str] = Field(default_factory=dict)
    required_capabilities: list[str] = Field(default_factory=list)
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    packages: PackageSettings = Field(default_factory=PackageSettings)
    access: AccessPolicy = Field(default_factory=AccessPolicy)
    mcp_access: McpAccessPolicy = Field(default_factory=McpAccessPolicy)
    gateway: GatewaySettings = Field(default_factory=GatewaySettings)
    web: WebSettings = Field(default_factory=WebSettings)

    @model_validator(mode="after")
    def gateway_contract(self):
        from .gateway import compile_gateway

        try:
            compile_gateway(self)
        except PluginError as error:
            raise ValueError(error.message) from error
        return self

    @field_validator("plugins")
    @classmethod
    def plugin_ids(cls, value):
        for identifier in value:
            validate_plugin_id(identifier)
        return value


def atomic_write(path: Path, content: str, *, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class ConfigFile:
    def __init__(self, home: Path):
        self.home = home.resolve()
        self.path = self.home / "toolframe.toml"

    @property
    def revision(self):
        return (
            hashlib.sha256(self.path.read_bytes()).hexdigest()
            if self.path.exists()
            else None
        )

    def read(self):
        try:
            text = self.path.read_text()
            document = tomlkit.parse(text)
            return Composition.model_validate(document.unwrap()), hashlib.sha256(
                text.encode()
            ).hexdigest()
        except ValidationError as error:
            # ValidationError.__str__ can include the entire private TOML input.
            issue = error.errors(
                include_input=False, include_context=False, include_url=False
            )[0]
            path = list(issue["loc"])
            details = {"file": "toolframe.toml"}
            if path and all(
                re.fullmatch(r"[a-zA-Z0-9_-]+", str(part)) for part in path
            ):
                details["path"] = path
            reason = (
                issue["msg"]
                if issue["type"] != "value_error"
                else "Invalid configuration value"
            )
            raise PluginError("configuration_invalid", reason, details) from None
        except (OSError, ValueError) as error:
            reason = (
                "Cannot read toolframe.toml"
                if isinstance(error, OSError)
                else "Invalid TOML syntax"
            )
            raise PluginError(
                "configuration_invalid", reason, {"file": "toolframe.toml"}
            ) from None

    def initialize(self, *, name="Toolframe", host="127.0.0.1", port=9876):
        if self.path.exists():
            raise PluginError(
                "configuration_exists", "Refusing to overwrite existing toolframe.toml"
            )
        value = Composition(
            application=Application(
                id=str(uuid.uuid4()), name=name, host=host, port=port
            ),
            access=AccessPolicy(failure_mode="closed"),
        )
        atomic_write(self.path, tomlkit.dumps(value.model_dump()))
        return value

    def edit(self, expected_revision, change):
        if self.revision != expected_revision:
            raise PluginError("stale_plan", "toolframe.toml changed after planning")
        document = tomlkit.parse(self.path.read_text())
        change(document)
        value = Composition.model_validate(document.unwrap())
        # Recheck immediately before rename; host lock serializes managed writers.
        if self.revision != expected_revision:
            raise PluginError(
                "stale_plan", "toolframe.toml changed while applying the edit"
            )
        atomic_write(self.path, tomlkit.dumps(document))
        return value, self.revision

    def put_plugin(self, identifier, request, expected_revision):
        def change(document):
            if "plugins" not in document:
                document["plugins"] = tomlkit.table()
            document["plugins"][identifier] = request.model_dump()

        return self.edit(expected_revision, change)


class HostLock:
    def __init__(self, home):
        self.path = Path(home) / ".toolframe" / "host.lock"
        self.file = None

    def acquire(self):
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.file.close()
            self.file = None
            raise PluginError(
                "host_already_running", "Another core owns this application home"
            ) from error
        self.file.seek(0)
        self.file.truncate()
        self.file.write(str(os.getpid()))
        self.file.flush()

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


def management_token(home):
    path = Path(home) / ".toolframe" / "management.token"
    if not path.exists():
        atomic_write(path, secrets.token_urlsafe(32))
    return path.read_text().strip()
