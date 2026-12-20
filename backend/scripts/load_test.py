"""Load, stress and WebSocket fan-out checks for the Mentor-Student API.

Usage (start the API first, e.g. ``uvicorn app.main:app --port 8765``):

    python scripts/load_test.py --mode all --base-url http://127.0.0.1:8765

The script registers throwaway accounts, so run it against a disposable
database (SQLite file or a staging Postgres), never production.
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from uuid import uuid4

import httpx
import websockets

PASSWORD = "load-test-password-123"


@dataclass
class Stats:
    latencies: list[float] = field(default_factory=list)
    statuses: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)
    labels: dict[str, list[float]] = field(default_factory=dict)

    def record(self, label: str, elapsed_ms: float, status: int | str) -> None:
        self.latencies.append(elapsed_ms)
        self.labels.setdefault(label, []).append(elapsed_ms)
        self.statuses[status] += 1
        if isinstance(status, int) and status >= 400:
            self.errors[status] += 1
        elif isinstance(status, str):
            self.errors[status] += 1

    def merge(self, other: "Stats") -> None:
        self.latencies.extend(other.latencies)
        self.statuses.update(other.statuses)
        self.errors.update(other.errors)
        for key, values in other.labels.items():
            self.labels.setdefault(key, []).extend(values)

    @property
    def total(self) -> int:
        return len(self.latencies)

    @property
    def error_count(self) -> int:
        return sum(self.errors.values())

    def percentile(self, values: list[float], pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        index = min(len(ordered) - 1, max(0, int(round((pct / 100) * (len(ordered) - 1)))))
        return ordered[index]

    def report(self, title: str, elapsed: float) -> None:
        print(f"\n=== {title} ===")
        print(f"requests: {self.total}  elapsed: {elapsed:.2f}s  rps: {self.total / elapsed:.1f}")
        if self.latencies:
            print(
                "latency ms: "
                f"p50={self.percentile(self.latencies, 50):.1f} "
                f"p95={self.percentile(self.latencies, 95):.1f} "
                f"p99={self.percentile(self.latencies, 99):.1f} "
                f"max={max(self.latencies):.1f} "
                f"avg={statistics.mean(self.latencies):.1f}"
            )
        print(f"errors: {self.error_count} ({100 * self.error_count / max(1, self.total):.2f}%) {dict(self.errors)}")
        print(f"statuses: {dict(self.statuses)}")
        for label, values in sorted(self.labels.items()):
            print(
                f"  {label:<28} n={len(values):<6} "
                f"p50={self.percentile(values, 50):.1f} p95={self.percentile(values, 95):.1f} "
                f"p99={self.percentile(values, 99):.1f}"
            )


async def timed(client: httpx.AsyncClient, stats: Stats, label: str, coro) -> httpx.Response | None:
    started = time.perf_counter()
    try:
        response = await coro
    except Exception as exc:  # noqa: BLE001 - test harness records any network failure
        stats.record(label, (time.perf_counter() - started) * 1000, type(exc).__name__)
        return None
    stats.record(label, (time.perf_counter() - started) * 1000, response.status_code)
    return response


async def register(client: httpx.AsyncClient, base: str, role: str) -> tuple[int, str]:
    response = await client.post(
        f"{base}/api/auth/register",
        json={
            "email": f"load-{role}-{uuid4().hex}@example.com",
            "password": PASSWORD,
            "role": role,
        },
    )
    response.raise_for_status()
    body = response.json()
    return body["user"]["id"], body["access_token"]


async def setup_accounts(
    client: httpx.AsyncClient, base: str, students: int, concurrency: int = 20
) -> tuple[tuple[int, str], list[tuple[int, str]]]:
    semaphore = asyncio.Semaphore(concurrency)

    async def limited(role: str) -> tuple[int, str]:
        async with semaphore:
            return await register(client, base, role)

    tasks = [limited("mentor")] + [limited("student") for _ in range(students)]
    results = await asyncio.gather(*tasks)
    return results[0], results[1:]


async def setup_sessions(
    client: httpx.AsyncClient, base: str, mentor: tuple[int, str], students: list[tuple[int, str]]
) -> list[dict]:
    mentor_id, mentor_token = mentor
    headers = {"Authorization": f"Bearer {mentor_token}"}
    semaphore = asyncio.Semaphore(20)

    async def create(student: tuple[int, str]) -> dict:
        student_id, student_token = student
        async with semaphore:
            response = await client.post(
                f"{base}/api/sessions/create",
                headers=headers,
                json={"student_id": student_id, "title": "Load test session"},
            )
            response.raise_for_status()
            session = response.json()
            join = await client.post(
                f"{base}/api/sessions/join?session_id={session['id']}",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            join.raise_for_status()
        return {
            "id": session["id"],
            "teacher_token": mentor_token,
            "student_token": student_token,
            "student_id": student_id,
            "teacher_id": mentor_id,
        }

    return await asyncio.gather(*(create(student) for student in students))


def client_for(concurrency: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        limits=httpx.Limits(max_connections=max(100, concurrency * 2), max_keepalive_connections=max(50, concurrency)),
    )


async def workload(
    base: str,
    sessions: list[dict],
    workers: int,
    duration: float,
    write_ratio: float,
    stats: Stats,
) -> None:
    deadline = time.monotonic() + duration

    async with client_for(workers) as client:

        async def worker(index: int) -> None:
            session = sessions[index % len(sessions)]
            headers = {"Authorization": f"Bearer {session['student_token']}"}
            sid = session["id"]
            iteration = 0
            while time.monotonic() < deadline:
                await timed(client, stats, "GET /sessions/{id}", client.get(f"{base}/api/sessions/{sid}", headers=headers))
                await timed(
                    client,
                    stats,
                    "GET /sessions/{id}/messages",
                    client.get(f"{base}/api/sessions/{sid}/messages", headers=headers),
                )
                if write_ratio and iteration % max(1, int(1 / write_ratio)) == 0:
                    await timed(
                        client,
                        stats,
                        "POST /sessions/{id}/notes",
                        client.post(
                            f"{base}/api/sessions/{sid}/notes",
                            headers=headers,
                            json={"content": f"note from worker {index} iteration {iteration}"},
                        ),
                    )
                if iteration % 4 == 0:
                    await timed(
                        client,
                        stats,
                        "GET /sessions",
                        client.get(f"{base}/api/sessions", headers=headers),
                    )
                if iteration % 5 == 0:
                    await timed(
                        client,
                        stats,
                        "GET /mentors",
                        client.get(f"{base}/api/mentors?available_only=false", headers=headers),
                    )
                iteration += 1

        await asyncio.gather(*(worker(i) for i in range(workers)))


async def run_load(base: str, users: int, duration: float, write_ratio: float) -> tuple[Stats, float]:
    async with client_for(50) as client:
        mentor, students = await setup_accounts(client, base, users)
        sessions = await setup_sessions(client, base, mentor, students)
    stats = Stats()
    started = time.perf_counter()
    await workload(base, sessions, users, duration, write_ratio, stats)
    elapsed = time.perf_counter() - started
    stats.report(f"Load: {users} concurrent students for {duration:.0f}s", elapsed)
    return stats, elapsed


async def run_stress(base: str, max_workers: int, duration: float) -> bool:
    account_count = min(max_workers, 120)
    async with client_for(50) as client:
        mentor, students = await setup_accounts(client, base, account_count)
        sessions = await setup_sessions(client, base, mentor, students)

    levels = []
    level = 10
    while level <= max_workers:
        levels.append(level)
        level *= 2

    print(f"\n=== Stress: ramp concurrency over {len(levels)} levels ===")
    for workers in levels:
        stats = Stats()
        started = time.perf_counter()
        await workload(base, sessions, workers, duration, write_ratio=0.25, stats=stats)
        elapsed = time.perf_counter() - started
        rps = stats.total / elapsed
        p95 = stats.percentile(stats.latencies, 95)
        error_rate = stats.error_count / max(1, stats.total)
        print(
            f"workers={workers:<4} rps={rps:8.1f} p50={stats.percentile(stats.latencies, 50):6.1f}ms "
            f"p95={p95:7.1f}ms p99={stats.percentile(stats.latencies, 99):7.1f}ms "
            f"errors={stats.error_count}/{stats.total} ({error_rate * 100:.2f}%) {dict(stats.errors)}"
        )
        if error_rate > 0.02 or p95 > 3000:
            print(f"STOP: degraded at {workers} workers (error_rate={error_rate:.1%}, p95={p95:.0f}ms)")
            return False
    print("Stress ramp completed without breaching the 2% error / 3s p95 threshold.")
    return True


async def run_ws(base: str, clients: int, messages: int, fanout: int = 2) -> tuple[bool, str]:
    async with client_for(20) as client:
        mentor, students = await setup_accounts(client, base, 1)
        sessions = await setup_sessions(client, base, mentor, students)
    session = sessions[0]
    ws_base = base.replace("http://", "ws://").replace("https://", "wss://")
    url = f"{ws_base}/ws/session/{session['id']}?token={session['teacher_token']}"
    expected = (clients - 1) * messages if fanout else messages
    received_counts: list[int] = []
    latencies: list[float] = []
    errors: list[str] = []

    async def one_client(index: int) -> None:
        received = 0
        send_times: dict[str, float] = {}
        try:
            async with websockets.connect(url, max_size=2**20, open_timeout=10) as ws:
                init = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                if init.get("type") != "init":
                    errors.append(f"client {index}: unexpected first frame {init.get('type')}")
                    return
                sent = asyncio.Event()

                async def receiver() -> None:
                    nonlocal received
                    while received < expected:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=15)
                        except (TimeoutError, websockets.ConnectionClosed):
                            return
                        frame = json.loads(raw)
                        if frame.get("type") == "chat":
                            received += 1
                            marker = frame.get("message", "")
                            if marker in send_times:
                                latencies.append((time.perf_counter() - send_times[marker]) * 1000)
                            elif len(send_times) >= 2000:
                                send_times.pop(next(iter(send_times)))

                recv_task = asyncio.create_task(receiver())
                for number in range(messages):
                    marker = f"ws-{index}-{number}"
                    send_times[marker] = time.perf_counter()
                    await ws.send(json.dumps({"type": "chat", "message": marker}))
                    await asyncio.sleep(0.02)
                sent.set()
                await recv_task
        except Exception as exc:  # noqa: BLE001
            errors.append(f"client {index}: {type(exc).__name__}: {exc}")
        received_counts.append(received)

    started = time.perf_counter()
    await asyncio.gather(*(one_client(i) for i in range(clients)))
    elapsed = time.perf_counter() - started
    total_expected = clients * expected
    total_received = sum(received_counts)
    stats = Stats()
    for value in latencies:
        stats.latencies.append(value)
    stats.report(f"WebSocket fan-out: {clients} clients x {messages} msgs", max(elapsed, 0.001))
    ok = not errors and total_received >= total_expected
    summary = (
        f"ws clients={clients} sent={clients * messages} expected_received={total_expected} "
        f"actual_received={total_received} errors={len(errors)} elapsed={elapsed:.2f}s"
    )
    print(summary)
    if errors:
        print("sample errors:", errors[:5])
    return ok, summary


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--mode", choices=["load", "stress", "ws", "all"], default="all")
    parser.add_argument("--users", type=int, default=100)
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--write-ratio", type=float, default=0.25)
    parser.add_argument(
        "--max-workers",
        type=int,
        default=80,
        help="Concurrency ceiling for the stress ramp; raise it to find where a deployment saturates.",
    )
    parser.add_argument("--ws-clients", type=int, default=40)
    parser.add_argument("--ws-messages", type=int, default=10)
    args = parser.parse_args(argv)
    base = args.base_url.rstrip("/")

    exit_code = 0
    if args.mode in ("load", "all"):
        stats, _ = await run_load(base, args.users, args.duration, args.write_ratio)
        if stats.error_count / max(1, stats.total) > 0.01:
            exit_code = 1
    if args.mode in ("stress", "all"):
        if not await run_stress(base, args.max_workers, min(args.duration, 5.0)):
            exit_code = 1
    if args.mode in ("ws", "all"):
        ok, _ = await run_ws(base, args.ws_clients, args.ws_messages)
        if not ok:
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
