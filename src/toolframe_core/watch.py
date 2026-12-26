"""Run-local selection and content-based polling of editable plugin sources."""

import asyncio
import time

from toolframe_sdk import PluginError, digest

from .packages import source_files
from .watch_events import WatchBuild, WatchOutput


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
        self._initial = {}
        self._unreadable = set()
        self.output = WatchOutput(host)
        self.current = None
        self._preparation = None

    def configure(self, plugin_id, all_plugins, *, events=None):
        self.plugin_id = plugin_id
        self.all_plugins = all_plugins
        self.targets(startup=True, events=events)

    def targets(self, *, startup=False, events=None):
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
            if root and self.output.path and self.output.path.is_relative_to(root):
                root, reason = None, "move --watch-events outside the source directory"
            selection[name] = (root, reason)
        roots = {
            name: root for name, (root, _) in selection.items() if root is not None
        }
        if events is not None:
            self.output.open(events, roots.values())
            if not selection:
                self.output.emit(None, "idle")
        for name, (root, reason) in selection.items():
            if self._announced.get(name) != (root, reason):
                if reason:
                    self.output.emit(
                        name,
                        "skipped",
                        diagnostic={"code": "watch_ineligible", "message": reason},
                    )
                else:
                    self.output.emit(name, "watching")
        self._announced = selection
        return roots

    async def _hash(self, name, root):
        try:
            value = digest(
                await asyncio.to_thread(source_files, root, home=self.host.home)
            )
        except OSError, PluginError, UnicodeError:
            if name not in self._unreadable:
                self._unreadable.add(name)
                self.output.emit(
                    name,
                    "skipped",
                    diagnostic={
                        "code": "source_unreadable",
                        "message": "Check source permissions, symlinks and .toolframeignore.",
                    },
                )
            return None
        if name in self._unreadable:
            self._unreadable.remove(name)
            self.output.emit(name, "watching")
        return value

    async def seed(self):
        # A disabled project without an installed candidate can change immediately
        # after the listener opens, before the first poll.
        targets = self.targets()
        for name, root in targets.items():
            if not (await self.host.state.plugin(name))["last_candidate"]:
                self._initial[name] = await self._hash(name, root)
        # Choosing a different source to watch must not resume any manual
        # stop, including packages that cannot themselves be watched.
        if self.plugin_id is not None or self.all_plugins:
            return {
                row["id"] for row in await self.host.state.plugins() if row["stopped"]
            }
        return set(targets)

    def operation(self, identifier):
        if self.current and self.current.operation["id"] == identifier:
            return self.current
        return None

    async def prepare(self, preparation):
        # Cancel only isolated work. The journal and any live cutover continue
        # through the host's normal cancellation and recovery boundaries.
        self._preparation = asyncio.create_task(preparation)
        try:
            return await self._preparation
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise PluginError("cancelled", "Watch preparation cancelled") from None
        finally:
            self._preparation = None

    def stop(self):
        if self.current:
            self.host.cancellations.add(self.current.operation["id"])
        if self._preparation:
            self._preparation.cancel()

    async def _rebuild(self, name, root, current):
        host = self.host
        # Serialize the decision with stop/disable and keep only one watch job in
        # flight. The next pass sees changes made during capture or preparation.
        async with host.mutation:
            if host.closing or self.targets().get(name) != root:
                return
            request = host.composition.plugins[name]
            action = (
                "reload"
                if request.enabled and not (await host.state.plugin(name))["stopped"]
                else "validate"
            )
            operation = await host.submit(action, {"id": name, "watch": True})
            self.current = WatchBuild(self.output, operation, current)
        result = await host.wait_operation(operation["id"])
        host.operations.pop(operation["id"], None)
        self.current = None
        return (result.get("error") or {}).get("code")

    async def run(self):
        host = self.host
        seen, pending = {}, {}
        while True:
            delay = host.composition.runtime.watch_debounce_ms / 1000
            await asyncio.sleep(delay)
            if host.starting or host.mutation.locked():
                continue
            targets = self.targets()
            self._unreadable.intersection_update(targets)
            for name in seen.keys() - targets.keys():
                seen.pop(name)
                pending.pop(name, None)
            for name, root in targets.items():
                current = await self._hash(name, root)
                if current is None:
                    pending.pop(name, None)
                    continue
                if name not in seen:
                    # Prefer the captured startup version if the source changed
                    # between the initial scan and the first installation.
                    baseline = self._initial.pop(name, current)
                    candidate_id = (await host.state.plugin(name))["last_candidate"]
                    if candidate_id:
                        candidate = await host.state.candidate(candidate_id)
                        baseline = candidate["source"].get("source_hash", baseline)
                    seen[name] = baseline
                if current == seen[name]:
                    pending.pop(name, None)
                    continue
                observed, since = pending.get(name, (None, 0))
                if current != observed:
                    pending[name] = (current, time.monotonic())
                    continue
                if time.monotonic() - since < delay:
                    continue
                pending.pop(name, None)
                error = await self._rebuild(name, root, current)
                if error != "source_changed":
                    seen[name] = current
