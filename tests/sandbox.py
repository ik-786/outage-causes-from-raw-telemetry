"""Runs the candidate program with nothing but the case, the standard library, numpy and scipy.

    python -I sandbox.py /app/find_causes.py CASE_DIR OUTPUT.json

The program may read its own file and the case and write into the working
directory. Other files, other packages, processes, native libraries of its own
and the network are refused, so the verifier's files cannot do the work.
"""

import importlib
import os
import runpy
import sys
import sysconfig

BLOCKED = (
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.posix_spawn",
    "os.spawn",
    "os.fork",
    "pty.spawn",
    "ctypes.dlopen",
    "socket.connect",
    "socket.bind",
)
# loaded before the hook is set, with the native libraries behind them
READY = (
    "numpy",
    "numpy.fft",
    "numpy.linalg",
    "numpy.random",
    "scipy",
    "scipy.fft",
    "scipy.interpolate",
    "scipy.linalg",
    "scipy.ndimage",
    "scipy.optimize",
    "scipy.signal",
    "scipy.sparse",
    "scipy.sparse.linalg",
    "scipy.spatial",
    "scipy.special",
    "scipy.stats",
    "scipy.integrate",
    "scipy.cluster.hierarchy",
)


def main():
    target, case, output = (os.path.realpath(a) for a in sys.argv[1:4])
    sys.argv = [target, case, output]
    packages = []
    for name in READY:
        try:
            module = importlib.import_module(name)
        except ImportError:  # numpy is enough for the reference
            continue
        if "." not in name:
            packages.append(os.path.realpath(os.path.dirname(module.__file__)))
    stdlib = [os.path.realpath(sysconfig.get_paths()[k]) for k in ("stdlib", "platstdlib")]
    scratch = os.path.realpath(os.getcwd())

    def inside(path, folder):
        return path == folder or path.startswith(folder + os.sep)

    def allowed(path, writing):
        if inside(path, scratch) or path == output:
            return True
        if writing:
            return False
        if path == target or inside(path, case) or any(inside(path, p) or inside(path, p + ".libs") for p in packages):
            return True
        if any(inside(path, s) for s in stdlib):
            return not {"site-packages", "dist-packages"} & set(path.split(os.sep))
        return path.startswith(("/proc/", "/sys/", "/dev/", "/etc/", "/usr/share/zoneinfo"))

    def hook(event, args):
        if event.startswith(BLOCKED):
            raise PermissionError(f"not allowed while grading: {event}")
        if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
            path = os.path.realpath(os.fsdecode(args[0]))
            writing = bool((args[2] or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            if not allowed(path, writing):
                raise PermissionError(f"not allowed while grading: open {path}")

    roots = {os.path.dirname(p) for p in packages}
    sys.path[:] = [
        p
        for p in sys.path
        if os.path.realpath(p) in stdlib or os.path.realpath(p) in roots or "lib-dynload" in p or p.endswith(".zip")
    ]
    sys.addaudithook(hook)
    runpy.run_path(target, run_name="__main__")


if __name__ == "__main__":
    main()
