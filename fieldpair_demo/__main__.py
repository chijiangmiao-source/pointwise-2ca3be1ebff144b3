"""python3 -m fieldpair_demo

演示一（同进程）：交班卡首写半页暂停期间，另一线程并发实读不受影响；
整理成功并复测后，仅带任意一张工作卡加交班卡冷开都能读回最新版。
演示二（强停子进程）：复测在半写处被 SIGKILL，从原目录缺卡重开，
展示实际读回的版次与通道差；未整理段按规范抛 fieldpair.Uncovered。
"""

import os
import subprocess
import sys
import tempfile
import threading

from fieldpair import CARD_PAGES, FileCard, Uncovered, open

PAGE = 4096
HERE = os.path.dirname(os.path.abspath(__file__))
CHILD = os.path.join(HERE, "_child.py")


def fill(value):
    return bytes([value]) * PAGE


def banner(title):
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


def demo_half_write_concurrent(card_dir):
    banner("演示一：交班卡半写暂停时的并发实读与缺卡冷开")
    left = FileCard(os.path.join(card_dir, "left.card"))
    right = FileCard(os.path.join(card_dir, "right.card"))
    hand = FileCard(os.path.join(card_dir, "hand.card"))
    st = open((left, right, hand))

    ver = st.put(7, fill(18), fill(52))
    print("签收第 7 段第 1 版：put 返回", ver)
    ver, lp, rp, diff = st.read(7)
    print("在线 read -> 版次 %d，左 %d，右 %d，通道差 %d"
          % (ver, lp[0], rp[0], diff))

    go = threading.Event()
    # 交班卡第一次数据写（槽 0）只落盘前 2048 字节即暂停。
    hand.arm_pause(lambda p: (2048, go) if p == 0 else None)
    t = threading.Thread(target=st.compact, args=(7,))
    t.start()
    while not hand.pause_fired:
        pass
    print("交班卡槽 0 半写暂停（前 2048 字节已持久），另一线程连续实读：")
    for k in range(3):
        ver, lp, rp, diff = st.read(7)
        print("  并发 read #%d -> 版次 %d，左 %d，右 %d，通道差 %d"
              % (k + 1, ver, lp[0], rp[0], diff))
    go.set()
    t.join()
    print("compact(7) 整理成功，第 1 版取得交班资格")

    # 暂停期间允许复测：左页改全 165，成为第 2 版。
    ver = st.put(7, fill(165), fill(52))
    ver, lp, rp, diff = st.read(7)
    print("复测签收第 2 版 -> 版次 %d，左 %d，右 %d，通道差 %d"
          % (ver, lp[0], rp[0], diff))

    left.close(); right.close(); hand.close()

    print("\n关站冷开（模拟只带走两张卡）：")
    for name, combo in (
        ("右卡 + 交班卡", (None, FileCard(os.path.join(card_dir, "right.card")),
                          FileCard(os.path.join(card_dir, "hand.card")))),
        ("左卡 + 交班卡", (FileCard(os.path.join(card_dir, "left.card")), None,
                          FileCard(os.path.join(card_dir, "hand.card")))),
    ):
        with open(combo) as cold:
            ver, lp, rp, diff = cold.read(7)
            print("  %s 冷开 read(7) -> 版次 %d，左 %d，右 %d，通道差 %d"
                  % (name, ver, lp[0], rp[0], diff))
            try:
                cold.read(0)
            except Uncovered:
                print("  同站 read(0)（从未整理）-> fieldpair.Uncovered")
        for c in combo:
            if c is not None:
                c.close()


def demo_killed_child(card_dir):
    banner("演示二：强停子进程后，从原目录缺卡重开")
    proc = subprocess.Popen(
        [sys.executable, CHILD, card_dir],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        cwd=tempfile.gettempdir(), text=True,
    )
    lines = []
    for line in proc.stdout:
        line = line.strip()
        lines.append(line)
        print("子进程:", line)
        if line == "HALF_WRITTEN":
            break
    proc.kill()
    proc.wait()
    print("父进程发送 SIGKILL，退出码", proc.returncode)

    left_path = os.path.join(card_dir, "left.card")
    left = FileCard(left_path)
    torn = left.read(1)
    print("实查左卡槽 1 物理内容：前 2048 字节=%d，后半仍为零=%s"
          % (torn[0], not any(torn[2048:])))
    left.close()

    print("\n从同一数据目录缺卡重开：")
    combos = (
        ("右卡 + 交班卡",
         (None, FileCard(os.path.join(card_dir, "right.card")),
          FileCard(os.path.join(card_dir, "hand.card")))),
        ("左卡 + 交班卡",
         (FileCard(left_path), None,
          FileCard(os.path.join(card_dir, "hand.card")))),
        ("两张工作卡（无交班卡）",
         (FileCard(left_path),
          FileCard(os.path.join(card_dir, "right.card")), None)),
    )
    for name, combo in combos:
        with open(combo) as cold:
            ver, lp, rp, diff = cold.read(7)
            print("  %s -> read(7) 版次 %d，左 %d，右 %d，通道差 %d"
                  % (name, ver, lp[0], rp[0], diff))
        for c in combo:
            if c is not None:
                c.close()
    print("说明：复测未返回即强停，半写新页因页 CRC 不符被回退；规范同时")
    print("允许该段读到完整的新一版，本实现选择保全上一已签收版次。")


def demo_pre_handover(card_dir):
    banner("附：首次接入交班卡前，两张工作卡持续采录")
    left = FileCard(os.path.join(card_dir, "left.card"))
    right = FileCard(os.path.join(card_dir, "right.card"))
    with open((left, right, None)) as st:
        ver = st.put(3, fill(9), fill(200))
        ver, lp, rp, diff = st.read(3)
        print("两卡开站 put(3) -> 版次 %d，左 %d，右 %d，通道差 %d"
              % (ver, lp[0], rp[0], diff))
        try:
            st.compact(3)
        except Exception as exc:
            print("无交班卡 compact(3) ->", type(exc).__name__)
    left.close(); right.close()
    print("每卡页额：%d 页 = 64 段槽位 + 6 周转槽 + 2 双缓冲元数据页"
          % CARD_PAGES)


def main():
    root = tempfile.mkdtemp(prefix="fieldpair_demo_")
    print("演示数据目录：", root)
    d1 = os.path.join(root, "half_write")
    d2 = os.path.join(root, "killed")
    d3 = os.path.join(root, "pre_handover")
    for d in (d1, d2, d3):
        os.mkdir(d)
    demo_half_write_concurrent(d1)
    demo_killed_child(d2)
    demo_pre_handover(d3)
    banner("全部演示完成")


if __name__ == "__main__":
    main()
