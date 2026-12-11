"""文件卡实现：每卡一个 72*4096 字节文件，write 返回前 fsync 持久。

另提供可选的暂停钩子，用于演示“首字节起任意长度前缀半写”：
在指定页的某次 write 上，只持久指定长度前缀后阻塞，等待外部放行
（或放行并由测试制造强停），再补写剩余部分。
"""

import os
import threading

from .core import CARD_PAGES, PAGE_SIZE


def _pwrite_all(fd, data, offset):
    view = memoryview(data)
    done = 0
    while done < len(view):
        n = os.pwrite(fd, view[done:], offset + done)
        if n <= 0:
            raise OSError("pwrite 短写失败")
        done += n


class FileCard:
    def __init__(self, path, pages=CARD_PAGES):
        self.path = path
        self._size = pages * PAGE_SIZE
        created = not os.path.exists(path)
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        if os.fstat(self._fd).st_size != self._size:
            if os.fstat(self._fd).st_size != 0:
                raise ValueError("卡文件大小不符：%s" % path)
            os.ftruncate(self._fd, self._size)
            os.fsync(self._fd)
        self._page_locks = [threading.Lock() for _ in range(pages)]
        # 暂停钩子：pred(page) 返回 (前缀长度, Event)；只触发一次。
        self._pause_lock = threading.Lock()
        self._pause_pred = None
        self._pause_armed = False
        self._pause_fired = False
        self.created = created

    def arm_pause(self, predicate):
        """注册一次性暂停条件；predicate(p) 返回 (前缀长度, Event) 或 None。"""
        with self._pause_lock:
            self._pause_pred = predicate
            self._pause_armed = True
            self._pause_fired = False

    @property
    def pause_fired(self):
        with self._pause_lock:
            return self._pause_fired

    def read(self, page):
        if not (0 <= page < CARD_PAGES):
            raise IndexError("页号超出 0..%d" % (CARD_PAGES - 1))
        data = b""
        with self._page_locks[page]:
            off = page * PAGE_SIZE
            while len(data) < PAGE_SIZE:
                chunk = os.pread(self._fd, PAGE_SIZE - len(data),
                                 off + len(data))
                if not chunk:
                    raise OSError("卡文件意外结束")
                data += chunk
        return data

    def write(self, page, data):
        if not (0 <= page < CARD_PAGES):
            raise IndexError("页号超出 0..%d" % (CARD_PAGES - 1))
        if len(data) != PAGE_SIZE:
            raise ValueError("整页写必须恰好 %d 字节" % PAGE_SIZE)
        offset = page * PAGE_SIZE
        with self._pause_lock:
            pause = None
            if self._pause_armed and not self._pause_fired:
                pause = self._pause_pred(page)
                if pause is not None:
                    prefix, event = pause
                    self._pause_fired = True
                    self._pause_armed = False
        if pause is None:
            with self._page_locks[page]:
                _pwrite_all(self._fd, data, offset)
                os.fsync(self._fd)
            return
        prefix, event = pause
        # 半写：只持久前缀并 fsync；等待放行期间不持有页锁，
        # 以便其他线程在放行前读取该页的真实半写状态。
        with self._page_locks[page]:
            _pwrite_all(self._fd, data[:prefix], offset)
            os.fsync(self._fd)
        event.wait()
        with self._page_locks[page]:
            _pwrite_all(self._fd, data[prefix:], offset + prefix)
            os.fsync(self._fd)

    def close(self):
        try:
            os.close(self._fd)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
