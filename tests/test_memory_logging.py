"""Multi-process rotation on the same file, including Windows workers."""

import logging
import multiprocessing

from ai_coding_harness.config import Settings
from ai_coding_harness.observability.logging import setup_logging


def _write(directory, worker):
    settings = Settings(_env_file=None, log_dir=str(directory), log_max_bytes=1024, log_backup_count=30)
    setup_logging(settings, worker_log_id=worker)
    logger = logging.getLogger("ai_coding_harness.server.repository_memory")
    for i in range(36):
        logger.info("repository_memory refresh_id=%s-%03d", worker, i)
    logging.shutdown()


def test_worker_rotation_and_routing(tmp_path):
    spawn = multiprocessing.get_context("spawn")
    processes = [spawn.Process(target=_write, args=(tmp_path, name)) for name in ("one", "two")]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
        assert process.exitcode == 0
    files = [p for p in tmp_path.glob("repository_memory.log*") if p.suffix != ".lock"]
    assert 1 < len(files) <= 31
    lines = [line for path in files for line in path.read_text(encoding="utf-8").splitlines()]
    assert sorted(line.split("refresh_id=")[1] for line in lines) == sorted(
        f"{name}-{i:03d}" for name in ("one", "two") for i in range(36)
    )
    for path in (tmp_path / "workers").glob("*.log"):
        assert "repository_memory" not in path.read_text(encoding="utf-8")
