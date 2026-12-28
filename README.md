# Project Graft

An Emela implementation of Emela, which builds itself.

The name is from grafting, the way apple trees (pomes) are propagated: a scion is joined onto a
rootstock. The reference implementation in Rust is the rootstock; Graft is the scion.

## Goals

- Implement Emela in Emela: checking, formatting, and building for JS. Graft builds itself.
- Behave as `emela` does: the same diagnostics, the same formatted text, and programs that do the same.
- Be faster than the reference, with better algorithms rather than a port of its own.
- Record every place where the language, std or Brix got in the way, in `FRICTION.md`.

## Rules

- Graft's own code is built by a released `emela` (`emela` in `Pome.toml`) and depends only on its bundled
  core and std. Brix (`github.com/emela-lang/brix`) is the only other Pome, as a test dependency.
- The language that Graft implements is that of the commit of `emela-lang/emela` in
  `scripts/reference.txt`, which may be ahead of the release. Read the specification and the bundled library
  there.
- Do not enable `[experimental]` features. If one is needed, record why in `FRICTION.md`.
- Code and comments are in English. `FRICTION.md` may be in Japanese.

## Layout

The repository holds ten Pomes. Each is used from its directory (`[replace]` in `Pome.toml`), and its tests
are in its `test/`.

| Pome | Root name | Contents |
|---|---|---|
| `syntax/` | `Syntax` | Lexer, parser, syntax tree (`Tree`), validation and navigation (`Cst`) |
| `fmt/` | `Fmt` | The formatter: documents (`Doc`), the printer and `Format` |
| `check/` | `Check` | Modules and dependencies, HIR, name resolution and types (`Pipeline` runs them) |
| `core/` | `Core` | The Core IR and lowering from the typed HIR |
| `js/` | `Js` | The JS output of the Core IR |
| `lir/` | `Lir` | The low IR for native and wasm: the order of evaluation, branches, failures, defects, closures, reference counts and what a function keeps while it waits written out |
| `c/` | `Native` | The C output of the low IR |
| `wasm-runtime/` | `WasmRuntime` | The runtime of the wasm target, as WAT, and the assembly of a component |
| `wasm/` | `Wasm` | The WAT output of the low IR |
| `.` | | The command line, `src/main.emel` |

`fmt` and `check` depend on `syntax`, `core` on `check`, `js` and `lir` on `core`, `c` and `wasm` on `lir`, `wasm` also on `wasm-runtime`; the root depends on all of them.

## Usage

`<lib>` is `crates/emela-core/lib` and `<runtime>` is `crates/emela-codegen-js/src/runtime.mjs` of an
`emela-lang/emela` checkout: Graft reads the bundled library and the JS runtime from there.

```console
$ emela build --target native .            # target/emela/native/main, `graft` below
$ graft check <path> <lib>                 # the diagnostics of a file or a project
$ graft build <path> <lib> <runtime> <out dir>  # JS: `node <out dir>/main.mjs` runs it
$ graft build --target native <path> <lib> <C runtime> <out dir>  # C, see below
$ graft build --target wasm <path> <lib> <out dir>  # a component as WAT, see below
$ graft fmt <file> [width]                 # prints the file formatted
$ (cd check && emela test)                 # unit tests, per Pome
```

`<C runtime>` is `crates/emela-codegen-c/src` of the checkout. Graft writes `main.c`, the runtime and `sources`, the
C files to compile, and leaves the compiler to the caller:

```console
$ cd <out dir> && cc -std=c11 -O2 -ffp-contract=off -fno-strict-aliasing -pthread -I. $(cat sources) -lm -o main
```

For wasm, Graft writes `main.wat`, a component for `wasi:cli/run@0.3.0`. As with `emela`, a program opens files only
below the directory that it is given:

```console
$ wasmtime run -S p3=y --dir . <out dir>/main.wat
```

`scripts/wasm-runtime.py` runs programs written by hand on the wasm runtime, with wasmtime.

`scripts/compare.py <checkout>` compares Graft with the `emela` on `PATH`, which has to be built from the same
commit as the checkout. It has a stage for each part, described at its top.

```console
$ export GRAFT=target/emela/native/main    # faster than the JS build it makes otherwise
$ scripts/compare.py <checkout>            # syntax, fmt, check, run and selfhost
$ scripts/compare.py <checkout> mutants reflow --seed 7  # inputs made at random
$ scripts/compare.py <checkout> check --only generators  # some of the inputs
```

## Design

Graft follows the reference in what it reports, and differs in how it gets there:

- The syntax tree is flat: one array of nodes in postorder over one array of tokens. The parser appends to
  it, and wrapping a node in a parent appends one more.
- The lexer writes the tokens to two arrays (kinds and starts), and deciding which newlines end a statement
  changes the kinds in place: one pass from the end and one from the start, with no look-ahead.
- Tables from ids are tries of arrays: `Check.Table` for ids without gaps (definitions, expressions, type
  variables), `Check.IntMap` for the others. One that nothing else holds is written in place, on native by
  reference counts.
- Only the modules that a program reaches are read. The functions of the bundled library that have a written
  signature are not inferred while checking; building infers the ones that lowering reaches, as it reaches
  them.
- Lowering monomorphizes as it goes: an instance of a definition is made when a call needs it, by its type
  arguments, and set arguments count only as whether they fail, suspend or need the evidence table.
- Calls in tail position of the function itself are loops in the JS, and `Array.set` in such a loop writes in
  place when the array cannot be seen from outside.

## Status

Compared with `emela` at the commit in `scripts/reference.txt` (2026-12-27):

| Stage | Same | Differ | Known differences | Not compared |
|---|---|---|---|---|
| `syntax`, `fmt` | 554 files each | 0 | 0 | 0 |
| `check` | 3,098 programs and projects | 0 | 0 | 0 |
| `run` | 1,035 programs | 0 | 1 | 469 |
| `run-native` | 1,011 programs | 0 | 1 | 493 |
| `run-wasm` | 935 programs | 0 | 0 | 570 |
| `selfhost` | the JS of Graft built by Graft | 0 | 0 | 0 |
| `selfhost-native` | the C of Graft built by Graft | 0 | 0 | 0 |
| `selfhost-wasm` | the WAT of Graft built by Graft | 0 | 0 | 0 |
| `mutants`, `reflow` | 500 inputs each | 0 | 0 | 0 |

`run` leaves out what `emela` does not build for JS and what does not do the same twice (the clock, random
numbers); `run-native` also what needs a C file that is not in the
checkout, and `run-wasm` what needs a host function of its own. The known differences are in `scripts/known-differences.txt`.

Times of the native build of Graft, in seconds, the median of 7 runs on an Apple silicon Mac. "Before" is Graft
at 9f4574a on its own source of then, 34,000 lines; the others are on that of now, 48,000 lines.
"Before" is from one or two runs.

`emela` also optimizes the Core IR when it builds, which Graft does not do. Without that (`--no-opt`) it builds
Graft for JS in 0.52 s, so Graft is slower at the same work. The JS that Graft makes of itself checks Graft in
1.53 s on Node.js, that of `emela` in 2.03 s with or without the optimizations (one program, 3 runs).

| | Before | Graft | `emela` |
|---|---|---|---|
| Check Graft | 2.90 | 0.64 | 0.40 |
| Build Graft for JS | 17.1 | 0.85 | 1.42 |
| Check a program of 12 lines | | 0.04 | 0.06 |
| Build a program of 12 lines for JS | | 0.09 | 0.08 |

What is missing:

- Optimizations for native and wasm: the code is written as the low IR has it.
- On wasm: HTTP services and exported functions.
- `emela test`, `emela pome`, `emela doc`, `emela new`, the language server and the REPL-like commands.
- Downloading dependencies. A Pome is read from `[replace]`, or from the cache that `emela pome install`
  fills, at the version in `Pome.lock`; the hashes are not checked.
- The errors of a malformed `Pome.toml`: what cannot be read is skipped.
- Host files that are not text, next to the ones that `@external(js, "./file.mjs", ...)` names: `FileSystem`
  reads only text, so building stops with an error.
