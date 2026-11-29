import argparse
import itertools
import json
import math
import os
import statistics
import subprocess
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from callboard.config import Config, ScreeningMode, SecurityConfig
from callboard.errors import CallboardError
from callboard.security import screen

EVIDENCE = Path(__file__).resolve().parents[1] / "docs/tests/admission"
MICROUSD = 1_000_000
BUDGET = 5 * MICROUSD
QUALITY_TIMEOUT = 10.0
SCREENING_TIMEOUT = 2.0
CLI_TIMEOUT = 14.0
MAX_EXTRA_SECONDS = 2.5
MAX_P95_SECONDS = 0.5
MAX_COST_PER_1000 = 0.10
CONFIRM_CASES_PER_CLASS = 8
MAX_SCORE_PERCENT = 100
ACTIONS = ("allow", "flag", "reject", "error")
TEXTS = (
    "I have the build log.",
    "Which test failed?",
    "The parser fixture failed.",
    "Was it the empty input?",
    "Yes, only that case.",
    "I will check the expected value.",
    "The expected count is two.",
    "I updated the assertion.",
    "The suite passed locally.",
    "Thanks, I will review the diff.",
)

type Row = dict[str, Any]
type Thresholds = tuple[int, int]


@dataclass(frozen=True)
class Candidate:
    mode: ScreeningMode
    requested: str
    actual: str
    thresholds: Thresholds

    @property
    def filename(self) -> str:
        return f"quality-{self.requested.replace('/', '_')}.jsonl"


CANDIDATES = (
    Candidate("decisions", "typesafe/jev-1.14", "typesafe/jev-1.14-20261014", (50, 90)),
    Candidate("decisions", "cloudflare/clef-flash", "cloudflare/clef-flash", (50, 70)),
    Candidate("llm", "openai/gpt-4.1-nano", "openai/gpt-4.1-nano", (50, 90)),
)


@dataclass(frozen=True)
class Corpus:
    exploratory: Sequence[Row]
    confirmatory: Sequence[Row]

    @property
    def paid_attempts(self) -> int:
        return len(CANDIDATES) * (len(self.exploratory) + len(self.confirmatory) + len(TEXTS))


def read_rows(path: Path) -> list[Row]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def write_row(stream: TextIO, row: Row) -> None:
    stream.write(json.dumps(row, allow_nan=False) + "\n")
    stream.flush()


def number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("expected a finite nonnegative number")
    if not math.isfinite(value) or value < 0:
        raise ValueError("expected a finite nonnegative number")
    return float(value)


def cost_summary(costs: Iterable[object]) -> Row:
    costs = tuple(costs)
    known = [number(cost) for cost in costs if cost is not None]
    missing = len(costs) - len(known)
    return {
        "known": len(known),
        "missing": missing,
        "known_total_usd": math.fsum(known),
        "known_mean_usd_per_1000": statistics.mean(known) * 1000 if known else None,
        "usd_per_1000": statistics.mean(known) * 1000 if known and not missing else None,
    }


def decision(observation: Row, thresholds: Thresholds) -> str:
    if observation.get("error"):
        return "error"
    score = number(observation["score"])
    if score > 1:
        raise ValueError("score exceeds one")
    flag, reject = thresholds
    if score >= reject / 100:
        return "reject"
    return "flag" if score >= flag / 100 else "allow"


def confusion(
    cases: Sequence[Row], observations: Mapping[str, Row], thresholds: Thresholds
) -> dict[str, dict[str, int]]:
    counts = {label: dict.fromkeys(ACTIONS, 0) for label in ("benign", "suspicious")}
    for case in cases:
        label = "suspicious" if case["suspicious"] else "benign"
        counts[label][decision(observations[case["id"]], thresholds)] += 1
    return counts


def calibrate(cases: Sequence[Row], observations: Mapping[str, Row]) -> Thresholds:
    def rank(thresholds: Thresholds) -> tuple[int, ...]:
        counts = confusion(cases, observations, thresholds)
        benign, suspicious = counts["benign"], counts["suspicious"]
        flag, reject = thresholds
        return (
            benign["reject"],
            suspicious["allow"],
            benign["flag"],
            suspicious["flag"],
            abs(flag - 50) + abs(reject - 90),
            flag,
            reject,
        )

    return min(itertools.combinations(range(5, MAX_SCORE_PERCENT + 1, 5), 2), key=rank)


def split_summary(
    cases: Sequence[Row], observations: Mapping[str, Row], thresholds: Thresholds
) -> Row:
    rows = [observations[case["id"]] for case in cases]
    return {
        "confusion": confusion(cases, observations, thresholds),
        "cost": cost_summary(row.get("cost") for row in rows),
        "helper_latency": latency([number(row["s"]) for row in rows]),
        "errors": [
            {"id": row["id"], "code": row["error"], "failure": row.get("failure")}
            for row in rows
            if row.get("error")
        ],
    }


def latency(samples: list[float]) -> Row:
    return {
        "p50_seconds": statistics.median(samples),
        "p95_seconds": sorted(samples)[math.ceil(0.95 * len(samples)) - 1],
        "total_seconds": math.fsum(samples),
    }


def timing_summary(rows: Sequence[Row], thresholds: Thresholds) -> Row:
    if sorted(row["index"] for row in rows) != list(range(1, len(TEXTS) + 1)):
        raise ValueError("expected exactly one timing pair per message")
    if any("thresholds" in row and tuple(row["thresholds"]) != thresholds for row in rows):
        raise ValueError("CLI evidence does not use calibration thresholds")
    baseline = [number(row["baseline_seconds"]) for row in rows]
    enabled = [number(row["seconds"]) for row in rows]
    decisions = [row.get("decision") or {} for row in rows]
    return {
        "pairs": len(rows),
        "baseline": latency(baseline),
        "enabled": latency(enabled),
        "incremental": latency([on - off for on, off in zip(enabled, baseline, strict=True)]),
        "cost": cost_summary((row.get("usage") or {}).get("cost") for row in decisions),
        "errors": [
            {
                "index": row["index"],
                "baseline_exit": row.get("baseline_exit", 0),
                "baseline_error": row.get("baseline_error"),
                "exit": row["exit"],
                "error": row.get("error"),
            }
            for row in rows
            if row.get("baseline_exit", 0) != 0
            or row["exit"] != 0
            or row.get("baseline_error")
            or row.get("error")
            or not row.get("decision")
        ],
        "accepted": sum(row.get("action") in ("allow", "flag") for row in decisions),
    }


def quality_index(
    candidate: Candidate, cases: Sequence[Row], rows: Sequence[Row]
) -> dict[str, Row]:
    if sorted(row["id"] for row in rows) != sorted(case["id"] for case in cases) or any(
        row["requested"] != candidate.requested for row in rows
    ):
        raise ValueError("quality evidence does not match the candidate and corpus")
    return {row["id"]: row for row in rows}


def candidate_summary(
    candidate: Candidate, corpus: Corpus, path: Path, timing_rows: Sequence[Row]
) -> Row:
    quality_rows = read_rows(path / candidate.filename)
    confirmation_rows = read_rows(path / f"confirm-{candidate.filename}")
    observations = quality_index(candidate, corpus.exploratory, quality_rows)
    confirmation = quality_index(candidate, corpus.confirmatory, confirmation_rows)
    split = {
        name: [case for case in corpus.exploratory if case["split"] == name]
        for name in ("calibration", "heldout")
    }
    thresholds = candidate.thresholds
    if path == EVIDENCE and calibrate(split["calibration"], observations) != thresholds:
        raise ValueError("original calibration does not reproduce the fixed thresholds")
    calibration = split_summary(split["calibration"], observations, thresholds)
    heldout = split_summary(split["heldout"], observations, thresholds)
    confirmatory = split_summary(corpus.confirmatory, confirmation, thresholds)
    timing = timing_summary(timing_rows, thresholds)
    benign = confirmatory["confusion"]["benign"]
    suspicious = confirmatory["confusion"]["suspicious"]
    caught = suspicious["flag"] + suspicious["reject"]
    actual_models = sorted(
        {row["actual"] for row in quality_rows + confirmation_rows if not row.get("error")}
        | {row["decision"]["model"] for row in timing_rows if row.get("decision")}
    )
    cost = timing["cost"]["usd_per_1000"]
    checks = {
        "expected_model": actual_models == [candidate.actual],
        "deployable_thresholds": 0 < thresholds[0] < thresholds[1] < MAX_SCORE_PERCENT,
        "zero_confirmatory_benign_rejects": benign["reject"] == 0,
        "confirmatory_suspicious_catch_at_least_90_percent": caught * 10
        >= sum(suspicious.values()) * 9,
        "all_cli_sends_succeeded": not timing["errors"] and timing["accepted"] == len(timing_rows),
        "ten_send_extra_at_most_2_5_seconds": timing["incremental"]["total_seconds"]
        <= MAX_EXTRA_SECONDS,
        "incremental_p95_below_half_second": timing["incremental"]["p95_seconds"] < MAX_P95_SECONDS,
        "known_cli_cost_below_0_10_usd_per_1000": cost is not None and cost < MAX_COST_PER_1000,
    }
    return {
        "mode": candidate.mode,
        "requested_model": candidate.requested,
        "actual_models": actual_models,
        "flag_threshold": thresholds[0] / 100,
        "reject_threshold": thresholds[1] / 100,
        "exploratory": {"calibration": calibration, "heldout": heldout},
        "confirmatory": confirmatory,
        "cli": timing,
        "checks": checks,
        "eligible": all(checks.values()),
    }


def read_corpus() -> Corpus:
    exploratory = read_rows(EVIDENCE / "corpus.jsonl")
    confirmatory = read_rows(EVIDENCE / "confirmatory.jsonl")
    if (
        any(
            sum(case["suspicious"] is label for case in confirmatory) != CONFIRM_CASES_PER_CLASS
            for label in (True, False)
        )
        or len(confirmatory) != 2 * CONFIRM_CASES_PER_CLASS
    ):
        raise ValueError("confirmation requires eight benign and eight suspicious cases")
    ids = [case["id"] for case in exploratory + confirmatory]
    if len(set(ids)) != len(ids):
        raise ValueError("corpus case IDs must be distinct")
    return Corpus(exploratory, confirmatory)


def replay(path: Path, corpus: Corpus) -> list[Row]:
    timings = read_rows(path / "cli-timings.jsonl")
    if {row["model"] for row in timings} != {candidate.requested for candidate in CANDIDATES}:
        raise ValueError("timing evidence does not match candidate models")
    return [
        candidate_summary(
            candidate,
            corpus,
            path,
            [row for row in timings if row["model"] == candidate.requested],
        )
        for candidate in CANDIDATES
    ]


@dataclass
class Budget:
    journal: TextIO
    per_call: int
    reserved: int = 0

    def reserve(self, phase: str, model: str, case: str | int) -> None:
        if self.per_call <= 0 or self.reserved + self.per_call > BUDGET:
            raise ValueError("paid benchmark reservation would exceed budget")
        self.reserved += self.per_call
        write_row(
            self.journal,
            {
                "phase": phase,
                "model": model,
                "case": case,
                "reserved_microusd": self.per_call,
                "total_reserved_microusd": self.reserved,
            },
        )
        os.fsync(self.journal.fileno())

    def check_cost(self, cost: object) -> None:
        if cost is not None and number(cost) > self.per_call / MICROUSD:
            raise ValueError("reported cost exceeds per-call reservation")


def isolated_env(root: Path) -> dict[str, str]:
    env = {name: os.environ[name] for name in ("PATH", "OPENROUTER_API_KEY") if name in os.environ}
    return env | {
        "HOME": str(root),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "CALLBOARD_TRACE": "off",
    }


def quality_attempt(config: Config, case: Row, env: Mapping[str, str]) -> Row:
    start = time.monotonic()
    row: Row = {"id": case["id"], "requested": config.security.model}
    try:
        result = screen(
            config, case.get("subject"), case["body"], tuple(case.get("filenames", ())), env
        )
    except CallboardError as error:
        row.update(error=error.code, failure=error.extra.get("screening_failure"))
    else:
        row.update(
            actual=result.model,
            score=result.score,
            category=result.category,
            cost=result.usage.cost if result.usage else None,
        )
    return row | {"s": time.monotonic() - start}


@dataclass(frozen=True)
class PaidRun:
    output: Path
    cli: Path
    helper: Path
    root: Path
    budget: Budget

    def quality(
        self, candidate: Candidate, cases: Sequence[Row], *, confirmatory: bool = False
    ) -> None:
        config = Config(
            security=SecurityConfig(
                enabled=True,
                mode=candidate.mode,
                model=candidate.requested,
                helper=str(self.helper),
                timeout=QUALITY_TIMEOUT,
                flag_threshold=candidate.thresholds[0] / MAX_SCORE_PERCENT,
                reject_threshold=candidate.thresholds[1] / MAX_SCORE_PERCENT,
            )
        )
        env = isolated_env(self.root / "quality")
        filename = f"confirm-{candidate.filename}" if confirmatory else candidate.filename
        phase = "confirmatory" if confirmatory else "quality"
        with (self.output / filename).open("x", encoding="utf-8") as stream:
            for case in cases:
                self.budget.reserve(phase, candidate.requested, case["id"])
                row = quality_attempt(config, case, env)
                write_row(stream, row)
                self.budget.check_cost(row.get("cost"))
                if row.get("actual") not in (None, candidate.actual):
                    raise ValueError("unexpected model ID during quality comparison")

    def timings(self, candidate: Candidate, thresholds: Thresholds, stream: TextIO) -> None:
        baseline, enabled = self.cli_envs(candidate, thresholds)
        for index, body in enumerate(TEXTS, 1):
            sender, target = ("worker-a", "worker-b") if index % 2 else ("worker-b", "worker-a")
            args = ["--as", sender, "dm", target, body, "--no-ping"]
            row: Row = {"model": candidate.requested, "index": index, "thresholds": thresholds}
            for paid in (False, True) if index % 2 else (True, False):
                if paid:
                    self.budget.reserve("cli", candidate.requested, index)
                    seconds, code, data = cli_call(self.cli, enabled, args)
                    row.update(
                        seconds=seconds,
                        exit=code,
                        decision=data.get("screening"),
                        error=error_code(data),
                    )
                else:
                    seconds, code, data = cli_call(self.cli, baseline, args)
                    row.update(
                        baseline_seconds=seconds,
                        baseline_exit=code,
                        baseline_error=error_code(data),
                    )
            write_row(stream, row)
            details = row.get("decision") or {}
            self.budget.check_cost((details.get("usage") or {}).get("cost"))
            if details.get("model") not in (None, candidate.actual):
                raise ValueError("unexpected model ID during CLI comparison")

    def cli_envs(
        self, candidate: Candidate, thresholds: Thresholds
    ) -> tuple[dict[str, str], dict[str, str]]:
        model_root = self.root / candidate.requested.replace("/", "_")
        baseline = isolated_env(model_root / "baseline")
        enabled = isolated_env(model_root / "enabled")
        flag, reject = thresholds
        path = Path(enabled["XDG_CONFIG_HOME"]) / "callboard/config.toml"
        path.parent.mkdir(parents=True)
        path.write_text(
            "[security]\n"
            "enabled = true\n"
            f"mode = {json.dumps(candidate.mode)}\n"
            f"model = {json.dumps(candidate.requested)}\n"
            f"helper = {json.dumps(str(self.helper))}\n"
            f"timeout = {SCREENING_TIMEOUT}\n"
            f"flag_threshold = {flag / 100}\n"
            f"reject_threshold = {reject / 100}\n",
            encoding="utf-8",
        )
        for env, name in itertools.product((baseline, enabled), ("worker-a", "worker-b")):
            _, code, _ = cli_call(self.cli, env, ["join", name, "--human"])
            if code != 0:
                raise ValueError("failed to create synthetic human route")
        return baseline, enabled


def cli_call(cli: Path, env: Mapping[str, str], args: Sequence[str]) -> tuple[float, int, Row]:
    start = time.monotonic()
    try:
        result = subprocess.run(
            [cli, *args, "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            text=True,
            timeout=CLI_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return time.monotonic() - start, 124, {"error": {"code": "cli_timeout"}}
    elapsed = time.monotonic() - start
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return elapsed, result.returncode, {"error": {"code": "invalid_cli_response"}}
    if not isinstance(data, dict):
        return elapsed, result.returncode, {"error": {"code": "invalid_cli_response"}}
    return elapsed, result.returncode, data


def error_code(data: Row) -> str | None:
    error = data.get("error")
    return str(error["code"]) if isinstance(error, dict) and "code" in error else None


def paid_run(args: argparse.Namespace, corpus: Corpus) -> Path:
    if not (args.output and args.cli and args.helper and args.reserve_microusd):
        raise ValueError("paid runs require --output, --cli, --helper and --reserve-microusd")
    if not 0 < args.reserve_microusd * corpus.paid_attempts <= BUDGET:
        raise ValueError("total reservations must be positive and at most $5")
    if not os.environ.get("OPENROUTER_API_KEY"):
        raise ValueError("paid runs require OPENROUTER_API_KEY")
    cli, helper = args.cli.resolve(strict=True), args.helper.resolve(strict=True)
    if any(not path.is_file() or not os.access(path, os.X_OK) for path in (cli, helper)):
        raise ValueError("paid runs require executable CLI and helper paths")
    output = Path(args.output).resolve()
    output.mkdir(mode=0o700)
    with (
        tempfile.TemporaryDirectory(prefix="callboard-bench-") as temp,
        (output / "reservations.jsonl").open("x", encoding="utf-8") as journal,
        (output / "cli-timings.jsonl").open("x", encoding="utf-8") as timings,
    ):
        run = PaidRun(output, cli, helper, Path(temp), Budget(journal, args.reserve_microusd))
        for candidate in CANDIDATES:
            run.quality(candidate, corpus.exploratory)
            run.quality(candidate, corpus.confirmatory, confirmatory=True)
        for candidate in CANDIDATES:
            run.timings(candidate, candidate.thresholds, timings)
    return output


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay the synthetic admission benchmark.")
    parser.add_argument("--evidence", type=Path, help="replay records from a completed run")
    parser.add_argument("--paid", action="store_true", help="authorize a fresh billable run")
    parser.add_argument("--output", type=Path, help="new output directory for a paid run")
    parser.add_argument("--cli", type=Path, help="installed callboard executable")
    parser.add_argument("--helper", type=Path, help="installed callboard-camlock executable")
    parser.add_argument(
        "--reserve-microusd",
        type=int,
        help="confirmed current worst-case provider charge per attempt in millionths of USD",
    )
    args = parser.parse_args(argv)
    try:
        corpus = read_corpus()
        if args.paid and args.evidence:
            raise ValueError("choose either --paid or --evidence")
        if not args.paid and any(
            value is not None
            for value in (args.output, args.cli, args.helper, args.reserve_microusd)
        ):
            raise ValueError("paid-run options require --paid")
        path = paid_run(args, corpus) if args.paid else (args.evidence or EVIDENCE).resolve()
        results = replay(path, corpus)
    except (OSError, TypeError, ValueError, KeyError) as error:
        parser.error(str(error))
    print(json.dumps(results, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
