import argparse
import gc
import hashlib
import json
import os
import platform
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

from sqlalchemy import create_engine, insert
from sqlalchemy.orm import sessionmaker

runtime = tempfile.TemporaryDirectory()
os.environ["VAR_DIR"] = runtime.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.database import Base
from models.harness import HarnessEvent, HarnessSession
from harness import events as ev
from harness.session.projection import derive_messages
from harness.session.sqlite_store import SqliteSessionStore


def fixture(seq):
    turn, offset = divmod(seq, 100)
    fixed = {
        0: (ev.USER_MESSAGE, {"content": f"task {turn}"}),
        1: (ev.TURN_START, {}),
        2: (ev.STEP_START, {"step": 0}),
        96: (ev.ASSISTANT_MESSAGE, {"content": "response " * 93}),
        97: (ev.LLM_USAGE, {"prompt_tokens": 100}),
        98: (ev.STEP_END, {"step": 0}),
        99: (ev.TURN_END, {"outcome": "complete"}),
    }
    kind, payload = fixed.get(offset, (ev.ASSISTANT_CHUNK, {"delta": "response ", "reasoning": ""}))
    return dict(session_id="bench", seq=seq, type=kind, data=json.dumps(payload), time=seq)


def measure(load):
    gc.collect()
    start = time.perf_counter_ns()
    events = load()
    loaded = time.perf_counter_ns()
    messages = derive_messages(events, "offline")
    end = time.perf_counter_ns()
    return len(events), (loaded-start)/1e6, (end-loaded)/1e6, messages


def run(mode):
    engine = create_engine(f"sqlite:///{runtime.name}/bench.db")
    Base.metadata.create_all(engine)
    store = SqliteSessionStore(sessionmaker(engine))
    with engine.begin() as db:
        db.execute(insert(HarnessSession), dict(id="bench", user_id=1))
    previous = 0
    for size in (1000, 10000, 50000, 100000):
        with engine.begin() as db:
            for start in range(previous, size, 1000):
                db.execute(insert(HarnessEvent), [fixture(seq) for seq in range(start, start+1000)])
        previous = size
        if mode == "baseline":
            load = lambda: store.read("bench")
        else:
            from harness.session.view import EventView
            load = lambda: EventView(store, "bench").sync()
        measure(load)
        samples = [measure(load)[:3] for repeat in range(5)]
        tracemalloc.start()
        rows, _, _, messages = measure(load)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert len(messages) == size // 50 + 1
        print(json.dumps(dict(mode=mode, python=platform.python_version(), events=size,
            rows=rows, read_ms=statistics.median(sample[1] for sample in samples),
            projection_ms=statistics.median(sample[2] for sample in samples),
            peak_bytes=peak, samples=samples,
            digest=hashlib.sha256(json.dumps(messages).encode()).hexdigest())), flush=True)
    engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["baseline", "optimized"])
    run(parser.parse_args().mode)
