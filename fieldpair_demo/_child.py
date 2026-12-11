"""fieldpair_demo._child：被强停的演示子进程。

流程：签收第 7 段第 1 版（18/52）并整理成功；随后在左卡第二槽半写
（只落盘前 2048 字节）处暂停一笔第 2 版（165/52）复测，打印
HALF_WRITTEN 后阻塞，等待父进程 SIGKILL 强停。
"""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fieldpair import FileCard, open  # noqa: E402

PAGE = 4096


def fill(value):
    return bytes([value]) * PAGE


def main(card_dir):
    left = FileCard(os.path.join(card_dir, "left.card"))
    right = FileCard(os.path.join(card_dir, "right.card"))
    hand = FileCard(os.path.join(card_dir, "hand.card"))
    st = open((left, right, hand))

    st.put(7, fill(18), fill(52))
    st.compact(7)                      # 第 1 版已取得交班资格
    print("V1_COMMITTED", flush=True)

    go = threading.Event()
    # 左卡第二次数据写（槽 1 = 第 2 版左页）写到半页即暂停。
    left.arm_pause(lambda p: (2048, go) if p == 1 else None)

    def retest():
        st.put(7, fill(165), fill(52))

    t = threading.Thread(target=retest, daemon=True)
    t.start()
    while not left.pause_fired:
        pass
    print("HALF_WRITTEN", flush=True)
    go.wait()                          # 实际等不到：父进程将强停


if __name__ == "__main__":
    main(sys.argv[1])
