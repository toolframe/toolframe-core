"""Select adapters for the operating system hosting Core."""

import os

if os.name == "nt":
    from . import windows_files as files
    from . import windows_processes as processes
else:
    from . import unix_files as files
    from . import unix_processes as processes

__all__ = ["files", "processes"]
