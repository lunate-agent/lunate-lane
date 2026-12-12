"""Loaded by every Python a lane session starts (the lane puts this folder on PYTHONPATH, `harness.session_env`).

A session never runs an eval (lunate-lane, after #1146: a rework started `scripts/eval/swebench_run.py` — a full
SWE-bench run through the Mac's Podman, on the shared model allowance, because a review asked for "a measured
run"). The model key is in the session's environment, so the run is refused here, before it starts: a script under
a `scripts/eval/` folder run as the program (`python scripts/eval/swebench_run.py`, `python -m` on one) exits 126
with the lane's reason. Importing those modules stays allowed — the repository's tests do — and so does `--help`
alone, which starts nothing. Running one directly (`./scripts/eval/x.py`) is refused by the sandbox itself
(`harness.EVAL_ENTRY`), and any container it would start by the sandbox's container rules.

Then the next `sitecustomize` on sys.path, if any, runs as it would have without this one.
"""

import os
import sys

REASON = ("lane: {target} is an eval entry point, and a lane session never runs one (scripts/eval/*, "
          "scripts/eval.sh): an eval starts containers and spends the shared model allowance. If an acceptance "
          "check needs a measured run, say so in changes/<pr>.md and stop — the maintainer runs it.\n")


def _is_eval(path):
    full = os.path.realpath(os.path.abspath(path))
    parts = full.replace("\\", "/").split("/")
    return any(a == "scripts" and b == "eval" for a, b in zip(parts, parts[1:-1])) or full.endswith("/scripts/eval.sh")


def _module_file(module):
    """The file `python -m <module>` would run, looked up without importing anything: here the current folder is
    not on sys.path yet (-m puts it first later), so it is searched first."""
    parts = [p for p in module.split(".") if p]
    if not parts:
        return None
    for base in [os.getcwd(), *sys.path]:
        stem = os.path.join(base or os.getcwd(), *parts)
        for candidate in (stem + ".py", os.path.join(stem, "__main__.py")):
            if os.path.isfile(candidate):
                return candidate
    return None


def _target():
    """What this interpreter is about to run as its program: a script path, a module's file, or None."""
    args = list(getattr(sys, "orig_argv", [])[1:]) or None
    if args is None:  # before 3.10: only the script is known here, a module named by -m is not
        first = sys.argv[0] if sys.argv else ""
        return (first, sys.argv[1:]) if first not in ("", "-c", "-m", "-") else None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-c", "-"):
            return None
        if arg == "-m" or (arg.startswith("-m") and not arg.startswith("--")):
            module = args[i + 1] if arg == "-m" and i + 1 < len(args) else arg[2:]
            rest = args[i + 2:] if arg == "-m" else args[i + 1:]
            origin = _module_file(module)
            return (origin, rest) if origin else None
        if arg in ("-W", "-X", "-Q", "--check-hash-based-pycs"):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg, args[i + 1:]
    return None


def _guard():
    found = _target()
    if not found:
        return
    target, rest = found
    if _is_eval(target) and rest not in (["--help"], ["-h"]):
        sys.stderr.write(REASON.format(target=target))
        sys.stderr.flush()
        os._exit(126)


def _chain():
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        import importlib.machinery
        import importlib.util
        rest = [p for p in sys.path if os.path.abspath(p or ".") != here]
        spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
        if spec and spec.loader and spec.origin and os.path.abspath(spec.origin) != os.path.abspath(__file__):
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
    except Exception as exc:  # as site.py treats a failing sitecustomize: said, not fatal
        sys.stderr.write(f"Error in sitecustomize; set PYTHONVERBOSE for traceback:\n{type(exc).__name__}: {exc}\n")


_guard()
_chain()
