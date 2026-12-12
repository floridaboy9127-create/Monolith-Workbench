"""Linux OS boundary for the installed preview worker, without Qt dependencies."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import uuid

from .process_jobs import BoundedPipeReader


_VERIFY_LIMITS = """
from pathlib import Path
import os
import sys

entry = Path('/proc/self/cgroup').read_text(encoding='ascii').strip()
if not entry.startswith('0::/') or '\\n' in entry:
    raise SystemExit('Preview containment requires cgroup v2')
group = Path('/sys/fs/cgroup') / entry.removeprefix('0::/')
for name, value in (('memory.max', '805306368'), ('memory.swap.max', '0'), ('pids.max', '24')):
    if (group / name).read_text(encoding='ascii').strip() != value:
        raise SystemExit('Preview cgroup is missing ' + name)
argv = [str(group) if value == '@MONOLITH_CGROUP_SCOPE@' else value
        for value in sys.argv[1:]]
os.execv(argv[0], argv)
"""


def run_linux_preview(argv, *, runtime, input_directory=None, source_directory=None, request,
                      max_reply_bytes, timeout_s, cancelled=lambda: False,
                      bubblewrap="/usr/bin/bwrap"):
    """Run the worker with private mounts, cgroup bounds and no host network."""
    if sys.platform != "linux":
        raise OSError("Linux preview containment requires Linux")
    runtime = Path(runtime).resolve(strict=True)
    requested_program = Path(argv[0]).absolute()
    program = requested_program.resolve(strict=True)
    source = (Path(source_directory).resolve(strict=True)
              if source_directory is not None else None)
    if source is None:
        if program.parent != runtime or not program.is_file():
            raise ValueError("The worker must be part of the assigned runtime")
        mounted_program = "/worker/" + program.name
    else:
        # A venv's interpreter is commonly a symlink into /usr. Keep its
        # lexical path under the read-only venv mount while accepting only a
        # resolved target from that mount or the already read-only /usr tree.
        if (not source.is_dir() or not program.is_file()
                or not requested_program.is_relative_to(runtime)
                or not (program.is_relative_to(runtime) or program.is_relative_to("/usr"))
                or source.is_relative_to(runtime) or runtime.is_relative_to(source)):
            raise ValueError("Invalid source preview runtime")
        relative_program = requested_program.relative_to(runtime)
        if not relative_program.parts or ".." in relative_program.parts:
            raise ValueError("Invalid source preview interpreter")
        mounted_program = "/python/" + relative_program.as_posix()
    if not isinstance(request, bytes) or len(request) > 16_384:
        raise ValueError("Invalid preview request")
    if cancelled():
        raise InterruptedError("Preview cancelled")

    bubblewrap = str(Path(bubblewrap).resolve(strict=True))
    namespace = [
        bubblewrap, "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-net",
        "--unshare-uts", "--unshare-cgroup-try", "--disable-userns", "--cap-drop", "ALL",
        "--die-with-parent", "--new-session", "--clearenv", "--proc", "/proc", "--dev", "/dev",
        "--dir", "/sys", "--ro-bind", "@MONOLITH_CGROUP_SCOPE@", "/sys/fs/cgroup",
        "--size", str(160 * 1024 * 1024), "--tmpfs", "/tmp", "--dir", "/tmp/home",
    ]
    # The installed TeX distribution, system libraries, and fonts are runtime
    # inputs; keep them read-only. User files, environment, and IPC are absent.
    namespace.extend(("--ro-bind", "/usr", "/usr"))
    if Path("/usr/local").is_dir():
        namespace.extend(("--size", "1048576", "--tmpfs", "/usr/local"))
    for path in ("/bin", "/lib", "/lib64"):
        if Path(path).is_symlink():
            namespace.extend(("--symlink", os.readlink(path), path))
        elif Path(path).is_dir():
            namespace.extend(("--ro-bind", path, path))
    for path in ("/etc/fonts", "/etc/texmf", "/var/lib/texmf", "/var/cache/fontconfig"):
        if Path(path).is_dir():
            namespace.extend(("--ro-bind", path, path))
    namespace.extend(("--ro-bind", str(runtime), "/python" if source is not None else "/worker"))
    if source is not None:
        namespace.extend(("--ro-bind", str(source), "/source"))
    if input_directory is not None:
        input_root = Path(input_directory).resolve(strict=True)
        if (not input_root.is_dir() or input_root.is_relative_to(runtime)
                or runtime.is_relative_to(input_root)
                or (source is not None and (input_root.is_relative_to(source)
                                             or source.is_relative_to(input_root)))):
            raise ValueError("Invalid preview input directory")
        namespace.extend(("--ro-bind", str(input_root), "/input"))
    for name, value in {
        "PATH": "/usr/bin:/bin", "HOME": "/tmp/home", "TMPDIR": "/tmp",
        "LANG": "C.UTF-8", "QT_QPA_PLATFORM": "offscreen", "XDG_CACHE_HOME": "/tmp/cache",
    }.items():
        namespace.extend(("--setenv", name, value))
    namespace.extend(("--chdir", "/tmp", mounted_program, *argv[1:]))

    unit = "monolith-preview-" + uuid.uuid4().hex + ".scope"
    command = [
        "/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--unit", unit,
        "--property=MemoryMax=768M", "--property=MemorySwapMax=0", "--property=TasksMax=24",
        f"--property=RuntimeMaxSec={max(1, int(timeout_s) + 1)}s", "--property=TimeoutStopSec=2s",
        "--", "/usr/bin/python3", "-I", "-c", _VERIFY_LIMITS,
        "/usr/bin/prlimit", "--core=0", "--fsize=100663296", "--cpu=90", "--", *namespace,
    ]
    manager_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                   "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True, env=manager_env,
                               bufsize=0)
    output = BoundedPipeReader(process.stdout, max_reply_bytes)
    errors = BoundedPipeReader(process.stderr, 65_536)
    output.start()
    errors.start()

    def send():
        try:
            with process.stdin as sink:
                data = memoryview(request)
                while data:
                    count = sink.write(data)
                    if not count:
                        return
                    data = data[count:]
        except OSError:
            pass

    writer = threading.Thread(target=send, daemon=True)
    writer.start()
    deadline = time.monotonic() + timeout_s
    try:
        while process.poll() is None:
            if cancelled():
                raise InterruptedError("Preview cancelled")
            if output.overflowed or errors.overflowed:
                raise ValueError("Contained preview exceeded its response limit")
            if time.monotonic() >= deadline:
                raise TimeoutError("Contained preview timed out")
            time.sleep(0.025)
    finally:
        try:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            subprocess.run(["/usr/bin/systemctl", "--user", "stop", unit], env=manager_env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6)
            process.wait(timeout=3)
        finally:
            writer.join(2)
            output.join(2)
            errors.join(2)
            process.stdout.close()
            process.stderr.close()
    if writer.is_alive() or output.is_alive() or errors.is_alive():
        raise OSError("Contained preview did not close its pipes")
    if output.overflowed or errors.overflowed:
        raise ValueError("Contained preview exceeded its response limit")
    if process.returncode != 0:
        detail = errors.data().decode("utf-8", errors="replace")[-1000:]
        raise OSError(f"Contained preview failed ({process.returncode}): {detail}")
    return output.data()
