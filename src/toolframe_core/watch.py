"""Run-local selection and content-based polling of editable plugin sources."""

import asyncio
import sys
import time

from toolframe_sdk import PluginError, digest

from .packages import source_files


def local_source(home, source):
    if source.startswith("pypi:"):
        return None, "PyPI packages have no editable source"
    if source.startswith(("git+", "https://")):
        return None, "remote sources cannot be watched"
    if source.startswith("wheel:") or source.endswith(".whl"):
        return None, "wheels have no editable source"
    try:
        root = (home / source.removeprefix("path:")).resolve()
        if root.is_dir() and (root / "pyproject.toml").is_file():
            return root, None
    except OSError:
        pass
    return None, "expected a local directory containing pyproject.toml"


class SourceWatch:
    def __init__(self, host):
        self.host = host
        self.plugin_id = None
        self.all_plugins = False
        self._announced = {}

    def configure(self, plugin_id, all_plugins):
        self.plugin_id = plugin_id
        self.all_plugins = all_plugins
        self.targets(startup=True)

    def targets(self, *, startup=False):
        plugins = self.host.composition.plugins
        names = (
            [self.plugin_id]
            if self.plugin_id is not None
            else [
                name for name, item in plugins.items() if self.all_plugins or item.watch
            ]
        )
        selection = {}
        for name in names:
            if name in plugins:
                root, reason = local_source(self.host.home, plugins[name].source)
            else:
                root, reason = None, "unknown plugin ID"
            if startup and self.plugin_id is not None and reason:
                raise PluginError(
                    "invalid_request",
                    f"Cannot watch {name!r}: {reason}. Select a plugin with a local "
                    "source directory in toolframe.toml.",
                )
            selection[name] = (root, reason)
            if (
                self.host.console is not None
                and self._announced.get(name) != selection[name]
            ):
                message = f"skipped · {reason}" if reason else "watching local source"
                print(f"Watch {name} · {message}", file=sys.stderr, flush=True)
        self._announced = selection
        return {name: root for name, (root, _) in selection.items() if root is not None}

    async def run(self):
        host = self.host
        seen, pending = {}, {}
        while True:
            delay = host.composition.runtime.watch_debounce_ms / 1000
            await asyncio.sleep(delay)
            if host.mutation.locked():
                continue
            targets = self.targets()
            for name in seen.keys() - targets.keys():
                seen.pop(name)
                pending.pop(name, None)
            for name, root in targets.items():
                try:
                    current = digest(await asyncio.to_thread(source_files, root))
                except OSError, PluginError:
                    continue
                if name not in seen:
                    candidate_id = (await host.state.plugin(name))["last_candidate"]
                    seen[name] = (
                        (await host.state.candidate(candidate_id))["source"].get(
                            "source_hash", current
                        )
                        if candidate_id
                        else current
                    )
                if current == seen[name]:
                    pending.pop(name, None)
                    continue
                observed, since = pending.get(name, (None, 0))
                if current != observed:
                    pending[name] = (current, time.monotonic())
                    continue
                if time.monotonic() - since < delay:
                    continue
                seen[name] = current
                pending.pop(name, None)
                request = host.composition.plugins.get(name)
                if request is None:
                    continue
                action = (
                    "reload"
                    if request.enabled
                    and not (await host.state.plugin(name))["stopped"]
                    else "validate"
                )
                await host.submit(action, {"id": name, "watch": True})
