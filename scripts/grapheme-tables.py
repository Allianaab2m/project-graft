#!/usr/bin/env python3
"""Writes what the runtime for wasm knows of Unicode 17.0.0 to break text into grapheme clusters.

usage: scripts/grapheme-tables.py <the directory with the data>

The directory is crates/emela-codegen-wasm/data/unicode/17.0.0 of the reference implementation, which has
GraphemeBreakProperty.txt, emoji-data.txt and GraphemeBreakTest.txt of Unicode and, in InCB.txt, the lines of
Indic_Conjunct_Break in DerivedCoreProperties.txt. The data is under the Unicode License V3,
https://www.unicode.org/license.txt.
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent / "wasm-runtime"
TABLES = ROOT / "src/grapheme_tables.emel"
CASES = ROOT / "programs/src/grapheme_cases.emel"

# The letter of a class for each Grapheme_Cluster_Break and Indic_Conjunct_Break, and whether it is
# Extended_Pictographic. `Graphemes.class` reads them.
LETTERS = {
    ("Other", "None", False): "o",
    ("CR", "None", False): "r",
    ("LF", "None", False): "n",
    ("Control", "None", False): "c",
    ("Extend", "None", False): "e",
    ("Extend", "Extend", False): "x",
    ("Extend", "Linker", False): "k",
    ("ZWJ", "Extend", False): "z",
    ("Regional_Indicator", "None", False): "i",
    ("Prepend", "None", False): "p",
    ("SpacingMark", "None", False): "s",
    ("L", "None", False): "l",
    ("V", "None", False): "v",
    ("T", "None", False): "t",
    ("Other", "Consonant", False): "d",
    ("Other", "None", True): "g",
}
HANGUL = ("LV", "LVT")
CODE_POINTS = 0x110000

HEADER = """\
## {what}
##
## Made by scripts/grapheme-tables.py from the Unicode 17.0.0 data; do not edit. The data is under the Unicode
## License V3, https://www.unicode.org/license.txt. © 2025 Unicode, Inc.
"""


def properties(path, value):
    """The property of each code point that has one, where `value` gives it from the fields of a line."""
    found = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        fields = [field.strip() for field in line.split("#")[0].split(";")]
        if len(fields) < 2 or (name := value(fields)) is None:
            continue
        first, _, last = fields[0].partition("..")
        for code in range(int(first, 16), int(last or first, 16) + 1):
            found[code] = name
    return found


def tables(data):
    breaks = properties(data / "GraphemeBreakProperty.txt", lambda f: f[1])
    conjuncts = properties(data / "InCB.txt", lambda f: f[2] if f[1] == "InCB" else None)
    pictures = properties(data / "emoji-data.txt", lambda f: f[1] if f[1] == "Extended_Pictographic" else None)
    # The runtime computes the classes of the Hangul syllables.
    for code, name in breaks.items():
        syllable = HANGUL[(code - 0xAC00) % 28 != 0] if 0xAC00 <= code <= 0xD7A3 else None
        if (name if name in HANGUL else None) != syllable:
            sys.exit(f"unexpected class {name} of U+{code:04X}")
    runs = []
    for code in range(CODE_POINTS):
        name = breaks.get(code, "Other")
        key = ("Other" if name in HANGUL else name, conjuncts.get(code, "None"), code in pictures)
        letter = LETTERS[key]
        if runs and runs[-1][1] == letter:
            runs[-1][0] += 1
        else:
            runs.append([1, letter])
    return [f"{count}{letter}" for count, letter in runs]


def cases(data):
    """The lines of the test, as code points in decimal with `/` at a break and `_` where there is none."""
    found = []
    for line in (data / "GraphemeBreakTest.txt").read_text(encoding="utf-8").splitlines():
        if line := line.split("#")[0].strip():
            words = line.strip("÷ ").split()
            found.append("".join({"÷": "/", "×": "_"}.get(w) or str(int(w, 16)) for w in words))
    return found


def wrapped(words, separator):
    lines, line = [], ""
    for word in words:
        if len(line) + len(word) > 108:
            lines.append(line.rstrip())
            line = ""
        line += word + separator
    return "\n".join("  " + line for line in [*lines, line.rstrip()])


def write(path, what, name, about, text):
    comment = "\n".join(f"## {line}" for line in about.splitlines())
    path.write_text(
        f'{HEADER.format(what=what)}\n{comment}\npub const {name} = """\n{text}\n  """\n', encoding="utf-8"
    )


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    data = pathlib.Path(sys.argv[1])
    write(
        TABLES,
        "The properties of code points that `Graphemes` needs.",
        "RUNS",
        "The classes of all code points in order: the number of code points in a row, then the letter of their\n"
        "class. The Hangul syllables are here as if they had none.",
        wrapped(tables(data), " "),
    )
    write(
        CASES,
        "The lines of GraphemeBreakTest.txt.",
        "CASES",
        "Texts as code points in decimal, with `/` where clusters are apart and `_` where they are not.",
        wrapped(cases(data), " "),
    )


if __name__ == "__main__":
    main()
