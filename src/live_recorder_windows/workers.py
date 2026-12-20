"""管理プロセスが終了期限と未回収を管理する同期処理用。"""

import asyncio
import os
import threading
from collections import deque
from concurrent.futures import Executor, Future


class OwnedExecutor(Executor):
    """管理プロセス専用。同期処理の回収をサービスの停止期限内に限る。"""

    def __init__(self, name, limit=None):
        self._name = name
        self._limit = limit or min(32, (os.cpu_count() or 1) + 4)
        self._condition = threading.Condition()
        self._threads = []
        self._queue = deque()
        self._closing = False
        self._busy = 0

    def submit(self, fn, /, *args, **kwargs):
        with self._condition:
            if self._closing:
                raise RuntimeError("同期処理は停止中です")
            if len(self._threads) <= self._busy + len(self._queue) and len(self._threads) < self._limit:
                thread = threading.Thread(target=self._run, name=self._name, daemon=True)
                thread.start()
                self._threads.append(thread)
            result = Future()
            self._queue.append((result, fn, args, kwargs))
            self._condition.notify()
            return result

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closing or self._queue)
                if not self._queue:
                    return
                result, fn, args, kwargs = self._queue.popleft()
                if not result.set_running_or_notify_cancel():
                    del result, fn, args, kwargs
                    continue
                self._busy += 1
            try:
                result.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                del result, fn, args, kwargs
                with self._condition:
                    self._busy -= 1

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._condition:
            self._closing = True
            if cancel_futures:
                while self._queue:
                    self._queue.popleft()[0].cancel()
            self._condition.notify_all()
        if wait:
            for thread in self._threads:
                thread.join()

    def remaining(self):
        return sum(thread.is_alive() for thread in self._threads)


class ServiceSelectorLoop(asyncio.SelectorEventLoop):
    # asyncio.run の既定executorは最大300秒待ち、Python終了時にも全員をjoinする。
    # 専用ループの to_thread だけを分離し、明示指定されたexecutorには介入しない。
    def __init__(self, name="web-request", *, join_on_close=False):
        super().__init__()
        self.workers = OwnedExecutor(name)
        self._join_on_close = join_on_close

    def run_in_executor(self, executor, func, *args):
        return super().run_in_executor(self.workers if executor is None else executor, func, *args)

    def close(self):
        self.workers.shutdown(wait=self._join_on_close, cancel_futures=True)
        super().close()
