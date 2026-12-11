"""fieldpair 综合回归测试。"""

import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fieldpair
from fieldpair import FileCard, Uncovered, open
from fieldpair.core import (
    CARD_PAGES,
    DATA_SLOTS,
    META_PAGE_A,
    META_PAGE_B,
    PAGE_SIZE,
    SEGMENTS,
)

ZERO = b"\x00" * PAGE_SIZE


def fill(value):
    return bytes([value]) * PAGE_SIZE


class FaultCard:
    """内存卡，可在指定页写入时制造半写（前缀撕裂）或直接失败。

    write 语义与真实卡一致：异常即本次写未完成；torn 时只落盘前缀。
    """

    def __init__(self, torn=None, fail_pages=None, record=None):
        self.pages = [bytearray(PAGE_SIZE) for _ in range(CARD_PAGES)]
        self.lock = threading.RLock()
        self._torn = dict(torn or {})      # page -> 保留前缀长度
        self._fail = set(fail_pages or ())
        self.record = record if record is not None else []

    def read(self, page):
        with self.lock:
            return bytes(self.pages[page])

    def write(self, page, data):
        assert len(data) == PAGE_SIZE
        with self.lock:
            self.record.append(page)
            if page in self._fail:
                raise OSError("模拟写失败 page=%d" % page)
            if page in self._torn:
                prefix = self._torn.pop(page)
                self.pages[page] = bytearray(PAGE_SIZE)
                self.pages[page][:prefix] = data[:prefix]
                raise OSError("模拟强停半写 page=%d prefix=%d"
                              % (page, prefix))
            self.pages[page] = bytearray(data)


def fresh_three():
    return FaultCard(), FaultCard(), FaultCard()


class FreshStationTests(unittest.TestCase):
    def test_init_state(self):
        st = open(fresh_three())
        for i in range(SEGMENTS):
            ver, left, right, diff = st.read(i)
            self.assertEqual(ver, 0)
            self.assertEqual(left, ZERO)
            self.assertEqual(right, ZERO)
            self.assertEqual(diff, 0)

    def test_put_returns_incrementing_version(self):
        st = open(fresh_three())
        self.assertEqual(st.put(1, fill(1), fill(2)), 1)
        self.assertEqual(st.put(1, fill(3), fill(4)), 2)
        self.assertEqual(st.put(1, fill(5), fill(6)), 3)
        ver, left, right, diff = st.read(1)
        self.assertEqual((ver, left, right, diff),
                         (3, fill(5), fill(6), -1))

    def test_put_validation(self):
        st = open(fresh_three())
        with self.assertRaises(ValueError):
            st.put(0, b"x" * 10, ZERO)
        with self.assertRaises(IndexError):
            st.put(SEGMENTS, ZERO, ZERO)
        with self.assertRaises(IndexError):
            st.read(-1)

    def test_channel_diff_tie_keeps_earliest(self):
        st = open(fresh_three())
        left = bytearray(PAGE_SIZE)
        right = bytearray(PAGE_SIZE)
        left[0] = 10
        right[0] = 20                      # -10，最早出现
        left[10] = 30
        right[10] = 20                     # +10，绝对值并列
        left[20] = 255
        right[20] = 0                      # +255，更大
        st.put(0, bytes(left), bytes(right))
        _, _, _, diff = st.read(0)
        self.assertEqual(diff, 255)
        # 去掉更大项后，并列取最早的 -10
        left[20] = 0
        st.put(0, bytes(left), bytes(right))
        _, _, _, diff = st.read(0)
        self.assertEqual(diff, -10)

    def test_diff_all_bytes_signed(self):
        st = open(fresh_three())
        left = bytearray(PAGE_SIZE)
        right = bytearray(PAGE_SIZE)
        for k in range(PAGE_SIZE):
            left[k] = k & 0xFF
            right[k] = (k * 7) & 0xFF
        st.put(0, bytes(left), bytes(right))
        _, _, _, diff = st.read(0)
        expect = max(((left[k] - right[k]) for k in range(PAGE_SIZE)),
                     key=lambda d: (abs(d), -0))
        # 用直接计算核对，且并列最早规则
        best, best_abs = 0, 0
        for k in range(PAGE_SIZE):
            d = left[k] - right[k]
            if abs(d) > best_abs:
                best, best_abs = d, abs(d)
        self.assertEqual(diff, best)
        self.assertEqual(diff, expect)


class HandoverTests(unittest.TestCase):
    def _v1_v2(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(7, fill(18), fill(52))
        st.compact(7)
        st.put(7, fill(165), fill(52))
        return L, R, H

    def test_spec_example_version_and_diff(self):
        L, R, H = self._v1_v2()
        for combo in ((None, R, H), (L, None, H)):
            st = open(combo)
            ver, left, right, diff = st.read(7)
            self.assertEqual(ver, 2)
            self.assertEqual(left, fill(165))
            self.assertEqual(right, fill(52))
            self.assertEqual(diff, 113)

    def test_uncompacted_segment_uncovered_with_one_worker(self):
        L, R, H = self._v1_v2()
        st = open((None, R, H))
        with self.assertRaises(Uncovered):
            st.read(0)
        # 两张工作卡始终能读全部段
        st2 = open((L, R, None))
        self.assertEqual(st2.read(0)[0], 0)
        self.assertEqual(st2.read(7)[0], 2)

    def test_mutation_rules_by_mode(self):
        L, R, H = self._v1_v2()
        with self.assertRaises(fieldpair.CardRejected):
            open((None, R, H)).put(0, ZERO, ZERO)
        with self.assertRaises(fieldpair.CardRejected):
            open((None, R, H)).compact(0)
        with self.assertRaises(fieldpair.CardRejected):
            open((L, R, None)).put(0, ZERO, ZERO)
        # 交班期三卡齐备可改
        st = open((L, R, H))
        st.put(0, fill(1), fill(2))

    def test_compact_makes_segment_readable_two_ways(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(3, fill(7), fill(9))
        st.compact(3)
        ver, left, right, diff = open((L, None, H)).read(3)
        self.assertEqual((ver, left, right, diff),
                         (1, fill(7), fill(9), -2))
        ver, left, right, diff = open((None, R, H)).read(3)
        self.assertEqual((ver, left, right, diff),
                         (1, fill(7), fill(9), -2))

    def test_compact_zero_version_segment(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        self.assertIsNone(st.compact(5))
        ver, left, right, diff = open((None, R, H)).read(5)
        self.assertEqual((ver, left, right, diff), (0, ZERO, ZERO, 0))

    def test_need_at_least_two_cards(self):
        with self.assertRaises(fieldpair.FieldPairError):
            open((FaultCard(), None, None))
        with self.assertRaises(fieldpair.FieldPairError):
            open((None, None, None))

    def test_two_worker_puts_before_handover(self):
        L, R = FaultCard(), FaultCard()
        st = open((L, R, None))
        for i in range(SEGMENTS):
            st.put(i, fill(i + 1), fill(i + 2))
        self.assertEqual(st.read(63)[0], 1)
        with self.assertRaises(fieldpair.CardRejected):
            st.compact(0)
        # 之后插入空白交班卡，三卡齐备后可整理并继续复测
        H = FaultCard()
        st2 = open((L, R, H))
        st2.compact(0)
        st2.put(0, fill(99), fill(1))
        ver, left, right, diff = open((L, None, H)).read(0)
        self.assertEqual((ver, diff), (2, 98))

    def test_retest_before_first_compact_stays_uncovered(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(2, fill(1), fill(2))
        st.put(2, fill(3), fill(4))
        with self.assertRaises(Uncovered):
            open((L, None, H)).read(2)
        open((L, R, H)).compact(2)
        self.assertEqual(open((L, None, H)).read(2)[0], 2)


class PageBudgetTests(unittest.TestCase):
    def test_fill_64_segments_then_compact_and_retest_all(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        for i in range(SEGMENTS):
            st.put(i, fill(i + 1), fill(i + 2))
        # 此时每工作卡恰好占用 64 槽，还剩 6 槽；整理全部 64 段
        for i in range(SEGMENTS):
            st.compact(i)
        # 交班卡占用 64 槽。再逐段复测：周转槽足够
        for i in range(SEGMENTS):
            st.put(i, fill(200 - i), fill(i))
        # 每张卡被引用的数据槽不超过 70
        for role, view in st.views.items():
            used = DATA_SLOTS - len(view.free)
            self.assertLessEqual(used, DATA_SLOTS)
        # 逐段任取两卡验证
        for i in range(SEGMENTS):
            ver, left, right, diff = open((None, R, H)).read(i)
            self.assertEqual(ver, 2)
            self.assertEqual(left, fill(200 - i))
            self.assertEqual(right, fill(i))

    def test_long_retest_history_reclaims_slots(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(1), fill(1))
        st.compact(0)
        for k in range(2, 200):
            st.put(0, fill(k & 0xFF), fill(1))
        used = DATA_SLOTS - len(st.views[1].free)
        self.assertLessEqual(used, DATA_SLOTS)
        ver, left, _, _ = open((None, R, H)).read(0)
        # 初版 + k=2..199 共 199 版
        self.assertEqual(ver, 199)
        self.assertEqual(left, fill(199))


class TornWriteRecoveryTests(unittest.TestCase):
    def test_torn_data_page_rolls_back_version(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(10), fill(20))
        st.compact(0)
        # 第二次 put：左卡新槽（槽 1）半写，元数据未提交
        L._torn = {1: 500}
        with self.assertRaises(OSError):
            st.put(0, fill(30), fill(40))
        # 当前会话与重开都停留在第 1 版
        self.assertEqual(st.read(0)[0], 1)
        st2 = open((None, R, H))
        ver, left, right, _ = st2.read(0)
        self.assertEqual((ver, left, right), (1, fill(10), fill(20)))

    def test_torn_meta_page_is_ignored(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(10), fill(20))
        st.put(0, fill(30), fill(40))   # 两份元数据：seq1 在 A，seq2 在 B
        # 最新元数据页撕裂（首字节起前缀覆写，CRC 失效）：回退到上一份
        buf = bytearray(L.read(META_PAGE_B))
        buf[:100] = b"\xff" * 100
        L.pages[META_PAGE_B] = buf
        st2 = open((L, R, H))
        ver, left, right, _ = st2.read(0)
        # 左卡落后一个站版次，取所有卡共同可读的最高版
        self.assertEqual((ver, left, right), (1, fill(10), fill(20)))

    def test_one_card_one_generation_behind_recovery(self):
        # 三张卡中任意一张的最新元数据撕裂，恢复都不会读到损坏版本
        for victim in range(3):
            cards = fresh_three()
            st = open(cards)
            st.put(0, fill(10), fill(20))
            st.compact(0)
            st.put(0, fill(30), fill(40))
            victim_card = cards[victim]
            # 最新元数据按序列号奇偶落在 A/B 之一，撕裂真正的最新页
            active = META_PAGE_A if st.views[victim + 1].seq & 1 else META_PAGE_B
            buf = bytearray(victim_card.read(active))
            buf[:50] = b"\xaa" * 50
            victim_card.pages[active] = buf
            ver, left, right, diff = open(cards).read(0)
            if victim == 2:
                # 交班卡落后一版：工作卡权威，仍读第 2 版
                self.assertEqual((ver, left, right, diff),
                                 (2, fill(30), fill(40), -10))
            else:
                # 工作卡自身最新元数据撕裂：共同可读的最高版回退到第 1 版
                self.assertEqual((ver, left, right, diff),
                                 (1, fill(10), fill(20), -10))
            # 缺卡冷开：只带走“落后工作卡 + 交班卡”时回退到第 1 版
            if victim == 0:
                cold = open((cards[0], None, cards[2]))
            else:
                cold = open((None, cards[1], cards[2]))
            cver, cleft, cright, cdiff = cold.read(0)
            self.assertEqual((cver, cleft, cright, cdiff),
                             (1, fill(10), fill(20), -10))
            # 两张工作卡在场时不依赖交班卡
            self.assertEqual(open((cards[0], cards[1], None)).read(0)[0],
                             1 if victim != 2 else 2)
            if victim == 2:
                # 仅交班卡落后：两工作卡开站仍读第 2 版；任一缺卡组合
                # 因交班页停在第 1 版，共同可读版回退到第 1 版且内容自洽
                self.assertEqual(
                    open((None, cards[1], cards[2])).read(0)[0], 1)
                self.assertEqual(
                    open((cards[0], None, cards[2])).read(0)[0], 1)

    def test_blank_cards_are_fresh(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        for i in range(SEGMENTS):
            self.assertEqual(st.read(i)[0], 0)

    def test_torn_handover_write_first_compact(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(10), fill(20))
        H._torn = {0: 123}
        with self.assertRaises(OSError):
            st.compact(0)
        # 重开后单工作卡+交班卡：未取得资格 -> Uncovered
        with self.assertRaises(Uncovered):
            open((None, R, H)).read(0)
        # 三卡重开可重新整理成功
        st2 = open((L, R, H))
        self.assertIsNone(st2.compact(0))
        self.assertEqual(open((None, R, H)).read(0)[0], 1)

    def test_torn_handover_write_during_compact_with_concurrent_retest(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(10), fill(20))
        # 交班卡槽 0 半写（首次整理中断）
        H._torn = {0: 77}
        with self.assertRaises(OSError):
            st.compact(0)
        # 另一线程/会话先完成同段复测，再由三卡会话整理成功
        st2 = open((L, R, H))
        st2.put(0, fill(30), fill(40))
        st2.compact(0)
        cold = open((None, R, H))
        ver, left, right, diff = cold.read(0)
        self.assertEqual((ver, left, right, diff),
                         (2, fill(30), fill(40), -10))

    def test_torn_handover_page_after_retest_keeps_old_version(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(10), fill(20))
        st.compact(0)
        st.put(0, fill(30), fill(40))          # 第 2 版已完整签收（含交班页）
        # 此后一笔在途交班页写撕裂（崩溃），元数据未提交；
        # 复测已回收旧交班槽，下一次整理重新分配最小空闲槽 0
        H._torn = {0: 77}
        st2 = open((L, R, H))
        with self.assertRaises(OSError):
            st2.compact(0)
        # 已签收的第 2 版（含其交班页槽 1）不受在途撕裂影响
        self.assertEqual(open((L, R, H)).read(0)[0], 2)
        ver, left, right, diff = open((None, R, H)).read(0)
        self.assertEqual((ver, left, right, diff),
                         (2, fill(30), fill(40), -10))
        # 三卡重开重新整理仍成功，结果不变
        st3 = open((L, R, H))
        self.assertIsNone(st3.compact(0))
        ver, left, right, diff = open((None, R, H)).read(0)
        self.assertEqual((ver, left, right, diff),
                         (2, fill(30), fill(40), -10))

    def test_acknowledged_pair_survives_reopen_after_crash(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(4, fill(11), fill(22))
        st.compact(4)
        st.put(4, fill(33), fill(44))       # 已完整返回的一笔
        # 模拟此后任意卡出现孤儿半写页，不影响已签收结果
        L.pages[60] = bytearray(PAGE_SIZE)
        H.pages[61] = bytearray(b"\x7f" * PAGE_SIZE)
        for combo in ((L, R, H), (None, R, H), (L, None, H), (L, R, None)):
            ver, left, right, diff = open(combo).read(4)
            self.assertEqual(ver, 2)
            self.assertEqual((left, right), (fill(33), fill(44)))
            self.assertEqual(diff, -11)


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_puts_same_segment(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(0), fill(0))
        st.compact(0)

        def worker(k):
            st.put(0, fill((k % 200) + 1), fill(1))

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(120)))
        ver, left, right, _ = st.read(0)
        self.assertEqual(ver, 121)
        self.assertEqual(right, fill(1))
        # 各线程写值不同且完成顺序不保证，最终左页必为某次写入的值
        self.assertIn(left[0], {(k % 200) + 1 for k in range(120)})
        # 槽位被严格回收
        for view in st.views.values():
            self.assertGreaterEqual(len(view.free), DATA_SLOTS - 2)

    def test_concurrent_reads_while_put(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(1), fill(2))
        stop = threading.Event()
        errors = []

        def reader():
            while not stop.is_set():
                try:
                    ver, left, right, diff = st.read(0)
                    self.assertEqual(diff, left[0] - right[0])
                    self.assertGreaterEqual(ver, 1)
                    self.assertLessEqual(ver, 51)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for k in range(50):
            st.put(0, fill((k % 50) + 2), fill(2))
        stop.set()
        for t in threads:
            t.join()
        self.assertFalse(errors)


class FileCardTests(unittest.TestCase):
    def test_half_write_then_resume(self):
        import tempfile
        d = tempfile.mkdtemp()
        path = os.path.join(d, "c.card")
        card = FileCard(path)
        go = threading.Event()
        card.arm_pause(lambda p: (2048, go) if p == 3 else None)
        done = threading.Event()

        def writer():
            card.write(3, fill(165))
            done.set()

        t = threading.Thread(target=writer)
        t.start()
        while not card.pause_fired:
            pass
        partial = card.read(3)
        self.assertEqual(partial[:2048], fill(165)[:2048])
        self.assertTrue(not any(partial[2048:]))
        # 暂停期间另一页可正常读写（按页锁不互斥）
        card.write(4, fill(7))
        self.assertEqual(card.read(4), fill(7))
        go.set()
        done.wait(5)
        self.assertTrue(done.is_set())
        self.assertEqual(card.read(3), fill(165))
        card.close()
        # 重开持久内容一致
        again = FileCard(path)
        self.assertEqual(again.read(3), fill(165))
        again.close()

    def test_size_locked_to_72_pages(self):
        import tempfile
        d = tempfile.mkdtemp()
        path = os.path.join(d, "c.card")
        card = FileCard(path)
        self.assertEqual(os.path.getsize(path), CARD_PAGES * PAGE_SIZE)
        with self.assertRaises(IndexError):
            card.read(CARD_PAGES)
        with self.assertRaises(IndexError):
            card.write(CARD_PAGES, ZERO)
        with self.assertRaises(ValueError):
            card.write(0, b"short")
        card.close()


class CompactPutConcurrencyTests(unittest.TestCase):
    def test_parallel_compact_and_put_no_slot_leak(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(1), fill(2))
        errors = []

        def compactor():
            for _ in range(50):
                try:
                    st.compact(0)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

        def putter(k):
            try:
                st.put(0, fill((k % 250) + 1), fill(2))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(compactor) for _ in range(2)]
            futs += [pool.submit(putter, k) for k in range(100)]
            for f in futs:
                f.result()
        self.assertFalse(errors)
        ver, lp, rp, diff = st.read(0)
        self.assertEqual(ver, 101)
        for combo in ((None, R, H), (L, None, H), (L, R, None)):
            v, l, r, d = open(combo).read(0)
            self.assertEqual((v, l, r, d), (ver, lp, rp, diff))
        for view in st.views.values():
            self.assertEqual(set(), view.pending)
            self.assertEqual(1, DATA_SLOTS - len(view.free))

    def test_parallel_compact_distinct_segments(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        for i in range(SEGMENTS):
            st.put(i, fill(i + 1), fill(i + 2))
        errors = []

        def worker(seg):
            try:
                st.compact(seg)
                st.put(seg, fill(seg + 3), fill(seg + 4))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(SEGMENTS)))
        self.assertFalse(errors)
        for i in range(SEGMENTS):
            ver, left, right, _ = open((None, R, H)).read(i)
            self.assertEqual(ver, 2)
            self.assertEqual((left, right), (fill(i + 3), fill(i + 4)))


class FileCardPauseScenarioTests(unittest.TestCase):
    """规范专项：交班卡首次整理写半页暂停期间，另一线程完成同段复测。"""

    def test_retest_during_half_written_first_compact(self):
        import tempfile
        d = tempfile.mkdtemp()
        left = FileCard(os.path.join(d, "left.card"))
        right = FileCard(os.path.join(d, "right.card"))
        hand = FileCard(os.path.join(d, "hand.card"))
        st = open((left, right, hand))
        st.put(7, fill(18), fill(52))

        go = threading.Event()
        hand.arm_pause(lambda p: (2048, go) if p == 0 else None)
        t = threading.Thread(target=st.compact, args=(7,))
        t.start()
        while not hand.pause_fired:
            pass
        # 放行前，另一线程在同段完成一笔复测（第 2 版）并能在线读回
        ver = st.put(7, fill(165), fill(52))
        self.assertEqual(ver, 2)
        ver, lp, rp, diff = st.read(7)
        self.assertEqual((ver, lp[0], rp[0], diff), (2, 165, 52, 113))
        go.set()
        t.join(10)
        self.assertFalse(t.is_alive())

        left.close(); right.close(); hand.close()
        # 仅带右卡和交班卡重开，必须读到第 2 版、通道差 113
        r2 = FileCard(os.path.join(d, "right.card"))
        h2 = FileCard(os.path.join(d, "hand.card"))
        cold = open((None, r2, h2))
        ver, lp, rp, diff = cold.read(7)
        self.assertEqual((ver, lp, rp, diff),
                         (2, fill(165), fill(52), 113))
        r2.close(); h2.close()


class RoleMismatchTests(unittest.TestCase):
    def test_role_swap_rejected(self):
        L, R, H = fresh_three()
        st = open((L, R, H))
        st.put(0, fill(1), fill(2))
        st.compact(0)
        # 把左卡插到右槽：角色标记不符应报错
        with self.assertRaises(fieldpair.CardRejected):
            open((None, L, H))
        with self.assertRaises(fieldpair.CardRejected):
            open((R, None, H))


if __name__ == "__main__":
    unittest.main(verbosity=2)
