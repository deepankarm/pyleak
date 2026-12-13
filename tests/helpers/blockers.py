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
