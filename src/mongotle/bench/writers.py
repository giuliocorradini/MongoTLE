"""writers.py

Parallel writers that start together, to time a load without the start-up of the processes.
"""

import multiprocessing
import time
from collections.abc import Callable
from threading import BrokenBarrierError


def run_writers(n_writers: int, prepare: Callable[[int], Callable[[], int]]) -> tuple[int, float]:
    """Run ``n_writers`` processes; return the documents written and the seconds from the first start to the last end.

    In each process ``prepare(writer)`` runs before the common start and returns the function to time, which
    returns the number of documents written. The processes are forked, so they share the data of the caller.
    """

    context = multiprocessing.get_context("fork")
    start, outcomes = context.Barrier(n_writers), context.Queue()

    def run(writer: int) -> None:

        try:
            write = prepare(writer)
            start.wait()
            started = time.time()
            outcomes.put((write(), started, time.time(), None))
        except BrokenBarrierError:
            outcomes.put((0, 0.0, 0.0, None))  # another writer failed and reports the error
        except Exception as error:
            start.abort()
            outcomes.put((0, 0.0, 0.0, repr(error)))

    processes = [context.Process(target=run, args=(writer,)) for writer in range(n_writers)]

    for process in processes:
        process.start()

    results = [outcomes.get() for _ in processes]

    for process in processes:
        process.join()

    documents, starts, ends, errors = zip(*results, strict=True)
    if any(errors):
        raise RuntimeError(f"writers failed: {[error for error in errors if error]}")

    return sum(documents), max(ends) - min(starts)
