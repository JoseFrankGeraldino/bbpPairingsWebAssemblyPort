#!/usr/bin/env python3
"""The same tournament in TRF-2026, TRF16 and TRF06 gives the same result.

Part of bbpPairingsWebAssemblyPort (MIT). Python 3 standard library only.

TEC Manual 3.9.4: a pairing checker must read TRF26 and should read TRF16 and
TRF06 within the limits of those formats. tests/fixtures/formats holds one
7-player, 5-round tournament written three times: tournament.trf26 (tag 192,
letter codes for byes), tournament.trf16 (letter codes, no tag after 132) and
tournament.trf06 (the 2006 format: results 1 = 0 + - only, a bye is the
opponent 0000 with the result of a game). It has a pairing-allocated bye, a
zero-point bye, a retirement and forfeits.

For each format the checks are:
  pairings   ``<engine> --dutch <file> -c`` reports every round consistent and
             exits 0; the report is the same text for the three files
  standings  ``<tool> -i <file> -t PTS BH SB -c`` reports the ranks of the
             file consistent and exits 0; the table on standard output is the
             same for the three files
  mismatch   after swapping two pairings of round 1, the engine exits 1 and
             names round 1; after changing one rank, the tool exits 1

Usage: trf_formats.py --engine <bbpPairings> --tool <tiebreak>
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "formats"
FORMATS = ("trf26", "trf16", "trf06")
TIMEOUT_SECONDS = 60

# Column ranges (0-based, end exclusive) of the player line shared by the
# three formats: the round 1 block (opponent, colour, result) and the rank.
ROUND1 = slice(91, 99)
RANK = slice(85, 89)


def run(command: list[str]) -> tuple[int, str, str]:
    """Runs a command and returns exit code, standard output, standard error."""
    done = subprocess.run(
        command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False
    )
    return done.returncode, done.stdout, done.stderr


def read_players(text: str) -> list[str]:
    """The 001 lines of a fixture, without line ends."""
    return [line for line in text.splitlines() if line.startswith("001")]


def edit_players(text: str, edits: dict[int, tuple[slice, str]]) -> str:
    """Replaces a column range in the player lines of the given start numbers."""
    lines = []
    for line in text.splitlines():
        if line.startswith("001"):
            number = int(line[4:8])
            if number in edits:
                where, value = edits[number]
                line = line[: where.start] + value + line[where.stop :]
        lines.append(line)
    return "\r\n".join(lines) + "\r\n"


def normalise(text: str, stem: str) -> str:
    """Removes the file name so the reports of different files compare equal."""
    return text.replace(stem, "FILE")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True, help="bbpPairings executable")
    parser.add_argument("--tool", required=True, help="tiebreak executable")
    args = parser.parse_args()

    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            failures.append(message)
            print("FAIL  " + message)

    reports: dict[str, str] = {}
    tables: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work)
        for fmt in FORMATS:
            source = FIXTURES / ("tournament." + fmt)
            text = source.read_text(encoding="latin-1")
            check(len(read_players(text)) == 7, fmt + ": the fixture has 7 players")

            code, out, err = run([args.engine, "--dutch", str(source), "-c"])
            check(code == 0, "%s: pairings check exits 0 (got %d: %s)" % (fmt, code, err.strip()))
            check(out.count("Result: consistent") == 5, fmt + ": five rounds consistent")
            check("INCONSISTENT" not in out, fmt + ": no round inconsistent")
            reports[fmt] = normalise(out, "tournament")

            code, out, err = run([args.tool, "-i", str(source), "-t", "PTS", "BH", "SB", "-c"])
            check(code == 0, "%s: standings check exits 0 (got %d: %s)" % (fmt, code, err.strip()))
            check("CONSISTENT" in err and "INCONSISTENT" not in err, fmt + ": ranks consistent")
            tables[fmt] = out

            # Two pairings of round 1 swapped: 1-4 and 2-5 become 1-5 and 2-4,
            # with colours and results that stay consistent with each other.
            swapped = edit_players(
                text,
                {
                    1: (ROUND1, "   5 b 1"),
                    5: (ROUND1, "   1 w 0"),
                    2: (ROUND1, "   4 w 1"),
                    4: (ROUND1, "   2 b 0"),
                },
            )
            path = folder / ("swapped." + fmt)
            path.write_text(swapped, encoding="latin-1", newline="")
            code, out, _ = run([args.engine, "--dutch", str(path), "-c"])
            check(code == 1, "%s: swapped pairings exit 1 (got %d)" % (fmt, code))
            check("Round #1" in out and "INCONSISTENT" in out, fmt + ": round 1 reported inconsistent")

            # Player 1's rank changed from 2 to 6.
            wrong = edit_players(text, {1: (RANK, "   6")})
            path = folder / ("rank." + fmt)
            path.write_text(wrong, encoding="latin-1", newline="")
            code, _, err = run([args.tool, "-i", str(path), "-t", "PTS", "BH", "SB", "-c"])
            check(code == 1, "%s: wrong rank exits 1 (got %d)" % (fmt, code))
            check("INCONSISTENT" in err, fmt + ": wrong rank reported")

    for fmt in FORMATS[1:]:
        check(reports[fmt] == reports[FORMATS[0]], "pairing report of %s equals the one of trf26" % fmt)
        check(tables[fmt] == tables[FORMATS[0]], "standings table of %s equals the one of trf26" % fmt)

    if failures:
        print("%d check(s) failed" % len(failures))
        return 1
    print("trf_formats: TRF26, TRF16 and TRF06 give the same pairings report and standings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
