"""Terminal output and lifecycle of the foreground HTTP server."""

import asyncio
import signal
import sys
from contextlib import contextmanager

import uvicorn

from . import __version__
from .network import client_host, http_url
from .service_logging import style


def print_startup(control, port):
    application = control.composition.application
    host = control.listen_host
    plugins = sorted(
        name for name, item in control.composition.plugins.items() if item.enabled
    )
    enabled = (
        "unavailable" if control.configuration_error else ", ".join(plugins) or "none"
    )
    url = http_url(client_host(host), port)
    lines = [
        f"{style(application.name, 1, sys.stdout)} · Toolframe Core {__version__}",
        style(url, 36, sys.stdout),
        f"Enabled plugins  {enabled}",
        "Ctrl+C to stop",
    ]
    print("\n".join(lines), flush=True)


class ForegroundServer(uvicorn.Server):
    def __init__(self, config, control):
        super().__init__(config)
        self.control = control

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            port = self.config.port
            if not port:
                port = self.servers[0].sockets[0].getsockname()[1]
                self.control.write_endpoint(port)
            print_startup(self.control, port)
            self.control.log.debug(
                "Serving %s from %s, configuration %s, listening on %s, management credentials file %s. Check readiness with toolframe status --check",
                self.control.composition.application.id,
                self.control.home,
                self.control.config.path,
                http_url(self.control.listen_host, port),
                self.control.home / ".toolframe/management.token",
            )

    def handle_exit(self, sig, frame):
        if not self.should_exit:
            # Avoid writing to a buffered stream from inside its signal handler.
            asyncio.get_running_loop().call_soon_threadsafe(self._stopping, sig)
            if sig in (signal.SIGINT, getattr(signal, "SIGBREAK", None)):
                # The first interrupt is a successful stop. Let Uvicorn handle
                # repeated interrupts and replay other signals to their owners.
                self.should_exit = True
                return
        super().handle_exit(sig, frame)

    @staticmethod
    def _stopping(sig):
        echoed = sig == signal.SIGINT and sys.stdin.isatty() and sys.stdout.isatty()
        print("\nStopping…" if echoed else "Stopping…", flush=True)

    @property
    def stopped_cleanly(self):
        return (
            self.started
            and not self.force_exit
            and not self.lifespan.should_exit
            and self.control.clean_shutdown
        )

    @contextmanager
    def capture_signals(self):
        with super().capture_signals():
            yield
            # Report after the server and lifespan finish, before signal replay.
            if self.stopped_cleanly:
                print("Stopped.", flush=True)
