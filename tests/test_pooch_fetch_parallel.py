"""Parallel downloads into one pooch cache (https://github.com/fatiando/pooch/issues/555)."""
import functools
import http.server
import multiprocessing
import os
import threading
import time

import pooch

from mccode_antlr.reader.registry import pooch_fetch

NAMES = [f'd{i}/e{i}/f.txt' for i in range(100)]


def _fetch_names(args):
    port, cache, names = args
    p = pooch.create(path=cache, base_url=f'http://127.0.0.1:{port}/',
                     registry={name: None for name in names})
    failed = []
    for name in names:
        try:
            pooch_fetch(p, name)
        except Exception as error:
            failed.append(f'{name}: {error!r}')
    return failed


def _fetch_all(args):
    port, cache = args
    return _fetch_names((port, cache, NAMES))


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def test_parallel_fetch_into_new_directories(tmp_path):
    served = tmp_path / 'served'
    for name in NAMES:
        (served / name).parent.mkdir(parents=True)
        (served / name).write_text(name)
    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0), functools.partial(_QuietHandler, directory=str(served)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    level = pooch.get_logger().level
    pooch.get_logger().setLevel('WARNING')
    try:
        with multiprocessing.Pool(8) as pool:
            results = pool.map(_fetch_all, [(server.server_address[1], str(tmp_path / 'cache'))] * 8)
    finally:
        pooch.get_logger().setLevel(level)
        server.shutdown()
    assert [f for failed in results for f in failed] == []
    for name in NAMES:
        assert (tmp_path / 'cache' / name).read_text() == name


def test_fetch_retried_on_permission_error(tmp_path):
    class FlakyPooch:
        abspath = tmp_path
        calls = 0

        def fetch(self, filename):
            self.calls += 1
            if self.calls < 3:
                raise PermissionError('in use by another process')
            return str(tmp_path / filename)

    flaky = FlakyPooch()
    assert pooch_fetch(flaky, 'd/f.txt') == tmp_path / 'd' / 'f.txt'
    assert flaky.calls == 3


class _CountingHandler(_QuietHandler):
    #Slow responses, so that the processes' downloads overlap:
    def do_GET(self):
        with self.server.lock:
            self.server.requests[self.path] = self.server.requests.get(self.path, 0) + 1
        time.sleep(0.2)
        super().do_GET()


def test_parallel_fetch_downloads_each_file_once(tmp_path):
    # Only one process puts a file in place (on Windows, a process replacing it
    # makes the others fail to replace or read it):
    names = NAMES[:5]
    served = tmp_path / 'served'
    for name in names:
        (served / name).parent.mkdir(parents=True)
        (served / name).write_text(name)
    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0), functools.partial(_CountingHandler, directory=str(served)))
    server.lock = threading.Lock()
    server.requests = {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    level = pooch.get_logger().level
    pooch.get_logger().setLevel('WARNING')
    try:
        with multiprocessing.Pool(8) as pool:
            results = pool.map(_fetch_names, [(server.server_address[1], str(tmp_path / 'cache'),
                                               names)] * 8)
    finally:
        pooch.get_logger().setLevel(level)
        server.shutdown()
    assert [f for failed in results for f in failed] == []
    assert server.requests == {f'/{name}': 1 for name in names}
    for name in names:
        assert (tmp_path / 'cache' / name).read_text() == name
    assert list((tmp_path / 'cache').rglob('*.lock')) == []


def test_stale_download_lock_is_taken_over(tmp_path):
    from mccode_antlr.reader.registry import _download_lock
    target = tmp_path / 'f.txt'
    lock = tmp_path / 'f.txt.lock'
    lock.touch()
    old = time.time() - 3600
    os.utime(lock, (old, old))
    with _download_lock(target, timeout=60):
        assert lock.exists()
    assert not lock.exists()
