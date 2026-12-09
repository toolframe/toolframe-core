"""Select adapters for the operating system hosting Core."""

import os

if os.name == "nt":
    from . import windows_files as files
else:
    from . import unix_files as files

__all__ = ["files"]
