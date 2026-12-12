"""Entry point for a distributed Agent worker."""

import asyncio
import logging
import os
import signal
import sys
from functools import partial
from pathlib import Path

from ai_coding_harness.server.agent_worker import AgentWorker
from ai_coding_harness.server.multi_runtime import get_settings, open_worker_runtime
from ai_coding_harness.server.runtime import refresh_models
from ai_coding_harness.server.session_loader import load_worker_session

logger = logging.getLogger(__name__)


async def serve_worker() -> None:
    settings = get_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    async with open_worker_runtime(settings) as runtime:
        async def load_session(session_id: str):
            return await load_worker_session(
                settings=settings,
                database=runtime.database,
                manager=runtime.manager,
                cache=runtime.session_cache,
                public_id=session_id,
            )

        worker = AgentWorker(
            settings=settings,
            runs=runtime.runs,
            queue=runtime.run_jobs,
            session_loader=load_session,
            refresh_settings=partial(refresh_models, settings, runtime.database),
        )
        await runtime.run_jobs.prepare()
        ready_file = os.environ.get("HARNESS_WORKER_READY_FILE")
        shutdown_file = os.environ.get("HARNESS_WORKER_SHUTDOWN_FILE")

        async def watch_shutdown() -> None:
            if not shutdown_file:
                return
            while not Path(shutdown_file).exists():
                await asyncio.sleep(0.2)
            stop.set()

        watcher = asyncio.create_task(watch_shutdown())
        try:
            if ready_file:
                Path(ready_file).write_text("ready", encoding="utf-8")
            await worker.run(stop)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


def main() -> None:
    try:
        if sys.platform == "win32":
            from ai_coding_harness.api.serve import selector_loop_factory

            with asyncio.Runner(loop_factory=selector_loop_factory) as runner:
                runner.run(serve_worker())
        else:
            asyncio.run(serve_worker())
    except KeyboardInterrupt:
        logger.info("Agent worker 收到 KeyboardInterrupt")


if __name__ == "__main__":
    main()
