"""Private temporary roots for operands and scratch handed to a preview worker."""

from pathlib import Path
from tempfile import TemporaryDirectory


def allocate_preview_directory(prefix):
    """Return a lifetime owner and an inner directory for one sandbox grant.

    The Windows broker grants traversal on the inner directory's parent. Keep
    that parent under this operation's ownership, out of the shared system temp.
    """
    owner = TemporaryDirectory(prefix=prefix)
    directory = Path(owner.name) / "files"
    try:
        directory.mkdir(mode=0o700)
    except BaseException:
        owner.cleanup()
        raise
    return owner, directory
