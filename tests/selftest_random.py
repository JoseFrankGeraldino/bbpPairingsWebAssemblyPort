#!/usr/bin/env python3
"""Self-test on random tournaments, as TEC verifies a pairing program.

Part of bbpPairingsWebAssemblyPort (MIT). Python 3 standard library only.

TEC Manual 3.9.4 (FIDE Technical Commission Manual v1.24) verifies a pairing
and tie-break engine by generating 50,000 random tournaments and running them
through pairing and tie-break checkers (PTC); up to 10 discrepancies are
analysed, more trigger the revocation rules. This script runs the same check
on our own tools before any application, with our random tournament generator
(RTG, the engine's -g mode) and these checkers:

  pairings    the native build's -c mode (rebuilds every round with the
              engine and compares it with the file), the WebAssembly build
              (the engine the browser runs) and, optionally, the binary of the
              published download (boardembark-pairings); the three must give
              the same exit status and the same output on every file (the
              published download is compared by verdict only: an older
              package may print less and exit 0 where the new builds exit 1)
  tie-breaks  our tie-break tool against FIDE's Gacrux (the reference, pinned
              commit): the full individual list of the TRF-26 "Mandatory
              Tie-Breaks", the same for the previous round, and a typical
              order with the standing check (-c); for the tournaments that
              declare tie-breaks (generator key TieBreaks, record 202) the
              tie-break tool also writes the file with the computed ranks
              (-w), and Gacrux and our -c must both report that file
              consistent (TEC 3.9.4: the standings of generated tournaments
              must be correct)

It also proves the pairing check can fail: a share of the tournaments get a
last-round pairing swapped (two drawn games, both with the same colours) and
every build must report it.

Each tournament comes from a fixed seed and a configuration drawn from a
fixed generator of parameters (players, rounds, draw rate, forfeits,
retirements, half-point byes, rating band, points system), so a run is
reproducible byte for byte; the report holds no time. A discrepancy is kept
with its configuration and seed, and its tournament file, under the report
directory.

Classes of the report follow TEC Manual 3.9.4.5: "input file" (the generator
or a build could not read or write the file), "candidate engine" (builds
disagree, the checker rejects what the generator wrote, the tool differs
from Gacrux) and "interpretation" (set by hand after analysis, never by this
script). The generator can end in a position without a valid pairing (for
example many retirements in few players); that is counted apart and is not a
discrepancy, since the engine proved no pairing exists.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import random
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import tiebreak_compare as tbc  # noqa: E402  (tests/tiebreak_compare.py)

TIMEOUT_SECONDS = 600
NO_VALID_PAIRING = b"No valid pairing exists"
# What the checker prints when the file's pairings differ from the engine's.
# Builds from 0.2.3 on also exit 1 and print "Result: INCONSISTENT"; the
# shipped 0.2.2 download exited 0, so the text stays the signal for it.
CHECK_FAILED_MARKERS = (b"Checker pairings", NO_VALID_PAIRING, b"INCONSISTENT")
# Builds whose output may differ from the current ones (the published download
# is an older package): only their verdict is compared, not exit and text.
VERDICT_ONLY = ("shipped",)

# Tie-break variants run on every tournament (see tiebreak_compare.VARIANTS).
TIEBREAK_VARIANTS = ("mandatory", "intermediate", "check")

# Declared tie-break orders the generator draws from (record 202, after PTS).
DECLARED_TIEBREAKS = (
    "PTS BH/C1 BH SB",
    "PTS BH SB",
    "PTS DE",
    "PTS WIN BPG",
    "PTS SB BH/C1",
    "PTS KS ARO",
    "PTS BH/M1 AOB",
    "PTS TPR PTP",
    "PTS ARO/C1 BH",
)


def parameters(index: int) -> tuple[str, int]:
    """The generator configuration text and the seed of tournament `index`.

    Everything comes from random.Random(index): fixed, no time. The size is
    drawn in classes so small and large events both appear; rounds never
    exceed players - 1 (a longer Swiss cannot be paired).
    """
    rng = random.Random(index * 7919 + 13)
    size = rng.random()
    if size < 0.30:
        players = rng.randint(4, 16)
    elif size < 0.75:
        players = rng.randint(17, 60)
    elif size < 0.95:
        players = rng.randint(61, 120)
    else:
        players = rng.randint(121, 200)
    rounds = rng.randint(1, min(players - 1, 15))
    lines = ["PlayersNumber=%d" % players, "RoundsNumber=%d" % rounds]
    lines.append("DrawPercentage=%d" % rng.choice((0, 10, 20, 30, 30, 40, 50, 60)))
    if rng.random() < 0.5:
        lines.append("ForfeitRate=%d" % rng.randint(3, 40))
    if rng.random() < 0.3:
        lines.append("RetiredRate=%d" % rng.randint(4, 60))
    if rng.random() < 0.3:
        lines.append("HalfPointByeRate=%d" % rng.randint(3, 40))
    if rng.random() < 0.4:
        high = rng.randint(1200, 2900)
        low = rng.randint(1000, high - 50)
        lines += ["HighestRating=%d" % high, "LowestRating=%d" % low]
    if rng.random() < 0.2:
        lines += ["PointsForWin=3", "PointsForDraw=1"]
    # Drawn last, so the tournaments above stay what earlier runs generated.
    if rng.random() < 0.5:
        lines.append("TieBreaks=" + rng.choice(DECLARED_TIEBREAKS))
    return "\n".join(lines) + "\n", index


def run(args: list[str], cwd: Path) -> tuple[int, bytes, bytes]:
    result = subprocess.run(
        args, cwd=cwd, capture_output=True, timeout=TIMEOUT_SECONDS
    )
    return result.returncode, result.stdout, result.stderr


def check_reports_problem(result: tuple[int, bytes, bytes]) -> bool:
    return result[0] != 0 or any(m in result[1] for m in CHECK_FAILED_MARKERS)


def swap_last_round(trf: bytes, rounds: int) -> Optional[bytes]:
    """The tournament with two last-round pairings changed, or None.

    Two drawn games on which White is the same side of both are re-paired
    across (A-a and B-b become A-b and B-a), so results and colours stay
    consistent and only the pairing differs.
    """
    text = trf.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    lines = text.split(b"\n")
    start = 91 + 10 * (rounds - 1)
    players: dict[int, int] = {}
    for position, line in enumerate(lines):
        if line.startswith(b"001") and len(line) >= start + 8:
            lines[position] = line = line.ljust(start + 10)
            players[int(line[4:8])] = position
    games = []
    for number, position in players.items():
        block = lines[position][start : start + 10]
        opponent = block[0:4].strip()
        if opponent.isdigit() and block[5:6] == b"w" and block[7:8] == b"=":
            if int(opponent) in players:
                games.append((number, int(opponent)))
    if len(games) < 2:
        return None
    (first, second), (third, fourth) = games[0], games[1]
    changes = {first: fourth, fourth: first, third: second, second: third}
    for number, opponent in changes.items():
        line = bytearray(lines[players[number]])
        line[start : start + 4] = b"%4d" % opponent
        lines[players[number]] = bytes(line)
    return b"\n".join(lines)


def run_index(index: int, context: dict) -> dict:
    """Generate tournament `index`, run every checker on it, report issues."""
    config, seed = parameters(index)
    result: dict = {"index": index, "seed": seed, "config": config, "issues": []}
    engine = Path(context["engine"])
    checkers = {name: Path(path) for name, path in context["checkers"].items()}
    with tempfile.TemporaryDirectory(prefix="selftest-") as directory:
        work = Path(directory)
        (work / "gen.cfg").write_text(config)
        rc, out, err = run(
            [str(engine), "--dutch", "-g", "gen.cfg", "-o", "gen.trf", "-s", str(seed)],
            work,
        )
        trf_path = work / "gen.trf"
        if rc != 0:
            if NO_VALID_PAIRING in err + out:
                result["generated"] = "no-valid-pairing"
                return result
            result["generated"] = "failed"
            result["issues"].append(
                ("input file", "generator exited %d: %s" % (rc, (out + err)[:400].decode("latin-1")))
            )
            keep(context, index, trf_path, result)
            return result
        trf = trf_path.read_bytes()
        result["generated"] = "ok"
        result["rounds"] = tbc.last_round(trf)

        outputs = {}
        for name, path in checkers.items():
            outputs[name] = run([str(path), "--dutch", "gen.trf", "-c"], work)
        reference = outputs["native"]
        if check_reports_problem(reference):
            result["issues"].append(
                (
                    "candidate engine",
                    "native checker rejects the generator's tournament (exit %d): %s"
                    % (reference[0], reference[1][:400].decode("latin-1")),
                )
            )
        for name, output in outputs.items():
            if name in VERDICT_ONLY:
                same = check_reports_problem(output) == check_reports_problem(reference)
            else:
                same = output == reference
            if name != "native" and not same:
                result["issues"].append(
                    (
                        "candidate engine",
                        "%s checker differs from native: exit %d vs %d\n%s\n---\n%s"
                        % (
                            name,
                            output[0],
                            reference[0],
                            reference[1][:600].decode("latin-1"),
                            output[1][:600].decode("latin-1"),
                        ),
                    )
                )

        if index % context["mutate_every"] == 0 and result["rounds"] >= 2:
            changed = swap_last_round(trf, result["rounds"])
            if changed is None:
                result["mutation"] = "skipped"
            else:
                (work / "mutated.trf").write_bytes(changed)
                mutated = {
                    name: run([str(path), "--dutch", "mutated.trf", "-c"], work)
                    for name, path in checkers.items()
                }
                missed = [n for n, o in mutated.items() if not check_reports_problem(o)]
                result["mutation"] = "missed" if missed else "detected"
                if missed:
                    result["issues"].append(
                        ("candidate engine", "swapped last round not reported by " + ", ".join(missed))
                    )
                    (work / "gen.trf").write_bytes(changed)

        case = tbc.Case("generated/%06d" % index, trf, result["rounds"])
        variants = {v.name: v for v in tbc.VARIANTS}
        for name in TIEBREAK_VARIANTS:
            message = tbc.compare(
                case, variants[name], Path(context["tool"]), Path(context["gacrux"])
            )
            if message == tbc.KNOWN_DEFECT:
                result.setdefault("known_reference_defects", []).append(name)
            elif message is not None:
                result["issues"].append(("candidate engine", "tie-break %s differs from Gacrux: %s" % (name, message)))
        if "TieBreaks=" in config:
            result["declared"] = True
            issue = check_declared_ranks(
                work, Path(context["tool"]), Path(context["gacrux"])
            )
            if issue == tbc.KNOWN_DEFECT:
                result.setdefault("known_reference_defects", []).append("declared")
            elif issue:
                result["issues"].append(("candidate engine", issue))
        if result["issues"]:
            keep(context, index, work / "gen.trf", result)
    return result


def check_declared_ranks(work: Path, tool: Path, gacrux: Path) -> Optional[str]:
    """Write the ranks of the declared tie-breaks and check the file (7.2.4).

    `tiebreak -w` writes gen.trf with the ranks of its record 202. Gacrux
    (the reference) and our -c must then report the written file consistent.
    When Gacrux cannot compute the declared tie-breaks, ours must refuse them.
    """
    gacrux_cmd = [sys.executable, str(gacrux / "tiebreakchecker.py"), "-dT"]
    reference = run([*gacrux_cmd, "-i", "gen.trf"], work)
    written = run([str(tool), "-i", "gen.trf", "-w", "ranked.trf"], work)
    if reference[0] != 0:
        if reference[1].startswith(tbc.REFERENCE_PROGRAM_ERROR) and written[0] == 3:
            return tbc.KNOWN_DEFECT
        return "Gacrux exit %d on the declared tie-breaks, ours %d" % (
            reference[0], written[0])
    if written[0] != 0:
        return "tiebreak -w exit %d: %s" % (written[0], written[2][:400].decode("latin-1"))
    checked = run([*gacrux_cmd, "-i", "ranked.trf", "-c"], work)
    if b"Check: True" not in checked[1]:
        return "Gacrux does not report the written ranks consistent:\n" + (
            checked[1][-600:].decode("latin-1"))
    ours = run([str(tool), "-i", "ranked.trf", "-c"], work)
    if ours[0] != 0:
        return "our -c does not report the written ranks consistent: " + (
            ours[2][:400].decode("latin-1"))
    return None


def keep(context: dict, index: int, path: Path, result: dict) -> None:
    """Save the tournament of a discrepancy under the report directory."""
    if path.exists():
        target = Path(context["report"]) / "cases"
        target.mkdir(parents=True, exist_ok=True)
        (target / ("%06d.trf" % index)).write_bytes(path.read_bytes())
        result["kept"] = "cases/%06d.trf" % index


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--engine", required=True, type=Path, help="native bbpPairings")
    parser.add_argument("--wasm", type=Path, help="WebAssembly bbpPairings (Node command)")
    parser.add_argument("--shipped", type=Path, help="binary of the published download")
    parser.add_argument("--tool", required=True, type=Path, help="our tiebreak tool")
    parser.add_argument("--gacrux", required=True, type=Path, help="Gacrux directory with tiebreakchecker.py")
    parser.add_argument("--count", type=int, default=50000)
    parser.add_argument("--first", type=int, default=1, help="first tournament index")
    parser.add_argument("--mutate-every", type=int, default=100,
                        help="swap the last round of every n-th tournament and require it to be reported")
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    parser.add_argument("--report", type=Path, default=ROOT / "build" / "selftest")
    args = parser.parse_args()
    # Workers run in temporary directories: every path must be absolute.
    for name in ("engine", "wasm", "shipped", "tool", "gacrux", "report"):
        value = getattr(args, name)
        if value is not None:
            setattr(args, name, value.resolve())

    checkers = {"native": str(args.engine)}
    if args.wasm:
        checkers["wasm"] = str(args.wasm)
    if args.shipped:
        checkers["shipped"] = str(args.shipped)
    args.report.mkdir(parents=True, exist_ok=True)
    context = {
        "engine": str(args.engine),
        "checkers": checkers,
        "tool": str(args.tool),
        "gacrux": str(args.gacrux),
        "mutate_every": args.mutate_every,
        "report": str(args.report),
    }
    indices = list(range(args.first, args.first + args.count))
    totals: Counter = Counter()
    issues: list[dict] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(run_index, i, context) for i in indices]
        for number, future in enumerate(concurrent.futures.as_completed(futures), 1):
            result = future.result()
            totals["tournaments"] += 1
            totals["generated-" + result["generated"]] += 1
            if "mutation" in result:
                totals["mutation-" + result["mutation"]] += 1
            totals["declared-tie-breaks"] += 1 if result.get("declared") else 0
            totals["known-reference-defects"] += len(result.get("known_reference_defects", []))
            if result["issues"]:
                issues.append(result)
            if number % 2000 == 0:
                print("%d/%d tournaments, %d with issues" % (number, len(indices), len(issues)), flush=True)

    issues.sort(key=lambda r: r["index"])
    classes: Counter = Counter(kind for r in issues for kind, _ in r["issues"])
    lines = [
        "Self-test on random tournaments (TEC Manual 3.9.4)",
        "tournaments requested: %d (indices %d..%d)" % (args.count, indices[0], indices[-1]),
        "checkers (pairings): " + ", ".join(sorted(checkers)),
        "tie-break variants against Gacrux: " + ", ".join(TIEBREAK_VARIANTS),
        "generated ok: %d" % totals["generated-ok"],
        "generator reached a position with no valid pairing (not a discrepancy): %d"
        % totals["generated-no-valid-pairing"],
        "generator failed otherwise: %d" % totals["generated-failed"],
        "declared tie-breaks, ranks written and checked against Gacrux: %d"
        % totals["declared-tie-breaks"],
        "swapped last round: detected %d, missed %d, not applicable %d"
        % (totals["mutation-detected"], totals["mutation-missed"], totals["mutation-skipped"]),
        "Gacrux defects met (both sides refuse alike): %d" % totals["known-reference-defects"],
        "tournaments with a discrepancy: %d" % len(issues),
    ]
    lines += ["  class %s: %d" % (kind, count) for kind, count in sorted(classes.items())]
    for result in issues:
        lines.append("")
        lines.append("tournament %d (seed %d)%s" % (result["index"], result["seed"],
                     " kept as " + result["kept"] if "kept" in result else ""))
        lines.append("configuration: " + result["config"].replace("\n", " ").strip())
        for kind, detail in result["issues"]:
            lines.append("  [%s] %s" % (kind, detail.replace("\n", "\n    ")))
    (args.report / "report.txt").write_text("\n".join(lines) + "\n")
    (args.report / "report.json").write_text(
        json.dumps({"totals": dict(totals), "classes": dict(classes), "issues": issues}, indent=1, sort_keys=True) + "\n"
    )
    print("\n".join(lines[:13]))
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
