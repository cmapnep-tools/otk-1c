"""Блокировка копии ИБ между процессами: второй прогон на той же базе ждёт, по тайм-ауту — ib-busy (код 2);
завершился держатель (и аварийно) — блокировка свободна."""
import errno
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from _fs import rmtree_force
from otk_1c.errors import InfraError
from otk_1c.probes import iblock

SRC = str(Path(__file__).resolve().parent.parent / "src")
HOLDER = """
import os
import sys
from pathlib import Path
from otk_1c.probes import iblock
iblock.acquire(Path(sys.argv[1]), 5)
print(os.getpid(), flush=True)
if sys.stdin.readline().strip() == "crash":
    os._exit(17)  # без обработчиков завершения и явного снятия блокировки
"""


class IbLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = iblock.lock_file(self.tmp / "ib")

    def tearDown(self):
        iblock.release_all()
        rmtree_force(self.tmp)

    @contextmanager
    def holder(self, *, crash=False):
        env = {**os.environ, "PYTHONPATH": SRC + os.pathsep + os.environ.get("PYTHONPATH", "")}
        p = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.path)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=env)
        # На Windows процесс запуска venv может делегировать работу другому PID.
        try:
            yield int(p.stdout.readline())
        finally:
            p.communicate(input=b"crash\n" if crash else None, timeout=30)
            self.assertEqual(p.returncode, 17 if crash else 0)

    def test_file_next_to_ib(self):
        self.assertEqual(self.path, (self.tmp / "ib.otk-lock").resolve())
        server = iblock.lock_file(None, "/Ssrv/Base")
        self.assertEqual(server, iblock.lock_file(None, "/SSRV\\base"))   # регистр и разделитель — та же база
        self.assertNotEqual(server, iblock.lock_file(None, "/Ssrv/Other"))

    def test_reentrant(self):
        iblock.acquire(self.path, 1)
        iblock.acquire(self.path, 1)     # тот же процесс — не ждёт сам себя

    def test_lock_error_is_distinguished_from_contention(self):
        method = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        with mock.patch(method, side_effect=OSError(errno.ENOLCK, "lock slots exhausted")):
            with self.assertRaisesRegex(InfraError, "lock slots exhausted"):
                iblock.acquire(self.path, 0)
        iblock.acquire(self.path, 0)

    def test_second_run_waits_then_busy(self):
        with self.holder() as pid:
            waits = []
            with self.assertRaises(InfraError) as e:
                iblock.acquire(self.path, 1.5, log=waits.append)
            self.assertEqual(e.exception.code, "ib-busy")
            self.assertIn(f"PID {pid},", str(e.exception))
            self.assertEqual(len(waits), 1)
            self.assertIn(f"PID {pid},", waits[0])
        iblock.acquire(self.path, 10)    # держатель завершился — свободно

    def test_crashed_holder_releases(self):
        with self.holder(crash=True):
            with self.assertRaises(InfraError) as error:
                iblock.acquire(self.path, 0)
            self.assertEqual(error.exception.code, "ib-busy")
        iblock.acquire(self.path, 10)


if __name__ == "__main__":
    unittest.main()
