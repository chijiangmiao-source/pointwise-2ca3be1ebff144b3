"""fieldpair 核心实现：三卡双通道测段签收录入、整理与崩溃恢复。

卡模型（由调用方提供，只需实现 read(p)/write(p, page)）：
  * 每卡恰好 72 个 4096 字节页，页号 0..71；
  * write 落盘返回后已持久，但强停可能只持久该页从首字节起的任意长度前缀；
  * 同一站只由一个进程使用，本站内部以锁保证多线程串行化逻辑操作。

页额分配：
  * 页 0..69 为数据槽（共 70 个）；
  * 页 70、71 为双缓冲元数据页，按单调序列号轮替，整页带 CRC32。
工作卡每个存活版次占用 1 个槽存放本侧原样；交班卡每个已整理段占用 1 个槽
存放 L XOR R。这样任意两卡组合都能重建完整双通道原样：
  L+R  -> 直接读两侧；
  L+H  -> R = L XOR D； R+H -> L = R XOR D。
数据页本身不附任何头部（必须仍是纯 4096 字节原样），页 CRC 与槽位映射
全部登记在元数据中，半写可检出、可回退。
"""

import struct
import threading
import zlib

PAGE_SIZE = 4096
CARD_PAGES = 72
SEGMENTS = 64
DATA_SLOTS = CARD_PAGES - 2          # 70 个数据槽
META_PAGE_A = DATA_SLOTS             # 70
META_PAGE_B = DATA_SLOTS + 1         # 71
SLOT_NONE = 255

ROLE_LEFT = 1
ROLE_RIGHT = 2
ROLE_HAND = 3
_ROLE_NAMES = {ROLE_LEFT: "left", ROLE_RIGHT: "right", ROLE_HAND: "hand"}

_MAGIC = b"FLDPAIR"
_META_VERSION = 1

# 头部：魔数(8) + 元数据版(1) + 角色(1) + 保留(1) + 序列号(8) = 19 字节
_HEADER = struct.Struct("<8sBBBQ")
_HEADER_OFF = 20
# 段条目：版次(4) + 左槽(1) + 右槽(1) + 交班槽(1) + 标志(1)
#         + 左CRC(4) + 右CRC(4) + 交班CRC(4) = 20 字节
_ENTRY = struct.Struct("<IBBBBIII")
_MASK_OFF = _HEADER_OFF + SEGMENTS * _ENTRY.size          # 1300
_CRC_OFF = PAGE_SIZE - 4

FLAG_COMPACTED = 0x01


class FieldPairError(Exception):
    """fieldpair 库所有自定义异常的基类。"""


class Uncovered(FieldPairError):
    """仅带一张工作卡和交班卡时，读取尚未取得交班资格的段。"""


class CardRejected(FieldPairError):
    """卡组合不满足当前操作要求（如交班期缺卡修改、卡角色不符）。"""


def channel_diff(left: bytes, right: bytes) -> int:
    """各位置左字节减右字节的有符号整数中绝对值最大者；并列取最靠前一项。"""
    best = 0
    best_abs = 0
    for idx in range(PAGE_SIZE):
        d = left[idx] - right[idx]
        a = d if d >= 0 else -d
        if a > best_abs:          # 严格大于，天然保留并列时最靠前的一项
            best_abs = a
            best = d
    return best


def _default_entry():
    return {"ver": 0, "lslot": SLOT_NONE, "rslot": SLOT_NONE,
            "hslot": SLOT_NONE, "flags": 0,
            "lcrc": 0, "rcrc": 0, "hcrc": 0}


def _encode_meta(role, seq, entries, free_mask):
    buf = bytearray(PAGE_SIZE)
    _HEADER.pack_into(buf, 0, _MAGIC, _META_VERSION, role, 0, seq)
    off = _HEADER_OFF
    for e in entries:
        _ENTRY.pack_into(buf, off, e["ver"], e["lslot"], e["rslot"],
                         e["hslot"], e["flags"],
                         e["lcrc"], e["rcrc"], e["hcrc"])
        off += _ENTRY.size
    struct.pack_into("<16s", buf, _MASK_OFF,
                     free_mask.to_bytes(16, "little"))
    crc = zlib.crc32(bytes(buf[:_CRC_OFF])) & 0xFFFFFFFF
    struct.pack_into("<I", buf, _CRC_OFF, crc)
    return bytes(buf)


def _decode_meta(buf):
    if len(buf) != PAGE_SIZE or buf[: len(_MAGIC)] != _MAGIC:
        return None
    (crc_stored,) = struct.unpack_from("<I", buf, _CRC_OFF)
    if (zlib.crc32(bytes(buf[:_CRC_OFF])) & 0xFFFFFFFF) != crc_stored:
        return None
    magic, meta_ver, role, _reserved, seq = _HEADER.unpack_from(buf, 0)
    if meta_ver != _META_VERSION or role not in _ROLE_NAMES:
        return None
    entries = []
    off = _HEADER_OFF
    for _ in range(SEGMENTS):
        ver, ls, rs, hs, flags, lc, rc, hc = _ENTRY.unpack_from(buf, off)
        entries.append({"ver": ver, "lslot": ls, "rslot": rs,
                        "hslot": hs, "flags": flags,
                        "lcrc": lc, "rcrc": rc, "hcrc": hc})
        off += _ENTRY.size
    (mask_bytes,) = struct.unpack_from("<16s", buf, _MASK_OFF)
    free_mask = int.from_bytes(mask_bytes, "little")
    return {"role": role, "seq": seq, "entries": entries,
            "free_mask": free_mask}


def _is_blank_page(buf):
    return not any(buf)


def _xor_pages(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


class _CardView:
    """单张卡的内存态：元数据、空闲槽集合与序列号。"""

    def __init__(self, card, role):
        self.card = card
        self.role = role
        self.seq = 0
        self.free = set(range(DATA_SLOTS))
        # 该卡两份双缓冲元数据（旧 -> 新），用于跨代差恢复
        self.metas = []
        # 已分配但元数据尚未提交的在途槽：写页可能在站锁外暂停，
        # 容量与回收都必须把这些槽视为占用，杜绝孤儿槽与超页额。
        self.pending = set()

    def load(self):
        """读取双缓冲元数据，返回该卡两份有效元数据（旧 -> 新）。

        双缓冲意味着即使某卡最新一次提交撕裂，另一份元数据最多只落后
        一个站版次，恢复时可与其他卡跨代差重建共同可读的最高版。
        """
        metas = []
        for page in (META_PAGE_A, META_PAGE_B):
            buf = self.card.read(page)
            if _is_blank_page(buf):
                continue
            meta = _decode_meta(buf)
            if meta is None:
                continue
            if meta["role"] != self.role:
                raise CardRejected(
                    "卡上角色标记与槽位不符：期望 %s，实际 %s"
                    % (_ROLE_NAMES[self.role], _ROLE_NAMES.get(meta["role"])))
            metas.append(meta)
        metas.sort(key=lambda m: m["seq"])
        self.metas = metas
        if metas:
            self.seq = metas[-1]["seq"]
        return metas

    def entry_at(self, seg, ver):
        """在该卡两份元数据中找第 seg 段版次恰为 ver 的条目，找不到返回 None。"""
        for meta in reversed(self.metas):
            e = meta["entries"][seg]
            if e["ver"] == ver:
                return e
        return None

    def latest_entry(self, seg):
        return self.metas[-1]["entries"][seg] if self.metas else None

    def commit(self, entries):
        self.seq += 1
        mask = 0
        for s in self.free:
            if 0 <= s < DATA_SLOTS:
                mask |= 1 << s
        page = META_PAGE_A if (self.seq & 1) else META_PAGE_B
        self.card.write(page, _encode_meta(self.role, self.seq, entries, mask))


class Station:
    """一个声场试验站的三卡会话，由 fieldpair.open 构造。"""

    def __init__(self, left, right, hand):
        present = []
        if left is not None:
            present.append((ROLE_LEFT, left))
        if right is not None:
            present.append((ROLE_RIGHT, right))
        if hand is not None:
            present.append((ROLE_HAND, hand))
        if len(present) < 2:
            raise FieldPairError("至少需要两张卡在场才能开站")
        self.views = {role: _CardView(card, role) for role, card in present}
        self.entries = [_default_entry() for _ in range(SEGMENTS)]
        self.uncovered = set()
        self.handover_phase = False
        self.mode = None          # "full" / "work" / "hand"
        self._lock = threading.RLock()
        self._closed = False
        self._recover()

    # ------------------------------------------------------------------ 恢复
    def _recover(self):
        for view in self.views.values():
            view.load()

        has_left = ROLE_LEFT in self.views
        has_right = ROLE_RIGHT in self.views
        has_hand = ROLE_HAND in self.views
        if has_left and has_right and has_hand:
            self.mode = "full"
        elif has_left and has_right:
            self.mode = "work"
        else:
            self.mode = "hand"

        def page_ok(role, slot, crc):
            if slot == SLOT_NONE or role not in self.views:
                return False
            page = self.views[role].card.read(slot)
            return (zlib.crc32(page) & 0xFFFFFFFF) == crc

        def worker_ok(role, seg, ver):
            e = self.views[role].entry_at(seg, ver)
            if e is None:
                return None
            slot_field = "lslot" if role == ROLE_LEFT else "rslot"
            crc_field = "lcrc" if role == ROLE_LEFT else "rcrc"
            slot = e[slot_field]
            if not page_ok(role, slot, e[crc_field]):
                return None
            return e, slot

        def hand_ok(seg, ver):
            e = self.views[ROLE_HAND].entry_at(seg, ver)
            if e is None or not (e["flags"] & FLAG_COMPACTED):
                return None
            if not page_ok(ROLE_HAND, e["hslot"], e["hcrc"]):
                return None
            return e

        for i in range(SEGMENTS):
            # 候选版次：在场各卡两份元数据里该段出现过的版次，并含 0。
            versions = {0}
            for view in self.views.values():
                for meta in view.metas:
                    versions.add(meta["entries"][i]["ver"])

            chosen = None          # (ver, 重建来源 role->entry 映射)
            for ver in sorted(versions, reverse=True):
                sources = {}
                ok = True
                if self.mode in ("full", "work"):
                    # 版次 0 为隐式全零页，无条目也成立
                    if ver == 0:
                        chosen = (ver, sources)
                        break
                    # 两张工作卡是通道数据的权威：取两侧共同有效的最高版
                    if has_left:
                        got = worker_ok(ROLE_LEFT, i, ver)
                        if got is None:
                            ok = False
                        else:
                            sources[ROLE_LEFT] = got[0]
                    if has_right and ok:
                        got = worker_ok(ROLE_RIGHT, i, ver)
                        if got is None:
                            ok = False
                        else:
                            sources[ROLE_RIGHT] = got[0]
                    # 交班卡若在场且恰好有同版有效页，则一并纳入，
                    # 保证该版“任取两卡可读”；落后一版不影响工作卡读数。
                    if ok and has_hand:
                        he = hand_ok(i, ver)
                        if he is not None:
                            sources[ROLE_HAND] = he
                else:
                    worker_role = ROLE_LEFT if has_left else ROLE_RIGHT
                    if ver == 0:
                        # 版次 0 只有在交班卡显式登记过整理标记时才成立
                        he_view = self.views[ROLE_HAND]
                        flagged = any(
                            m["entries"][i]["flags"] & FLAG_COMPACTED
                            for m in he_view.metas)
                        if flagged:
                            chosen = (ver, sources)
                            break
                        ok = False
                    else:
                        # 工作卡与交班卡必须严格同版配对：枚举该卡
                        # 两份元数据里出现过的版次，逐版尝试。
                        worker_role = ROLE_LEFT if has_left else ROLE_RIGHT
                        got = worker_ok(worker_role, i, ver)
                        if got is None:
                            ok = False
                        else:
                            he = hand_ok(i, ver)
                            if he is None:
                                ok = False
                            else:
                                sources[worker_role] = got[0]
                                sources[ROLE_HAND] = he
                if ok:
                    chosen = (ver, sources)
                    break

            if chosen is None:
                self.uncovered.add(i)
                continue

            ver, sources = chosen
            canonical = _default_entry()
            canonical["ver"] = ver
            # 整理标记：任何在场卡的该版（或 ver=0 的最新条目）显示已整理
            for role, view in self.views.items():
                e = view.entry_at(i, ver)
                if e is None and ver == 0 and view.metas:
                    e = view.latest_entry(i)
                if e is not None and (e["flags"] & FLAG_COMPACTED):
                    canonical["flags"] |= FLAG_COMPACTED
            for role, e in sources.items():
                if not isinstance(role, int):
                    continue
                if role == ROLE_LEFT and e["lslot"] != SLOT_NONE:
                    canonical["lslot"] = e["lslot"]
                    canonical["lcrc"] = e["lcrc"]
                elif role == ROLE_RIGHT and e["rslot"] != SLOT_NONE:
                    canonical["rslot"] = e["rslot"]
                    canonical["rcrc"] = e["rcrc"]
                elif role == ROLE_HAND and e["hslot"] != SLOT_NONE:
                    canonical["hslot"] = e["hslot"]
                    canonical["hcrc"] = e["hcrc"]
            self.entries[i] = canonical
            if canonical["flags"] & FLAG_COMPACTED:
                self.handover_phase = True

        # 空闲槽按“未被存活条目引用即空闲”重建，崩溃遗留的孤儿槽安全回收。
        for role, view in self.views.items():
            live = set()
            for e in self.entries:
                if role == ROLE_LEFT and e["lslot"] != SLOT_NONE:
                    live.add(e["lslot"])
                elif role == ROLE_RIGHT and e["rslot"] != SLOT_NONE:
                    live.add(e["rslot"])
                elif role == ROLE_HAND and e["hslot"] != SLOT_NONE:
                    live.add(e["hslot"])
            view.free = set(range(DATA_SLOTS)) - live

    # ------------------------------------------------------------------ 内部
    def _alloc(self, role):
        view = self.views[role]
        if not view.free:
            raise FieldPairError("%s 卡页额已满" % _ROLE_NAMES[role])
        slot = min(view.free)
        view.free.remove(slot)
        view.pending.add(slot)
        return slot

    def _release(self, role, slot):
        if slot != SLOT_NONE:
            view = self.views[role]
            view.pending.discard(slot)
            view.free.add(slot)

    def _commit_slot(self, role, slot):
        """槽位随元数据提交转为持久占用，离开在途集合。"""
        if slot != SLOT_NONE:
            self.views[role].pending.discard(slot)

    def _commit_all(self):
        for view in self.views.values():
            view.commit(self.entries)

    def _zero_page(self):
        return b"\x00" * PAGE_SIZE

    def _read_slot(self, role, slot):
        if slot == SLOT_NONE:
            return self._zero_page()
        return self.views[role].card.read(slot)

    def _require_open(self):
        if self._closed:
            raise FieldPairError("会话已关闭")

    def _require_mutation(self):
        if self.mode == "hand":
            raise CardRejected("仅一张工作卡加交班卡在场，禁止任何修改")
        if self.mode == "work" and self.handover_phase:
            raise CardRejected("交班已经开始，修改必须三卡齐备")

    # ------------------------------------------------------------------ 读取
    def read(self, i):
        """返回 (版次, 左原样, 右原样, 通道差)，均为同一时刻一致快照。"""
        self._require_open()
        if not (0 <= i < SEGMENTS):
            raise IndexError("段号超出 0..%d" % (SEGMENTS - 1))
        with self._lock:
            if i in self.uncovered:
                raise Uncovered("第 %d 段尚未取得交班资格" % i)
            e = self.entries[i]
            if self.mode == "hand":
                dpage = self._read_slot(ROLE_HAND, e["hslot"])
                if ROLE_LEFT in self.views:
                    left = self._read_slot(ROLE_LEFT, e["lslot"])
                    right = _xor_pages(left, dpage)
                else:
                    right = self._read_slot(ROLE_RIGHT, e["rslot"])
                    left = _xor_pages(right, dpage)
            else:
                left = self._read_slot(ROLE_LEFT, e["lslot"])
                right = self._read_slot(ROLE_RIGHT, e["rslot"])
            return e["ver"], left, right, channel_diff(left, right)

    # ------------------------------------------------------------------ 签收
    def put(self, i, left_page, right_page):
        """将一对 4096 字节原样签收到第 i 段，返回该段上次版次加一。"""
        self._require_open()
        if not (0 <= i < SEGMENTS):
            raise IndexError("段号超出 0..%d" % (SEGMENTS - 1))
        if not isinstance(left_page, (bytes, bytearray)) or \
                len(left_page) != PAGE_SIZE:
            raise ValueError("左原样必须是 %d 字节" % PAGE_SIZE)
        if not isinstance(right_page, (bytes, bytearray)) or \
                len(right_page) != PAGE_SIZE:
            raise ValueError("右原样必须是 %d 字节" % PAGE_SIZE)
        left_page = bytes(left_page)
        right_page = bytes(right_page)
        with self._lock:
            self._require_mutation()
            old = self.entries[i]
            old_ver = old["ver"]
            diff_page = _xor_pages(left_page, right_page)
            alloc_l = alloc_r = alloc_h = SLOT_NONE
            try:
                if ROLE_LEFT in self.views:
                    alloc_l = self._alloc(ROLE_LEFT)
                    self.views[ROLE_LEFT].card.write(alloc_l, left_page)
                if ROLE_RIGHT in self.views:
                    alloc_r = self._alloc(ROLE_RIGHT)
                    self.views[ROLE_RIGHT].card.write(alloc_r, right_page)
                # 已整理段的复测必须同步兑现到交班卡，保证任取两卡可读新版。
                if ROLE_HAND in self.views and (old["flags"] & FLAG_COMPACTED):
                    alloc_h = self._alloc(ROLE_HAND)
                    self.views[ROLE_HAND].card.write(alloc_h, diff_page)
                new = {
                    "ver": old_ver + 1,
                    "lslot": alloc_l if alloc_l != SLOT_NONE
                    else old["lslot"],
                    "rslot": alloc_r if alloc_r != SLOT_NONE
                    else old["rslot"],
                    "hslot": alloc_h if alloc_h != SLOT_NONE
                    else old["hslot"],
                    "flags": old["flags"],
                    "lcrc": zlib.crc32(left_page) & 0xFFFFFFFF,
                    "rcrc": zlib.crc32(right_page) & 0xFFFFFFFF,
                    "hcrc": (zlib.crc32(diff_page) & 0xFFFFFFFF)
                    if alloc_h != SLOT_NONE else old["hcrc"],
                }
                self.entries[i] = new
                self._commit_all()
            except BaseException:
                # 提交前失败：归还本次槽位，内存态保持上一已提交版次。
                for role, slot in ((ROLE_LEFT, alloc_l),
                                   (ROLE_RIGHT, alloc_r),
                                   (ROLE_HAND, alloc_h)):
                    self._release(role, slot)
                raise
            # 提交成功：新槽转为持久占用，旧槽回到空闲集合。
            for role, slot in ((ROLE_LEFT, alloc_l),
                               (ROLE_RIGHT, alloc_r),
                               (ROLE_HAND, alloc_h)):
                self._commit_slot(role, slot)
            if ROLE_LEFT in self.views and old["lslot"] != SLOT_NONE:
                self.views[ROLE_LEFT].free.add(old["lslot"])
            if ROLE_RIGHT in self.views and old["rslot"] != SLOT_NONE:
                self.views[ROLE_RIGHT].free.add(old["rslot"])
            if ROLE_HAND in self.views and alloc_h != SLOT_NONE and \
                    old["hslot"] != SLOT_NONE:
                self.views[ROLE_HAND].free.add(old["hslot"])
            return old_ver + 1

    # ------------------------------------------------------------------ 整理
    def compact(self, i):
        """整理第 i 段并取得交班资格；成功返回 None。

        交班卡数据写在站锁之外，因此半写暂停期间另一线程可完成同段复测；
        槽位一分配即记入在途集合，容量判定与崩溃恢复都把在途槽视为占用，
        并发整理不会产生孤儿槽或越过页额。
        """
        self._require_open()
        if not (0 <= i < SEGMENTS):
            raise IndexError("段号超出 0..%d" % (SEGMENTS - 1))
        if self.mode != "full":
            raise CardRejected("整理必须在三卡齐备时进行")
        while True:
            with self._lock:
                if i in self.uncovered:
                    raise Uncovered("第 %d 段缺少可整理的完整数据" % i)
                snapshot = dict(self.entries[i])
                ver = snapshot["ver"]
                hslot = self._alloc(ROLE_HAND)
            try:
                left = self._read_slot(ROLE_LEFT, snapshot["lslot"])
                right = self._read_slot(ROLE_RIGHT, snapshot["rslot"])
                diff_page = _xor_pages(left, right)
                self.views[ROLE_HAND].card.write(hslot, diff_page)
            except BaseException:
                with self._lock:
                    self._release(ROLE_HAND, hslot)
                raise

            with self._lock:
                current = self.entries[i]
                if current["ver"] == ver and \
                        current["hslot"] == snapshot["hslot"]:
                    # 数据未变：本次写页即最终版，提交整理标记。
                    old_hslot = snapshot["hslot"]
                    current["flags"] |= FLAG_COMPACTED
                    current["hslot"] = hslot
                    current["hcrc"] = zlib.crc32(diff_page) & 0xFFFFFFFF
                    self.handover_phase = True
                    self._commit_all()
                    self._commit_slot(ROLE_HAND, hslot)
                    if old_hslot != SLOT_NONE:
                        self.views[ROLE_HAND].free.add(old_hslot)
                    return None
                # 期间发生过复测，或另一线程已整理同版：本次写页作废回收。
                self._release(ROLE_HAND, hslot)
                if (current["flags"] & FLAG_COMPACTED) and \
                        current["ver"] == ver:
                    return None
                # 否则按最新版重试

    def close(self):
        with self._lock:
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def open(cards):
    """按槽位接卡开站：cards 为 (左卡, 右卡, 交班卡)，空槽传 None。"""
    if not isinstance(cards, tuple) or len(cards) != 3:
        raise FieldPairError("open 需要形如 (左卡, 右卡, 交班卡) 的三元组")
    return Station(cards[0], cards[1], cards[2])
