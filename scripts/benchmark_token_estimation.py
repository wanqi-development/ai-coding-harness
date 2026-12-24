"""Benchmark local token estimation with synthetic Coding Agent requests."""

import argparse
import json
import statistics
import tracemalloc
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from ai_coding_harness.agent.tokens.estimator import RequestTokenCounter, TokenEstimator
from ai_coding_harness.agent.tokens.registry import TokenizerRegistry
from ai_coding_harness.agent.tokens.types import TokenRoute


def measure(factory, route, size):
    history = [
        {
            "role": "tool",
            "tool_call_id": str(i),
            "content": f"文件 {i}\n" + "+ def parse(data): return data.get('config')\n" * 48,
        }
        for i in range(size)
    ]
    payload = {"messages": history}
    times = []
    for _ in range(5):
        start = perf_counter()
        result = factory.estimate_request(route, payload)
        times.append((perf_counter() - start) * 1000)
    selection = factory.counter(route).selection
    original_count = selection.tokenizer.count
    calls = 0

    def count(text):
        nonlocal calls
        calls += 1
        return original_count(text)

    counter = RequestTokenCounter(
        replace(selection, tokenizer=replace(selection.tokenizer, count=count))
    )
    start = perf_counter()
    for cutoff in range(min(size, 16)):
        counter.count_history(history[cutoff:])
    slice_ms = (perf_counter() - start) * 1000
    tracemalloc.start()
    factory.estimate_request(route, payload)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "messages": size,
        "tokenizer": result.tokenizer_id,
        "tokens": result.raw_tokens,
        "first_ms": round(times[0], 2),
        "warm_ms_median": round(statistics.median(times[1:]), 2),
        "candidate_slices": min(size, 16),
        "slice_ms": round(slice_ms, 2),
        "slice_encoding_calls": calls,
        "peak_python_kib": round(peak / 1024, 2),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gpt-4o")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--encoding-dir", type=Path)
    arguments = parser.parse_args()
    estimator = TokenEstimator(TokenizerRegistry(arguments.manifest, arguments.encoding_dir))
    route = TokenRoute("benchmark", "chat_completions", arguments.model)
    for size in (8, 64, 256):
        print(json.dumps(measure(estimator, route, size)))


if __name__ == "__main__":
    main()
