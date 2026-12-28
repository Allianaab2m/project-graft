#!/usr/bin/env python3
"""Compares Graft with `emela` on an emela checkout, and on programs made from it.

usage: scripts/compare.py <checkout> [stage...] [options]

Stages (all but `mutants` and `reflow` by default):
  syntax    the diagnostics of the lexer, the parser and validation, on every .emel file
  fmt       the formatted text, on every .emel file
  check     every diagnostic (code, place, message, help, note), on the programs, the projects, the
            code in the tests of the checkout (Rust strings) and in its Markdown
  run       the exit code, stdout and stderr of the JS that each builds, for what `emela` accepts
  run-native  the same for native: the C of Graft is run with the leak check of the runtime, and once more
            with a check of memory: AddressSanitizer, or Guard Malloc on a Mac where that does not work. Programs that Graft cannot build for native yet are not compared
  run-wasm  the same for wasm: the WAT of Graft is run in wasmtime (EMELA_WASMTIME, or `wasmtime` on PATH), once
            as it is and once with checks of memory (`graft build --target wasm --checked`)
  types     the types in the Core IR for native and wasm (`graft types`), on what `check` accepts; there is
            nothing of `emela` to compare with
  low       the same for the low IR (`graft low`), after each of its passes
  selfhost  Graft built by Graft: the JS build and what it builds itself are the same
  selfhost-native  the same for native: the C of Graft, and the C that Graft makes when built from it
  selfhost-wasm  the same for wasm: Graft, run in wasmtime, builds itself
  mutants   `syntax` on files broken at random (--count, --seed)
  reflow    `fmt` on files with whitespace moved and names stretched at random

The reference is the `emela` command (ORACLE, or `emela` on PATH). Its answers are kept in
target/compare and used again for the same input. Graft is built for JS first; GRAFT=<path> uses a native
build of it instead, which is faster.

options:
  -j N         processes at a time (default: a third of the CPUs)
  --only TEXT  only the inputs whose path contains TEXT
  --shard K/N  only the K-th of N parts of the inputs (K from 1): the N parts together are all of them
  --show N     how many differences to print (default 12)
  --count N, --seed N   for the random stages (default 500, 1)
"""
import collections
import concurrent.futures as futures
import difflib
import hashlib
import json
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORK = ROOT / "target/compare"
# Sources made here are checked as single files, so they are not under a directory with a `Pome.toml`: there
# both compilers only answer that the file is outside `src` (E2006).
INPUTS = pathlib.Path(tempfile.gettempdir()).resolve() / "graft-compare"
EMELA = os.path.realpath(shutil.which(os.environ.get("ORACLE", "emela")) or sys.exit("no `emela`"))
VERSION = subprocess.run([EMELA, "--version"], capture_output=True, text=True).stdout.strip()
# Frames of the stack are bigger in Node than what the lists of a program need.
NODE = ["node", "--stack-size=8000"]
SYNTAX = re.compile(r"E1\d{3}|W1\d{3}|E5005")
# Reported with syntax codes by later stages.
NOT_SYNTAX = ("is an experimental operator", "only built-in effects may declare")
KNOWN = ROOT / "scripts/known-differences.txt"


class Options:
    checkout = None
    jobs = max(2, (os.cpu_count() or 4) // 3)
    only = ""
    shard = (1, 1)
    show = 12
    count = 500
    seed = 1


# ---------------------------------------------------------------------------------------------
# Running

def run(command, cwd=None, timeout=120, env=None):
    try:
        p = subprocess.run([str(c) for c in command], capture_output=True, cwd=cwd, timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout.decode("utf8", "replace"), p.stderr.decode("utf8", "replace")
    except subprocess.TimeoutExpired:
        return "timeout", "", ""


def each(f, items):
    with futures.ThreadPoolExecutor(Options.jobs) as pool:
        return list(pool.map(f, items))


def digest(*parts):
    h = hashlib.sha1()
    for part in parts:
        h.update(part if isinstance(part, bytes) else str(part).encode())
        h.update(b"\0")
    return h.hexdigest()[:20]


def content(path):
    """What the answer for `path` depends on."""
    path = pathlib.Path(path)
    if path.is_file():
        return path.read_bytes()
    files = [p for p in sorted(path.rglob("*")) if p.suffix in (".emel", ".toml", ".mjs", ".c", ".h")
             and not {"target", "node_modules"} & set(p.relative_to(path).parts)]
    return b"\0".join(str(p).encode() + b"\0" + p.read_bytes() for p in files)


def remembered(kind, path, f):
    """`f()`, or what it gave before for the same input and version of the reference."""
    file = WORK / "reference" / f"{kind}-{digest(VERSION, path, content(path))}.json"
    if file.exists():
        return json.loads(file.read_text())
    value = f()
    # A program that did not end may end the next time, when the machine has less to do.
    if isinstance(value, list) and value[:1] == ["timeout"]:
        return value
    file.parent.mkdir(parents=True, exist_ok=True)
    part = file.with_suffix(f".{os.getpid()}")
    part.write_text(json.dumps(value))
    part.replace(file)
    return value


def listed(name, paths):
    file = WORK / f"{name}-{os.getpid()}.txt"
    file.write_text("".join(f"{p}\n" for p in paths))
    return file


# ---------------------------------------------------------------------------------------------
# Inputs

def outside_target(paths):
    return [p for p in sorted(paths) if not {"target", "node_modules"} & set(p.parts)]


def sources(checkout):
    return outside_target(checkout.rglob("*.emel"))


def projects(checkout):
    return [p.parent for p in outside_target(checkout.rglob("Pome.toml"))]


ITEM = re.compile(r"^\s*(?:pub |opaque |suspend |pure |@\w+.*\n\s*)*"
                  r"(?:fn|type|enum|error|const|effect|handler|layer|trait|impl|import)\b", re.M)
SKIPPED_CRATES = {"emela-lsp", "emela-syntax", "emela-fmt", "emela-pome"}


def embedded(checkout):
    """The Emela code in the string literals of the Rust sources and in Markdown, a file each."""
    found = {}

    def add(text):
        if not ITEM.search(text):
            return
        lines = text.split("\n")
        indent = min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
        text = "\n".join(l[indent:] for l in lines).strip("\n") + "\n"
        path = INPUTS / "embedded" / digest(text)[:10] / "main.emel"
        if path not in found:
            found[path] = True
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)

    for file in outside_target(checkout.glob("crates/*/**/*.rs")):
        if file.relative_to(checkout).parts[1] in SKIPPED_CRATES:
            continue
        rust = file.read_text()
        for m in re.finditer(r'r(#*)"(.*?)"\1', rust, re.S):
            add(m.group(2))
        for m in re.finditer(r'(?<![r#\w])"((?:[^"\\]|\\.|\\\n)*)"', rust):
            text = re.sub(r"\\\n\s*", "", m.group(1))
            for escaped, plain in (("\\n", "\n"), ("\\t", "\t"), ('\\"', '"'), ("\\\\", "\\")):
                text = text.replace(escaped, plain)
            if "{}" not in text and "`" not in text:
                add(text)
    for file in outside_target(checkout.rglob("*.md")):
        for m in re.finditer(r"^```emela[^\n]*\n(.*?)^```", file.read_text(), re.S | re.M):
            add(m.group(1))
    return list(found)


def programs(checkout):
    """The projects, the files that are in none and are not of the bundled library, the embedded code,
    and the inputs of this repository."""
    dirs = projects(checkout)
    alone = [p for p in sources(checkout)
             if not any(d in p.parents for d in dirs) and "lib" not in p.parts]
    own = [ROOT] + [p.parent for p in outside_target((ROOT / "test_data").rglob("Pome.toml"))]
    return dirs + alone + embedded(checkout) + own


# ---------------------------------------------------------------------------------------------
# Random inputs

PIECES = ["{", "}", "(", ")", "[", "]", "|", "||", ",", "\n", "=", "->", "<-", "fn ", "match ", "@",
          "..", ":", "\"", "#{", "derive ", "fails ", "uses ", "pub ", "if ", "else ", "!", "?",
          "for ", "loop ", "break ", "handler ", "layer ", "with ",
          "\\", "\\u{", "\\u{D800}", "\\q", "\"\"\"", "\"\"\"\n", "&", "$", "0x", "1e", "Ab_c", "\r"]
KEYWORDS = set("""fn type enum error const trait impl effect handler layer import pub opaque suspend if
else match where fail escape use with assert loop for break self as fails uses derive of init release by
pure ensure instead implements default var return while let mut in do try catch throw async defer macro mod
js wasm c external intrinsic""".split())


def mutate(rng, text):
    """Breaks the text: a line or a few characters gone, a token more, two lines swapped."""
    kind = rng.randrange(4)
    lines = text.split("\n")
    at = rng.randrange(len(text) + 1)
    if kind == 0 and len(lines) > 1:
        del lines[rng.randrange(len(lines))]
        return "\n".join(lines)
    if kind == 1:
        return text[:at] + text[at + rng.randrange(1, 12):]
    if kind == 2:
        return text[:at] + rng.choice(PIECES) + text[at:]
    if len(lines) > 2:
        i = rng.randrange(len(lines) - 1)
        lines[i], lines[i + 1] = lines[i + 1], lines[i]
    return "\n".join(lines)


def reflow(rng, text):
    """Moves whitespace, mostly keeping the program valid."""
    kind = rng.randrange(4)
    lines = text.split("\n")
    i = rng.randrange(len(lines))
    if kind == 0:
        line = lines[i]
        spots = [k for k, c in enumerate(line) if c in ",([{"]
        if spots:
            k = rng.choice(spots) + 1
            lines[i] = line[:k] + "\n" + " " * rng.randrange(8) + line[k:].lstrip()
    elif kind == 1 and i + 1 < len(lines):
        lines[i] = lines[i] + " " + lines.pop(i + 1).lstrip()
    elif kind == 2:
        lines[i] = " " * rng.randrange(12) + lines[i].lstrip()
    else:
        lines[i] = lines[i].replace(" ", "  ", 1)
    return "\n".join(lines)


def stretch(rng, text):
    """Makes some names longer, so that lines break elsewhere."""
    words = sorted(set(re.findall(r"(?<![\w#\\{\"])[a-z][a-z_0-9]*\b", text)) - KEYWORDS)
    for word in rng.sample(words, min(len(words), rng.randrange(0, 12))):
        text = re.sub(rf'(?<![\w"\\]){word}\b', word + "_" + "x" * rng.randrange(5, 45), text)
    return text


def random_inputs(checkout, name, change):
    rng = random.Random(Options.seed)
    files = sources(checkout)
    out = INPUTS / f"{name}-{Options.seed}"
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for k in range(Options.count):
        path = out / f"{name}_{k}.emel"
        with open(rng.choice(files), newline="") as f:
            text = change(rng, f.read())
        with open(path, "w", newline="") as f:
            f.write(text)
        paths.append(path)
    return paths


def broken(rng, text):
    # A piece of a file, so that errors do not hide behind each other.
    lines = text.split("\n")
    start = rng.randrange(len(lines))
    text = "\n".join(lines[start:start + rng.randrange(5, 60)])
    for _ in range(rng.randrange(1, 4)):
        text = mutate(rng, text)
    return text


def moved(rng, text):
    text = stretch(rng, text)
    for _ in range(rng.randrange(0, 25)):
        text = reflow(rng, text)
    return text


# ---------------------------------------------------------------------------------------------
# Diagnostics: (code, file, start, end, message, help, note)

def reference_diagnostics(path):
    def ask():
        try:
            return json.loads(run([EMELA, "compiler", "check", path])[1])["diagnostics"]
        except (ValueError, KeyError):
            return None
    found = remembered("check", path, ask)
    if found is None:
        return None
    offsets = {}

    def offset(file, at):
        if file not in offsets:
            with open(file, newline="") as f:
                lines = f.read().split("\n")
            starts = [0]
            for line in lines:
                starts.append(starts[-1] + len(line.encode()) + 1)
            offsets[file] = lines + [""], starts
        lines, starts = offsets[file]
        return starts[at["line"] - 1] + len(lines[at["line"] - 1][:at["column"] - 1].encode())

    out = []
    for d in found:
        where = d["location"] or {}
        file = where.get("path") or ""
        start = end = -1
        if where.get("start") and (on_disk := bundled(file)):
            start, end = offset(on_disk, where["start"]), offset(on_disk, where["end"])
        notes = d["notes"]
        helps = [n.removeprefix("help: ") for n in notes if n.startswith("help: ")]
        rest = [n.removeprefix("note: ") for n in notes if not n.startswith("help: ")]
        out.append((d["code"] or "", real(file), start, end, d["message"],
                    helps[0] if helps else "", rest[0] if rest else ""))
    return out


def bundled(file):
    """The file to read for `<core>/list.emel`, or `file` itself; None if there is none."""
    lib = Options.checkout / "crates/emela-core/lib"
    name = file.removeprefix("<core>/")
    places = [lib / name, lib / "core" / name] if name != file else [file]
    return next((p for p in places if os.path.exists(p)), None)


def real(path):
    return os.path.realpath(path) if path else ""


def graft_diagnostics(graft, checkout, paths):
    """By path. The inputs are shared out between processes."""
    def part(k):
        file = listed(f"check{k}", paths[k::Options.jobs])
        code, out, err = run([*graft, "diagnostics", file, checkout / "crates/emela-core/lib"], timeout=900)
        if code != 0:
            print(f"graft failed ({code}): {err[-900:]}")
        return out
    found = collections.defaultdict(list)
    for out in each(part, range(Options.jobs)):
        path = None
        for line in out.split("\n"):
            if line.startswith("## "):
                path = line[3:]
                found[path] = []
            elif line:
                _, code, file, start, end, message, help_, note = line.split("\t")
                texts = [t.replace("\\n", "\n") for t in (message, help_, note)]
                found[path].append((code, real(file), int(start), int(end), *texts))
    return found


def graft_syntax(graft, paths):
    def part(k):
        code, out, err = run([*graft, "diag", listed(f"syntax{k}", paths[k::Options.jobs])], timeout=900)
        if code != 0:
            print(f"graft failed ({code}): {err[-900:]}")
        return out
    found = {str(p): [] for p in paths}
    for out in each(part, range(Options.jobs)):
        for line in filter(None, out.split("\n")):
            path, code, start, end, message, help_ = line.split("\t")
            found[path].append((code, real(path), int(start), int(end), message, help_, ""))
    return found


def comparable(d):
    # Of names as near as each other, which one is suggested depends on a hash order.
    code, file, start, end, message, help_, note = d
    return code, file, start, end, message, "" if help_.startswith("did you mean") else help_, note


def without_note(d):
    return *d[:6], ""


def compare_diagnostics(report, paths, mine, keep=lambda d, path: True, part=lambda d: d):
    for path, theirs in zip(paths, each(reference_diagnostics, paths)):
        if theirs is None or str(path) not in mine:
            report.skip(path)
            continue
        a = collections.Counter(comparable(part(d)) for d in theirs if keep(d, path))
        b = collections.Counter(comparable(part(d)) for d in mine[str(path)] if keep(d, path))
        lines = [f"{name} {d[0]} {os.path.basename(d[1])}:{d[2]}..{d[3]} {' | '.join(filter(None, d[4:]))[:200]}"
                 for name, more in (("emela", a - b), ("graft", b - a)) for d in sorted(more)[:5]]
        report.add(path, lines)


def is_syntax(d, path):
    return bool(SYNTAX.fullmatch(d[0])) and d[2] >= 0 and d[1] == real(path) \
        and not any(t in d[4] for t in NOT_SYNTAX)


# ---------------------------------------------------------------------------------------------
# Stages

class Report:
    def __init__(self, stage, checkout):
        self.stage, self.checkout = stage, checkout
        self.same = self.differ = self.skipped = self.known = 0
        lines = [l.split(None, 2) for l in KNOWN.read_text().split("\n") if l and not l.startswith("#")]
        self.expected = {l[1] for l in lines if l[0] == stage}

    def name(self, path):
        path = pathlib.Path(path)
        for base in (self.checkout, INPUTS, WORK, ROOT):
            if path.is_relative_to(base):
                return str(path.relative_to(base))
        return str(path)

    def skip(self, _):
        self.skipped += 1

    def add(self, path, differences):
        if not differences:
            self.same += 1
        elif self.name(path) in self.expected:
            self.known += 1
        else:
            self.differ += 1
            if self.differ <= Options.show:
                print(f"DIFFERS {path}")
                for line in differences:
                    print(f"    {line}")

    def end(self):
        print(f"{self.stage}: {self.same} the same, {self.differ} differ, {self.known} known differences, "
              f"{self.skipped} not compared", flush=True)
        return self.differ == 0


def syntax(graft, report, paths):
    # `graft diag` has no notes: `check` compares them.
    compare_diagnostics(report, paths, graft_syntax(graft, paths), is_syntax, without_note)


def fmt(graft, report, paths):
    out = WORK / "formatted"
    out.mkdir(parents=True, exist_ok=True)
    code, _, err = run([*graft, "format", listed("fmt", paths), out], timeout=900)
    if code != 0:
        print(f"graft failed ({code}): {err[-900:]}")

    def reference(path):
        def ask():
            # In a project of its own: `emela fmt` writes the file.
            home = WORK / "fmt" / digest(path)
            (home / "src").mkdir(parents=True, exist_ok=True)
            (home / "Pome.toml").touch()
            copy = home / "src/file.emel"
            shutil.copyfile(path, copy)
            failed = run([EMELA, "fmt", copy])[0] != 0
            with open(copy, newline="") as f:
                return "error\n" if failed else f.read()
        return remembered("fmt", path, ask)

    for i, (path, theirs) in enumerate(zip(paths, each(reference, paths))):
        with open(out / f"f{i}.emel", newline="") as f:
            mine = f.read()
        diff = difflib.unified_diff(theirs.split("\n"), mine.split("\n"), "emela", "graft", n=1, lineterm="")
        report.add(path, list(diff)[2:14])


def check(graft, report, paths):
    compare_diagnostics(report, paths, graft_diagnostics(graft, report.checkout, paths))


def runtime(checkout):
    return checkout / "crates/emela-core/lib", checkout / "crates/emela-codegen-js/src/runtime.mjs"


def run_programs(graft, report, paths):
    def behaviour(out):
        # In an empty directory, as a program may keep files where it runs.
        with tempfile.TemporaryDirectory() as empty:
            code, stdout, stderr = run(["node", out / "main.mjs"], cwd=empty, timeout=20)
        # The stack of an error names the files and lines of each build.
        stderr = re.sub(r"\n    at .*", "", stderr.replace(str(out), "OUT"))
        stderr = re.sub(r"(file://)?[^\s()]*?OUT/[^\s()]*", "OUT", stderr)
        return [code, stdout.replace(str(out), "OUT"), stderr]

    def built(path):
        out = WORK / "run/emela" / digest(path)
        out.mkdir(parents=True, exist_ok=True)
        code = run([EMELA, "build", "--target", "js", "--out-dir", out, path])[0]
        return out if code == 0 and (out / "main.mjs").exists() else None

    def reference(path):
        def ask():
            out = built(path)
            return out and behaviour(out)
        return remembered("run", path, ask)

    def one(path):
        theirs = reference(path)
        if theirs is None:
            return None
        out = WORK / "run/graft" / digest(path)
        out.mkdir(parents=True, exist_ok=True)
        code, _, err = run([*graft, "build", path, *runtime(report.checkout), out])
        if code != 0:
            return [f"graft does not build it: {line}" for line in err.split("\n")[:5]]
        names = ("exit code", "stdout", "stderr")
        found = [f"{n}: emela {a!r:.300}, graft {b!r:.300}"
                 for n, a, b in zip(names, theirs, behaviour(out)) if a != b]
        # The clock, random numbers and the like: what `emela` builds does not do the same twice either.
        # Its answer may be from an earlier run, so it is built again.
        again = built(path) if found else None
        if again and behaviour(again) != theirs:
            return None
        return found

    has_main = [p for p in paths if p != ROOT and
                (p.is_dir() and (p / "src/main.emel").exists() or p.is_file() and "fn main" in p.read_text())]
    for path, found in zip(has_main, each(one, has_main)):
        if found is None:
            report.skip(path)
        else:
            report.add(path, found)


CC_FLAGS = ["-std=c11", "-ffp-contract=off", "-fno-strict-aliasing", "-pthread", "-I."]
GUARD_MALLOC = "/usr/lib/libgmalloc.dylib"
# With `EM_ASAN` the runtime tells AddressSanitizer about the objects that it keeps to use again.
NO_ASAN = """#include <stddef.h>
void __asan_poison_memory_region(void const volatile *p, size_t n) { (void)p; (void)n; }
void __asan_unpoison_memory_region(void const volatile *p, size_t n) { (void)p; (void)n; }
"""


# One of the programs makes a list of 2^31 elements: without a limit it takes the memory of the whole machine, and
# Linux then stops this script. A Mac has no such limit.
MEMORY = 8 << 30
LIMITED = ["prlimit", f"--as={MEMORY}"] if shutil.which("prlimit") else []


def memory_check(home):
    """The flags and the environment that find a wrong use of memory. Without them, None."""
    probe = home / "probe.c"
    probe.write_text("int main(void) { return 0; }\n")
    if (run(["cc", "-fsanitize=address", probe, "-o", home / "probe"])[0] == 0
            and run([home / "probe"], timeout=10)[0] == 0):
        # AddressSanitizer reserves more addresses than `prlimit` would allow.
        return ["-g", "-fsanitize=address"], {"ASAN_OPTIONS": f"hard_rss_limit_mb={MEMORY >> 20}"}
    if os.path.exists(GUARD_MALLOC):
        (home / "no_asan.c").write_text(NO_ASAN)
        return ["-DEM_ASAN=1", home / "no_asan.c"], {"DYLD_INSERT_LIBRARIES": GUARD_MALLOC}
    print("run-native: no AddressSanitizer here, so the use of memory is not checked")
    return None


def run_native(graft, report, paths):
    lib, c_runtime = report.checkout / "crates/emela-core/lib", report.checkout / "crates/emela-codegen-c/src"
    home = WORK / "run-native"
    home.mkdir(parents=True, exist_ok=True)
    # The runtime is compiled once for each compiler, not with every program.
    whole = "\n".join((c_runtime / n).read_text() for n in
                      ("emela_runtime.c", "emela_unicode_tables.c", "emela_unicode.c"))
    (home / "emela_runtime.c").write_text(whole)
    # An object that is kept for the next of its size looks as if it were in use, so nothing is kept in the check.
    is_kept = re.compile(r"(static [a-z ]*bool em_binned\([^)]*\) \{)")
    if not is_kept.search(whole):
        sys.exit("the C runtime has no `em_binned`: see how it reuses objects now")
    (home / "checked_runtime.c").write_text(is_kept.sub(r"\1 if (1) return false;", whole))
    check = memory_check(home)
    objects = {}
    for name, flags in (("plain", []), *([("checked", check[0])] if check else [])):
        objects[name] = home / f"runtime-{name}.o"
        flags = [f for f in flags if not str(f).endswith(".c")]
        code, _, err = run(["cc", *CC_FLAGS, "-O1", *flags, "-I", c_runtime, "-c", home / ("checked_runtime.c" if name == "checked" else "emela_runtime.c"),
                            "-o", objects[name]])
        if code != 0:
            sys.exit(f"the C runtime does not compile: {err[-900:]}")
    cc = home / "cc.py"
    cc.write_text(f"""#!{sys.executable}
import os, sys
os.execvp("cc", ["cc", *({str(objects['plain'])!r} if a.endswith("emela_runtime.c") else a for a in sys.argv[1:])])
""")
    cc.chmod(0o755)
    environment = {**os.environ, "EMELA_CC": str(cc), "EMELA_CC_ARGS": "-O0"}
    leaks = {**os.environ, "EMELA_LEAK_CHECK": "1"}

    def compiled(out, name, flags):
        files = [objects[name] if f == "emela_runtime.c" else f for f in (out / "sources").read_text().split("\n") if f]
        code, _, err = run(["cc", *CC_FLAGS, "-O1", *files, *flags, "-lm", "-o", "main"], cwd=out)
        return [] if code == 0 else [f"the C does not compile: {l}" for l in err.split("\n") if "error" in l][:5]

    def behaviour(out, env=None, limited=LIMITED):
        with tempfile.TemporaryDirectory() as empty:
            code, stdout, stderr = run([*limited, out / "main"], cwd=empty, timeout=20, env=env)
        return [code, stdout.replace(str(out), "OUT"), stderr.replace(str(out), "OUT")]

    def built(path):
        out = home / "emela" / digest(path)
        out.mkdir(parents=True, exist_ok=True)
        code = run([EMELA, "build", "--target", "native", "--out-dir", out, path], env=environment)[0]
        return out if code == 0 and (out / "main").exists() else None

    def reference(path):
        def ask():
            out = built(path)
            return out and behaviour(out)
        return remembered("run-native", path, ask)

    def one(path):
        theirs = reference(path)
        # Without optimizations the reference may not end where a loop is all that there is.
        if theirs is None or theirs[0] == "timeout":
            return None
        out = home / "graft" / digest(path)
        out.mkdir(parents=True, exist_ok=True)
        code, _, err = run([*graft, "build", "--target", "native", path, lib, c_runtime, out])
        if code != 0:
            if "for native yet" in err:
                return None
            return [f"graft does not build it: {line}" for line in err.split("\n")[:5]]
        failed = compiled(out, "plain", [])
        if failed:
            return failed
        names = ("exit code", "stdout", "stderr")
        found = [f"{n}: emela {a!r:.300}, graft {b!r:.600}"
                 for n, a, b in zip(names, theirs, behaviour(out, leaks)) if a != b]
        again = built(path) if found else None
        if again and behaviour(again) != theirs:
            return None
        # A program that is stopped by a signal for `emela` too runs out of stack.
        if not found and check and theirs[0] >= 0:
            failed = compiled(out, "checked", check[0])
            if failed:
                return failed
            # What is slow or needs much memory may not end here, which is no mistake.
            code, _, stderr = behaviour(out, {**os.environ, **check[1]}, [])
            if "rss limit exhausted" in stderr:
                return []
            if isinstance(code, int) and code < 0 or "AddressSanitizer" in stderr:
                found = [f"memory is used wrongly ({code}): {stderr[-900:]}"]
        return found

    has_main = [p for p in paths if p != ROOT and
                (p.is_dir() and (p / "src/main.emel").exists() or p.is_file() and "fn main" in p.read_text())]
    for path, found in zip(has_main, each(one, has_main)):
        if found is None:
            report.skip(path)
        else:
            report.add(path, found)


WASMTIME = os.environ.get("EMELA_WASMTIME") or "wasmtime"


def run_wasm(graft, report, paths):
    lib = report.checkout / "crates/emela-core/lib"
    home = WORK / "run-wasm"
    home.mkdir(parents=True, exist_ok=True)

    def behaviour(file):
        with tempfile.TemporaryDirectory() as empty:
            code, stdout, stderr = run([WASMTIME, "run", "-S", "p3=y", file], cwd=empty, timeout=30)
        # A trap names the functions around it.
        trapped = isinstance(code, int) and "wasm trap" in stderr
        return ["trap" if trapped else code, stdout, "" if trapped else stderr]

    def built(path):
        out = home / "emela" / digest(path)
        out.mkdir(parents=True, exist_ok=True)
        code = run([EMELA, "build", "--target", "wasm", "--out-dir", out, path])[0]
        return out / "main.wasm" if code == 0 and (out / "main.wasm").exists() else None

    def reference(path):
        def ask():
            file = built(path)
            return file and behaviour(file)
        return remembered("run-wasm", path, ask)

    def one(path):
        theirs = reference(path)
        if theirs is None or theirs[0] == "timeout":
            return None
        out = home / "graft" / digest(path)
        names = ("exit code", "stdout", "stderr")
        for flags in ([], ["--checked"]):
            code, _, err = run([*graft, "build", "--target", "wasm", *flags, path, lib, out])
            if code != 0:
                if "`wasm` yet" in err:
                    return None
                return [f"graft does not build it: {line}" for line in err.split("\n")[:5]]
            mine = behaviour(out / "main.wat")
            # What is slow or needs much memory may not end with the checks, which is no mistake.
            if flags and mine[0] == "timeout":
                continue
            found = [f"{' '.join([n, *flags])}: emela {a!r:.300}, graft {b!r:.600}"
                     for n, a, b in zip(names, theirs, mine) if a != b]
            if found:
                again = built(path)
                return None if again and behaviour(again) != theirs else found
        return []

    has_main = [p for p in paths if p != ROOT and
                (p.is_dir() and (p / "src/main.emel").exists() or p.is_file() and "fn main" in p.read_text())]
    for path, found in zip(has_main, each(one, has_main)):
        if found is None:
            report.skip(path)
        else:
            report.add(path, found)


def verified(command, graft, report, paths):
    """Each program is lowered for the targets that need types, and checked by `graft <command>`."""
    has_main = [p for p in paths if
                p.is_dir() and (p / "src/main.emel").exists() or p.is_file() and "fn main" in p.read_text()]
    lib = runtime(report.checkout)[0]

    def part(job):
        target, k = job
        some = has_main[k::20]
        if not some:
            return []
        list_file = listed(f"{command}-{target}-{k}", some)
        code, out, err = run([*graft, command, list_file, lib, target], timeout=300)
        if code != 0:
            sys.exit(f"`graft {command}` failed ({code}): {err[-900:]}")
        answers = re.split(r"^## ", out, flags=re.M)[1:]
        return [(target, *a.rstrip("\n").split("\n")) for a in answers]

    for target, head, *mistakes in sum(each(part, [(t, k) for t in ("native", "wasm") for k in range(20)]), []):
        path, _, skipped = head.partition("\t")
        if skipped:
            report.skip(pathlib.Path(path))
        else:
            report.add(pathlib.Path(path), [f"{target}: {m}" for m in mistakes])


def selfhost(graft, report, _):
    first, second = WORK / "self/1", WORK / "self/2"
    command = graft
    for out in (first, second):
        out.mkdir(parents=True, exist_ok=True)
        code, _, err = run([*command, "build", ROOT, *runtime(report.checkout), out], timeout=600)
        if code != 0:
            return report.add(ROOT, [f"cannot build {out.name}: {err[-900:]}"])
        command = [*NODE, out / "main.mjs"]
    same = (first / "main.mjs").read_bytes() == (second / "main.mjs").read_bytes()
    report.add(ROOT, [] if same else [f"{first}/main.mjs and {second}/main.mjs are not the same"])



def selfhost_native(graft, report, _):
    lib, c_runtime = report.checkout / "crates/emela-core/lib", report.checkout / "crates/emela-codegen-c/src"
    first, second = WORK / "self-native/1", WORK / "self-native/2"

    def build(command, out):
        out.mkdir(parents=True, exist_ok=True)
        code, _, err = run([*command, "build", "--target", "native", ROOT, lib, c_runtime, out], timeout=600)
        return [] if code == 0 else [f"cannot build {out.name}: {err[-900:]}"]

    found = build(graft, first)
    if not found:
        files = [f for f in (first / "sources").read_text().split("\n") if f]
        code, _, err = run(["cc", *CC_FLAGS, "-O1", *files, "-lm", "-o", "main"], cwd=first, timeout=900)
        found = [] if code == 0 else [f"the C does not compile: {err[-900:]}"]
    found = found or build([first / "main"], second)
    if not found and (first / "main.c").read_bytes() != (second / "main.c").read_bytes():
        found = [f"{first}/main.c and {second}/main.c are not the same"]
    report.add(ROOT, found)


def selfhost_wasm(graft, report, _):
    # A program on wasm only opens files below the directory that it is given.
    home = WORK / "self-wasm"
    shutil.rmtree(home / "tree", ignore_errors=True)
    shutil.copytree(ROOT, home / "tree/graft", ignore=shutil.ignore_patterns("target", "corpus", ".*"))
    shutil.copytree(report.checkout / "crates/emela-core/lib", home / "tree/lib")

    def build(command, out):
        (home / "tree" / out).mkdir(exist_ok=True)
        code, _, err = run([*command, "build", "--target", "wasm", "graft", "lib", out], cwd=home / "tree", timeout=600)
        return [] if code == 0 else [f"cannot build {out}: {err[-900:]}"]

    first, second = home / "tree/1/main.wat", home / "tree/2/main.wat"
    found = build(graft, "1") or build([WASMTIME, "run", "-S", "p3=y", "--dir", ".", first], "2")
    if not found and first.read_bytes() != second.read_bytes():
        found = [f"{first} and {second} are not the same"]
    report.add(ROOT, found)


STAGES = {
    "syntax": (syntax, sources),
    "fmt": (fmt, sources),
    "check": (check, programs),
    "run": (run_programs, programs),
    "run-native": (run_native, programs),
    "run-wasm": (run_wasm, programs),
    "types": (lambda *of: verified("types", *of), programs),
    "low": (lambda *of: verified("low", *of), programs),
    "selfhost": (selfhost, lambda _: [ROOT]),
    "selfhost-native": (selfhost_native, lambda _: [ROOT]),
    "selfhost-wasm": (selfhost_wasm, lambda _: [ROOT]),
    "mutants": (syntax, lambda c: random_inputs(c, "mutants", broken)),
    "reflow": (fmt, lambda c: random_inputs(c, "reflow", moved)),
}


def build_graft():
    if os.environ.get("GRAFT"):
        return [os.path.abspath(os.environ["GRAFT"])]
    out = WORK / "graft"
    code, _, err = run([EMELA, "build", "--target", "js", "--out-dir", out, ROOT], timeout=600)
    if code != 0:
        sys.exit(f"Graft does not build:\n{err}")
    return [*NODE, out / "main.mjs"]


def main():
    words = []
    args = iter(sys.argv[1:])
    for a in args:
        if a == "-j":
            Options.jobs = int(next(args))
        elif a in ("--show", "--count", "--seed"):
            setattr(Options, a[2:], int(next(args)))
        elif a == "--only":
            Options.only = next(args)
        elif a == "--shard":
            k, _, n = next(args).partition("/")
            Options.shard = int(k), int(n)
            if not 1 <= Options.shard[0] <= Options.shard[1]:
                sys.exit(__doc__)
        elif a.startswith("-"):
            sys.exit(__doc__)
        else:
            words.append(a)
    if not words or any(s not in STAGES for s in words[1:]):
        sys.exit(__doc__)
    checkout = pathlib.Path(words[0]).resolve()
    Options.checkout = checkout
    WORK.mkdir(parents=True, exist_ok=True)
    INPUTS.mkdir(parents=True, exist_ok=True)
    around = [d for d in (INPUTS, *INPUTS.parents) if (d / "Pome.toml").exists()]
    if around:
        sys.exit(f"{around[0]} has a Pome.toml: set TMPDIR to a directory that is not in a project")
    if any((d / "Pome.toml").exists() for d in (checkout, *checkout.parents)):
        sys.exit(f"{checkout} is in a project, where `emela` refuses its files: put the checkout somewhere else")
    print(f"reference: {VERSION}")
    graft = build_graft()
    good = True
    for stage in words[1:] or [s for s in STAGES if s not in ("mutants", "reflow")]:
        f, inputs = STAGES[stage]
        report = Report(stage, checkout)
        k, n = Options.shard
        f(graft, report, [p for p in inputs(checkout) if Options.only in str(p) or stage == "selfhost"][k - 1::n])
        good = report.end() and good
    sys.exit(0 if good else 1)


if __name__ == "__main__":
    main()
