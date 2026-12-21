"""Isolated Windows WebView2 replay and offline, redacted timeline analysis (#1105)."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import redirect_stdout
import io
import json
import math
import os
from pathlib import Path
import platform
import subprocess
from threading import Timer
import tempfile
import time
from typing import Any


def distribution(values: list[float]) -> dict[str, float | int] | None:
    if not values:
        return None
    ordered = sorted(values)
    return {"n": len(values), "p50": round(ordered[math.ceil(len(values) * .5) - 1], 3),
            "p95": round(ordered[math.ceil(len(values) * .95) - 1], 3), "max": round(ordered[-1], 3)}


PAIRS = [("recognition", "confirmed"), ("confirmed", "written"), ("written", "sent"),
         ("sent", "receive"), ("receive", "commit"), ("commit", "frame"),
         ("confirmed", "commit"), ("confirmed", "frame")]


def summarize(path: Path, source: str = "island", *, pool: dict[str, list[float]] | None = None) -> dict[str, Any]:
    """Pair one notification to the first commit of its version in the same window.

    The complete UI population also includes initial and recovered snapshots. Each
    frame belongs only to the most recent matching commit in that lifecycle.
    """
    counts: Counter[str] = Counter()
    notifications: dict[tuple[int, str, int], dict[str, int]] = {}
    commits: list[dict[str, int]] = []
    latest: dict[tuple[int, str, int], dict[str, int]] = {}
    first: dict[tuple[int, str, int], dict[str, int]] = {}
    dropped = invalid = window = 0
    ended = False
    sources = {"island", "stats", "resident", "host", "debug"}
    stages = {"receive", "duplicate", "gap", "read", "coalesced", "unchanged", "recovery", "timeout",
              "commit", "frame", "create", "destroy", "fish", "insect", "shore", "show", "hide", "shutdown"}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            ended = False
            try:
                row = json.loads(line)
                who, stage = row["source"], row["stage"]
                if who not in sources or stage not in stages:
                    raise ValueError
                dropped = max(dropped, int(row["dropped"]))
                counts[f"{who}.{stage}"] += 1
                ended = who == "host" and stage == "shutdown"
                if who == source and stage in ("create", "destroy"):
                    window += 1
                if not row.get("session"):
                    continue
                key = (window, row["session"], int(row["revision"]))
                at = int(row["at_us"])
                if who == source and stage == "commit":
                    commit = {"commit": at}
                    commits.append(commit)
                    first.setdefault(key, commit)
                    latest[key] = commit
                elif who == source and stage == "frame" and key in latest:
                    latest.pop(key)["frame"] = at
                elif who == "host" and stage == "receive":
                    event = notifications.setdefault(key, {"receive": at})
                    for name in ("recognition", "confirmed", "written", "sent"):
                        value = (row.get("timing") or {}).get(name + "_us")
                        if type(value) is int:
                            event[name] = value
            except (ValueError, KeyError, TypeError, AttributeError):
                invalid += 1
    for key, point in notifications.items():
        point.update(first.get(key, {}))
    timings = {}
    for start, end in PAIRS:
        values = []
        for point in notifications.values():
            if start not in point or end not in point:
                continue
            elapsed = point[end] - point[start]
            if elapsed < 0:
                invalid += 1
                continue
            values.append(elapsed / 1000)
        name = f"{start}_to_{end}"
        timings[name] = distribution(values)
        if pool is not None:
            pool.setdefault(name, []).extend(values)
    frames = [(c['frame'] - c['commit']) / 1000 for c in commits if c.get('frame', -1) >= c['commit']]
    if pool is not None:
        pool.setdefault('all_commits_to_frame', []).extend(frames)
    return {"source": source, "counts": dict(counts), "timings_ms": timings,
            "all_commits_to_frame_ms": distribution(frames), "commits_without_frame": len(commits) - len(frames),
            "received_without_commit": sum("commit" not in p for p in notifications.values()),
            "clean_shutdown": ended, "dropped": dropped, "invalid_rows_or_deltas": invalid}


def aggregate(paths: list[Path], source: str = 'island') -> dict[str, Any]:
    pool: dict[str, list[float]] = {}
    runs = [summarize(path, source, pool=pool) for path in paths]
    return {'runs': runs, 'pooled_ms': {k: distribution(v) for k, v in pool.items()}}


def validate_replay(rows: list[dict[str, Any]], report: dict[str, Any], seconds: int) -> list[list[int]]:
    windows: list[list[int]] = []
    opened = False
    for row in rows:
        if row['source'] != 'island':
            continue
        if row['stage'] == 'create':
            windows.append([])
            opened = True
        elif row['stage'] == 'destroy':
            opened = False
        elif row['stage'] == 'commit':
            if not opened:
                raise RuntimeError('commit outside a live window')
            windows[-1].append(row['revision'])
    # A show reloads revision 100 after the hidden component invalidates its loader.
    counts = report['counts']
    required = {'host.duplicate': 2, 'host.gap': 3, 'host.receive': seconds + 3,
                'island.create': 2, 'island.destroy': 2, 'island.hide': 1, 'island.show': 1}
    # Initial load, show, settlement and recreation have no paired notification.
    # Missing callbacks there would silently bias the all-commit distribution.
    frames = report['all_commits_to_frame_ms']
    if (windows != [[100, 100, 101, 102, 104, 105], list(range(105, 106 + seconds))]
            or report['commits_without_frame'] or not frames or frames['n'] != sum(map(len, windows))
            or any(counts.get(k) != v for k, v in required.items())
            or not report['clean_shutdown'] or report['dropped'] or report['received_without_commit']
            or report['invalid_rows_or_deltas'] or any(
                not metric or metric['n'] != seconds + 3
                for key, metric in report['timings_ms'].items() if not key.startswith('recognition_'))):
        raise RuntimeError(f'incomplete replay, inspect timeline: {windows}, {counts}')
    return windows


class Gpu:
    """PDH English counter names work on localized Windows. Missing counters are null."""
    def __init__(self):
        import win32pdh as pdh  # ty: ignore[import-not-found]
        self.pdh = pdh
        self.query = pdh.OpenQuery()
        self.counters = {}
        for metric, path in {
            "gpu_engine_sum_pct": r"\GPU Engine(*)\Utilization Percentage",
            "dedicated_mib": r"\GPU Process Memory(*)\Dedicated Usage",
            "shared_mib": r"\GPU Process Memory(*)\Shared Usage",
        }.items():
            try:
                self.counters[metric] = pdh.AddEnglishCounter(self.query, path)
            except pdh.error:
                self.counters[metric] = None

    def sample(self, pids: set[int]) -> dict[str, float | None]:
        pdh = self.pdh
        result: dict[str, float | None] = {key: None for key in self.counters}
        try:
            pdh.CollectQueryData(self.query)
        except pdh.error:
            return result
        for metric, counter in self.counters.items():
            if counter is None:
                continue
            try:
                readings = pdh.GetFormattedCounterArray(counter, pdh.PDH_FMT_DOUBLE)
                values = [v for k, v in readings.items() if k.startswith('pid_') and int(k.split('_')[1]) in pids]
                if values:
                    result[metric] = round(sum(values) / (1 if metric.endswith('pct') else 1048576), 3)
            except (pdh.error, ValueError):
                continue
        return result


def sample_tree(root: Any, gpu: Gpu) -> dict[str, Any]:
    import psutil  # ty: ignore[import-not-found]
    pids = set()
    cpu = private = handles = switches = 0
    processes = [root, *root.children(recursive=True)]
    for proc in processes:
        try:
            with proc.oneshot():
                memory = proc.memory_info().private
                times = proc.cpu_times()
                count = proc.num_handles()
                context = proc.num_ctx_switches()
            pids.add(proc.pid)
            cpu += times.user + times.system
            private += memory
            handles += count
            switches += context.voluntary + context.involuntary
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    failed = len(processes) - len(pids)
    metrics = gpu.sample(pids)
    return {"processes": len(processes), "sampled": len(pids), "failed": failed,
            "private_mib": None if failed else round(private / 1048576, 3), "handles": None if failed else handles,
            "cpu_seconds": cpu, "switches": switches, "at": time.monotonic(), "pids": pids,
            **{k: None if failed else v for k, v in metrics.items()}}


def run(exe: Path, directory: Path, seconds: int, diagnostics: bool) -> dict[str, Any]:
    import psutil  # ty: ignore[import-not-found]
    from maapetit.agent import client_events, fishing_stats

    directory.mkdir(parents=True, exist_ok=False)
    samples = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        root = Path(scratch)
        (root / '.island-replay').touch()
        tracker = fishing_stats.FishingSessionTracker('coastal', root=root, meta={'maa_task_id': 1})
        tracker.session_id = 'coastal-0123456789'
        # Seed one real committed ledger at 100. The first visible revision is 101.
        with redirect_stdout(io.StringIO()):
            for _ in range(100):
                tracker.record_catch('蓝带荷包鱼', casts=tracker.catches + 1)
        env = dict(os.environ, MAAPETIT_ISLAND_DIAGNOSTICS='1' if diagnostics else '0')
        gpu = Gpu()
        host = subprocess.Popen([str(exe)], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, encoding='utf-8', env=env)
        assert host.stdin and host.stdout
        process = psutil.Process(host.pid)

        def send(line: str):
            assert host.stdin
            host.stdin.write(line.rstrip() + '\n')
            host.stdin.flush()

        def reply() -> str:
            assert host.stdout
            watchdog = Timer(15, host.kill)
            watchdog.start()
            try:
                response = host.stdout.readline().strip()
                if not response:
                    raise RuntimeError(f'benchmark host closed or timed out ({host.poll()})')
                return response
            finally:
                watchdog.cancel()

        def command(name: str):
            send(name)
            if reply() != 'ok':
                raise RuntimeError(f'benchmark command failed: {name}')

        checks = []

        def check(revision: int, seq: int = 1):
            expected = {'visible': seq != 2, 'active': seq != 4, 'revision': revision, 'seq': seq}
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                send('check')
                if json.loads(reply()) == expected:
                    checks.append(expected)
                    return
                time.sleep(.1)
            raise RuntimeError(f'production React state not confirmed: {expected}')

        def capture() -> str:
            with redirect_stdout(io.StringIO()) as pipe:
                tracker.record_catch('蓝带荷包鱼', casts=tracker.catches + 1)
            value = pipe.getvalue()
            if not value.startswith(client_events.HARVEST_SESSION_EVENT_PREFIX):
                raise RuntimeError('no commit from replay agent')
            return value

        def phase(name: str, active: bool = False):
            print(directory.name, name, flush=True)
            prev = sample_tree(process, gpu)
            for _ in range(seconds):
                if active:
                    send(capture())
                time.sleep(1)
                row = sample_tree(process, gpu)
                elapsed = row['at'] - prev['at']
                row['elapsed_s'] = round(elapsed, 6)
                stable = not (row['failed'] or prev['failed']) and row['pids'] == prev['pids']
                for metric, field, scale in [('cpu_core_pct', 'cpu_seconds', 100), ('switches_per_s', 'switches', 1)]:
                    delta = row[field] - prev[field]
                    row[metric] = round(scale * delta / elapsed, 3) if stable and delta >= 0 else None
                samples.append({'phase': name, **{k: v for k, v in row.items() if k not in ('at', 'pids', 'cpu_seconds', 'switches')}})
                prev = row

        try:
            if reply() != 'host-ready':
                raise RuntimeError('benchmark host startup failed')
            phase('off')
            command('open')
            time.sleep(3)
            check(100)
            phase('idle')
            check(100)
            # Same active task, animation configuration and ledger on both sides.
            command('hide')
            check(0, 2)
            phase('hidden')
            check(0, 2)
            command('show')
            check(100, 3)
            time.sleep(.5)
            send(capture())  # 101
            check(101, 3)
            second = capture()
            send(second)
            send(second)
            check(102, 3)
            late = capture()
            send(capture())  # 104
            send(late)
            check(104, 3)
            capture()  # 105: deliberately withhold the notification
            command('stop')
            check(105, 4)
            time.sleep(1)
            command('close')
            time.sleep(1)
            command('open')
            time.sleep(2)
            check(105)
            phase('active', True)
            check(105 + seconds)
            command('close')
            time.sleep(.5)
            send('quit')
            if host.wait(timeout=15) != 0:
                raise RuntimeError('benchmark host exited abnormally')
        finally:
            if host.poll() is None:
                host.kill()
                host.wait()
            gpu.pdh.CloseQuery(gpu.query)
        report: dict[str, Any] = {'windows': platform.version(), 'diagnostics': diagnostics, 'samples': samples, 'react_checks': checks}
        if any(r['sampled'] < 2 for r in samples if r['phase'] != 'off'):
            raise RuntimeError('WebView2 process tree missing')
        if diagnostics:
            timeline = directory / 'island-timeline.jsonl'
            timeline.write_bytes((root / timeline.name).read_bytes())
            report['trace'] = summarize(timeline)
            rows = [json.loads(line) for line in timeline.read_text(encoding='utf-8').splitlines()]
            report['replay_commits'] = validate_replay(rows, report['trace'], seconds)
        elif (root / 'island-timeline.jsonl').exists():
            raise RuntimeError('unexpected trace with diagnostics disabled')
        (directory / 'samples.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--timeline', type=Path, nargs='+', help='analyze one or more existing desktop timelines')
    parser.add_argument('--source', choices=['stats', 'island'], default='island')
    parser.add_argument('--exe', type=Path)
    parser.add_argument('--out', type=Path, default=Path('.build/island-baseline'))
    parser.add_argument('--seconds', type=int, default=10)
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--without-trace', action='store_true')
    args = parser.parse_args()
    if args.timeline:
        result = summarize(args.timeline[0], args.source) if len(args.timeline) == 1 else aggregate(args.timeline, args.source)
        print(json.dumps(result, indent=2))
        return
    if os.name != 'nt' or not args.exe or args.exe.name != 'island_baseline.exe' or args.seconds < 1 or args.repeat < 1:
        parser.error('specify the Windows island_baseline.exe and positive durations/counts')
    os.environ.update(PI_MAAPETIT_RUN_PLAN=json.dumps({'schema_version': 1, 'id': 'island-replay'}),
                      PI_MAAPETIT_ACCOUNT_REF_KEY='synthetic-only', PI_MAAPETIT_FISHING_STATS='1',
                      PI_MAAPETIT_ISLAND_TIMING='0' if args.without_trace else '1')
    reports = [run(args.exe.resolve(), args.out / f'run-{i + 1}', args.seconds, not args.without_trace)
               for i in range(args.repeat)]
    summary = {}
    for phase in ('off', 'idle', 'hidden', 'active'):
        rows = [row for report in reports for row in report['samples'] if row['phase'] == phase]
        summary[phase] = {metric: distribution([r[metric] for r in rows if r[metric] is not None])
                          for metric in rows[0] if metric != 'phase'}
    if not args.without_trace:
        summary['timeline'] = aggregate(sorted(args.out.glob('run-*/island-timeline.jsonl')))
    (args.out / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
