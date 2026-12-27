#!/usr/bin/env python3
"""Runs the runtime for wasm on the programs written by hand in wasm-runtime/programs.

usage: scripts/wasm-runtime.py [name...]

Assembles each program with `emela` (EMELA, or `emela` on PATH), runs the component in wasmtime
(EMELA_WASMTIME, or `wasmtime` on PATH), and compares the exit code, stdout and stderr. The programs print
`$live`, the number of objects that are not freed.
"""
import os
import pathlib
import signal
import subprocess
import sys
import threading

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROGRAMS = ROOT / "wasm-runtime/programs"
OUT = PROGRAMS / "target/wat"
EMELA = os.environ.get("EMELA", "emela")
WASMTIME = os.environ.get("EMELA_WASMTIME") or "wasmtime"
TIMEOUT = 20

TEXT = 'to stdout\n\n"quotes" \\ back\ttab 日本語 \u202e\0.\n'


def lines(*values):
    return "".join(f"{v}\n" for v in values)


# name: (exit code, stdout, stderr)
EXPECTED = {
    "silent": (0, "", ""),
    "whole_runtime": (0, "", ""),
    "output": (0, TEXT, "to stderr\n"),
    "output_exit_0": (0, TEXT, "to stderr\n"),
    "output_exit_42": (42, TEXT, "to stderr\n"),
    "long_line": (0, "x" * 1_000_000 + "\n0\n", ""),
    # Two objects, a third that shares both, one reference less, none left; then an object with one
    # inside twice, and none left.
    "balance": (0, lines(2, 3, 3, 0, 2, 0), ""),
    # All the cells, none left, no memory needed for as many again, none left.
    "long_list": (0, lines(1_000_000, 0, 0, 0), ""),
    # The same block for the same size, class and class again; another one for another size.
    "reuse": (0, lines(1, 1, 0, 1, 1, 0, 1, 1), ""),
    "statics": (0, lines(0, 0, 0, 0, "text"), ""),
    "sizes": (0, lines(0, 1), ""),
    "churn": (0, lines(0, 0, 1), ""),
    "defect": (101, "before\n", "defect: 12345\n"),
    "defect_replaced": (101, "0\n", "defect: the last one\n"),
    "defect_taken": (0, lines(99, 0, 0), ""),
}


def command(name):
    return [WASMTIME, "run", "-S", "p3=y", str(OUT / f"{name}.wat")]


def run(name, **options):
    done = subprocess.run(command(name), stdin=subprocess.DEVNULL, timeout=TIMEOUT, **options)
    decode = lambda out: None if out is None else out.decode("utf-8", "replace")
    return done.returncode, decode(done.stdout), decode(done.stderr)


def expected(name):
    actual = run(name, capture_output=True)
    return None if actual == EXPECTED[name] else f"expected {EXPECTED[name]!r:.300}\n  got {actual!r:.300}"


def same_order():
    """What is written to both outputs in turn arrives in that order."""
    _, out, _ = run("output", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return None if out.startswith("to stdout\nto stderr\n\n") else f"got {out!r}"


def out_of_memory():
    """The program ends with a trap, after one line."""
    code, out, err = run("out_of_memory", capture_output=True)
    if code != 0 and out == "" and err.startswith("emela: out of memory\n") and "unreachable" in err:
        return None
    return f"got {(code, out, err)!r}"


def closed_stdout():
    """The program ends when nobody reads its standard output any more."""
    process = subprocess.Popen(
        command("endless"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    # Reading the pipes has no timeout of its own.
    timer = threading.Timer(TIMEOUT, process.kill)
    timer.start()
    try:
        first = process.stdout.readline(100)
        process.stdout.close()
        err = process.stderr.read()
        code = process.wait()
    finally:
        timer.cancel()
        process.kill()
        process.wait()
        process.stderr.close()
    return None if (first, code, err) == (b"line\n", 141, b"") else f"got {(first, code, err)!r}"


def closed_stderr():
    """The program goes on when nobody reads its standard error."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        code, out, _ = run("output_exit_42", stdout=subprocess.PIPE, stderr=writer)
    finally:
        os.close(writer)
    return None if (code, out) == (42, TEXT) else f"got {(code, out)!r}"


def main():
    # Stopping the script stops the program it runs: as an exception, SIGTERM and SIGALRM reach the code
    # that kills it.
    for stop in (signal.SIGTERM, signal.SIGALRM):
        signal.signal(stop, lambda number, _: sys.exit(128 + number))
    checks = {name: lambda name=name: expected(name) for name in EXPECTED}
    checks |= {f.__name__: f for f in [same_order, out_of_memory, closed_stdout, closed_stderr]}
    chosen = sys.argv[1:] or list(checks)
    if unknown := [name for name in chosen if name not in checks]:
        sys.exit(f"no program {', '.join(unknown)}; there are {', '.join(checks)}")
    OUT.mkdir(parents=True, exist_ok=True)
    built = subprocess.run([EMELA, "run", str(PROGRAMS), "--", str(OUT)], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=120)
    if built.returncode != 0:
        sys.exit(f"cannot assemble the programs\n{built.stdout}{built.stderr}")
    failed = 0
    for name in chosen:
        try:
            problem = checks[name]()
        except subprocess.TimeoutExpired:
            problem = f"no end after {TIMEOUT} s"
        failed += problem is not None
        print(f"ok    {name}" if problem is None else f"FAIL  {name}\n  {problem}")
    print(f"{len(chosen) - failed} of {len(chosen)} ok")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
