#!/usr/bin/env python3
"""Runs the runtime for wasm on the programs written by hand in wasm-runtime/programs.

usage: scripts/wasm-runtime.py [name...]

Assembles each program with `emela` (EMELA, or `emela` on PATH), runs the component in wasmtime
(EMELA_WASMTIME, or `wasmtime` on PATH), and compares the exit code, stdout and stderr. The programs print
`$live`, the number of objects that are not freed. Those of wasi.emel get a directory with the files of `prepare`.
"""
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time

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
    "texts": (0, "é b\ncé \n", "b\nc"),
    "random": (0, lines(1, 1, 1), ""),
    # Without a directory.
    "no_directory": (0, lines("FileSystemFailure", 0, 0), ""),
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
    "defect_replaced": (101, "1\n", "defect: the last one\n"),
    "defect_taken": (0, lines(99, 0, 0), ""),
    # The cases of text.emel that do not give what is expected come before `done`.
    "strings": (0, lines("done", 0), ""),
    "showing": (0, lines("done", 0), ""),
    "bytes": (0, lines("done", 0), ""),
    "integers": (0, lines("done", 0), ""),
    "parsing": (0, lines("done", 0), ""),
    "options": (0, lines("done", 0), ""),
    "shifts": (0, lines("done", 0), ""),
    "arrays": (0, lines("done", 0), ""),
    # Those of float_text.emel that are wrong come before their number; the hash is that of the C runtime.
    "float_to_string": (0, lines(0, 0), ""),
    "float_parse": (0, lines(0, 0), ""),
    "float_to_int": (0, lines(0, 0), ""),
    "float_defects": (0, lines(0, 0), ""),
    "fmod": (0, lines(0, 0), ""),
    "float_random": (0, lines(1020758487, 0, 0), ""),
    "graphemes": (0, lines(766, 0, 0), ""),
    "long_text": (0, lines(0, 0), ""),
}

# What `prepare` puts into files, and whether it is UTF-8.
GOOD = [b"\x7f\xc2\x80", b"\xdf\xbf", b"\xe0\xa0\x80", b"\xed\x9f\xbf\xee\x80\x80", b"\xf0\x90\x80\x80",
        b"\xf4\x8f\xbf\xbf"]
BAD = [b"\xff", b"12345678\x80", b"\xc1\xbf", b"\xc2", b"\xc2a", b"\xe0\x9f\xbf", b"\xed\xa0\x80", b"\xe3\x81",
       b"\xe3\x81a", b"\xf0\x8f\xbf\xbf", b"\xf4\x90\x80\x80", b"\xf5\x80\x80\x80", b"\xf0\x9f\x98", b"12345678" * 9 + b"\xc3"]
BIG = "".join(f"{n} 日本語 é\n" for n in range(20_000))
NAMES = ["C", "a", "a b", "a0", "aa", "b", "z", "é", "日本", "\U0001f600"]
MANY = sorted(f"file{n}" for n in range(1_000))

NOT_FOUND, DENIED, IS_DIRECTORY, NOT_DIRECTORY, NOT_EMPTY = (
    "FileNotFound", "FileAccessDenied", "IsADirectory", "NotADirectory", "DirectoryNotEmpty")
FAILURE = "FileSystemFailure"


def listed(names):
    return ["ok", *(f"- {name}" for name in names)]


# The lines that the programs with files print, one or more for each call.
FILES = {
    "reading": [
        "ok", "text", "ok", "ok", "in 日本", "ok", len(BIG.encode()), "ok", 4079, "ok", "text", "ok", "\ufeffbom",
        NOT_FOUND, NOT_FOUND, NOT_FOUND, IS_DIRECTORY, DENIED, NOT_FOUND, DENIED, DENIED, DENIED, NOT_FOUND,
        *(line for good in GOOD for line in ("ok", good.decode())),
        *["InvalidText"] * len(BAD),
        # Whether each exists, and is a directory.
        1, 0, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 1, 0, 0, 0, 0,
        0],
    "writing": [
        "ok", "ok", "one\n", "ok", "ok", "ok", "one\n二\n", "ok", "ok", "3", "ok", "ok", "ok", "ok", "added",
        "ok", "ok", "ok", 400_000,
        NOT_FOUND, NOT_FOUND, NOT_FOUND, IS_DIRECTORY, IS_DIRECTORY, DENIED, DENIED, DENIED, NOT_FOUND,
        0],
    "directories": [
        "ok", *listed(MANY), *listed(NAMES), NOT_FOUND, NOT_DIRECTORY, NOT_DIRECTORY, DENIED, DENIED, DENIED,
        "ok", "ok", "ok", "ok", *listed(["v", "w", "y"]), *listed(["z"]),
        NOT_DIRECTORY, NOT_DIRECTORY, DENIED, DENIED, "ok", NOT_FOUND, DENIED,
        0],
    "removing": [
        "ok", NOT_FOUND, NOT_EMPTY, "ok", 0, "ok", "ok", "ok", 1, NOT_FOUND, NOT_FOUND, DENIED, DENIED, DENIED,
        0],
    "copy": ["ok", 0],
    "files_again": [0, 0],
}

# What the files have after the program.
WRITTEN = {
    "writing": {"new.txt": "", "日本.txt": "added", "long.txt": "日本語\n" * 40_000, "secret.txt": "secret"},
    "copy": {"copy.txt": BIG},
    "files_again": {"again.txt": "a.txt"},
    "removing": {"names/a": "a"},
}


def prepare(root):
    """The directory `work` for a program, and what is next to it."""
    work = root / "work"
    for directory in ["日本", "none", "many", "names", "closed"]:
        (work / directory).mkdir(parents=True)
    texts = {
        "../a": "outside", "a.txt": "text", "empty.txt": "", "日本/語.txt": "in 日本", "big.txt": BIG,
        "exact.txt": "x" * 4079, "bom.txt": "\ufeffbom", "secret.txt": "secret",
        **{f"many/{name}": "" for name in MANY}, **{f"names/{name}": name for name in NAMES},
    }
    for path, text in texts.items():
        (work / path).write_bytes(text.encode())
    for kind, all_bytes in {"good": GOOD, "bad": BAD}.items():
        for n, content in enumerate(all_bytes):
            (work / f"{kind}{n}").write_bytes(content)
    for link, target in {"link": "a.txt", "dangling": "nothing", "out": "../a", "to_names": "names"}.items():
        (work / link).symlink_to(target)
    (work / "secret.txt").chmod(0)
    (work / "closed").chmod(0)
    return work


def files(name):
    """The program works on the files of `prepare` as it should."""
    with tempfile.TemporaryDirectory() as root:
        work = prepare(pathlib.Path(root))
        try:
            actual = run(name, ["--dir", str(work)], capture_output=True)
        finally:
            (work / "secret.txt").chmod(0o600)
            (work / "closed").chmod(0o700)
        wanted = (0, lines(*FILES[name]), "")
        if actual != wanted:
            return difference(wanted, actual)
        for path, text in WRITTEN.get(name, {}).items():
            if (got := (work / path).read_bytes().decode()) != text:
                return f"{path}: expected {text!r:.100}, got {got!r:.100}"


def difference(wanted, actual):
    (code, out, err), (got_code, got_out, got_err) = wanted, actual
    pairs = zip([*out.split("\n"), None], [*got_out.split("\n"), None])
    at = next((f"line {n + 1}: expected {a!r:.100}, got {b!r:.100}" for n, (a, b) in enumerate(pairs) if a != b), "")
    return f"expected code {code}, got {got_code}; {at}; stderr {got_err!r:.300}"


def arguments():
    """The program gets its arguments without its own name."""
    for args in [], ["one"], ["", "日本 語", "-x", "a\nb"]:
        wanted = (0, lines(len(args), *(f"={arg}" for arg in ["", *args, ""]), 0), "")
        if (actual := run("arguments", after=args, capture_output=True)) != wanted:
            return f"expected {wanted!r}\n  got {actual!r:.300}"


def environment():
    """Variables that are set, empty and missing. The first that a program looks at can be missing."""
    variables = {"GRAFT_AB": "ab", "GRAFT_A": "a 日本", "GRAFT_EMPTY": "", "GRAFT_日本": "語=x"}
    names = ["GRAFT_A", "GRAFT_EMPTY", "GRAFT_日本", "GRAFT_", "GRAFT_AB", "GRAFT_MISSING", ""]
    for given in {}, variables:
        options = [word for name, value in given.items() for word in ("--env", f"{name}={value}")]
        results = [line for name in names for line in (int(name in given), given.get(name, ""))]
        wanted = (0, lines(*results, 0), "")
        if (actual := run("environment", options, capture_output=True)) != wanted:
            return f"expected {wanted!r}\n  got {actual!r:.300}"


def clock():
    """The time is that of this machine."""
    before = time.time_ns() // 1_000_000
    code, out, err = run("time", capture_output=True)
    after = time.time_ns() // 1_000_000
    seconds, rest = map(int, out.split() if code == 0 else (0, 0))
    if not before <= seconds * 1000 + rest <= after:
        return f"got {(code, out, err)!r} from {before} to {after}"


def waits():
    """Timers end in their order, whatever is written meanwhile, and a cancelled one is not waited for."""
    # Started, twice; no event; each event with its handle and status; cancelled; the last timer.
    wanted = (0, lines(1, 1, 0, 1, 1, 2, "x" * 1_000_000, 1, 1, 2, 1, 4, 1, 1, 2, 0), "text\ntext\n")
    started = time.monotonic()
    actual = run("waits", capture_output=True)
    if actual != wanted:
        return difference(wanted, actual)
    if not 0.06 <= (taken := time.monotonic() - started) < 15:
        return f"took {taken} s"


def command(name, options=(), after=()):
    return [WASMTIME, "run", "-S", "p3=y", *options, str(OUT / f"{name}.wat"), *after]


def run(name, wasmtime=(), after=(), **options):
    done = subprocess.run(command(name, wasmtime, after), stdin=subprocess.DEVNULL, timeout=TIMEOUT, **options)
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
    checks |= {f.__name__: f for f in [arguments, environment, clock, waits]}
    checks |= {name: lambda name=name: files(name) for name in FILES}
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
