import asyncio
import re
import time

from pyleak import no_event_loop_blocking


@no_event_loop_blocking(action="raise")
async def decorated_blocker():
    time.sleep(0.5)


async def async_blocker():
    time.sleep(0.5)


def sync_blocker():
    time.sleep(0.5)


def gil_holding_blocker():
    # catastrophic backtracking runs entirely in C without releasing the GIL
    re.match(r"(a+)+$", "a" * 25 + "b")


@no_event_loop_blocking(action="raise")
async def shared_decorated(block: bool):
    await asyncio.sleep(0.05)
    if block:
        time.sleep(0.5)
    await asyncio.sleep(0.6)


async def delayed_blocker(delay: float):
    await asyncio.sleep(delay)
    time.sleep(0.5)


def subprocess_blocker():
    import subprocess
    import sys

    subprocess.run(
        [sys.executable, "-c", "import time; time.sleep(0.5)"], capture_output=True
    )


def cpu_bound_blocker():
    # pure-Python CPU work whose stack keeps changing (varying recursion depth)
    def walk(depth):
        if depth:
            return walk(depth - 1)
        return sum(range(200))

    deadline = time.perf_counter() + 0.5
    i = 0
    while time.perf_counter() < deadline:
        walk(i % 40)
        i += 1
