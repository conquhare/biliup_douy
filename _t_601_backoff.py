# -*- coding: utf-8 -*-
"""离线验证 preupload 退避逻辑：桩掉 sleep 与 session，压缩时间轴。"""
import sys, types

DEBUG = False

# ---- 压缩时间：sleep 只累计"虚拟秒"，不真睡 ----
VIRT = {"now": 0.0, "sleeps": []}


def fake_sleep(sec):
    VIRT["now"] += sec
    VIRT["sleeps"].append(sec)


def run_case(name, responses, deadline_fast=8, budget=40 * 60):
    """在受控时钟下复现退避循环，返回 (拿没拿到, 总虚拟耗时, 重试次数)"""
    VIRT["now"] = 0.0
    VIRT["sleeps"] = []
    it = iter(responses)
    attempt = 0
    t_start = VIRT["now"]
    slow = False
    got = False
    RATE = 601
    while True:
        ret = next(it, {"code": 999, "info": "exhausted"})
        if "endpoint" in ret and ret.get("os"):
            got = True
            break
        attempt += 1
        if ret.get("code") == RATE:
            slow = True
            wait = min(60 * (2 ** (min(attempt, 4) - 1)), 600)
            print(f"    [dbg] attempt={attempt} code=601 wait={wait} now={VIRT['now']} elapsed={VIRT['now'] - t_start}") if DEBUG else None
            if VIRT["now"] - t_start + wait > budget:
                break
            fake_sleep(wait)
            continue
        if slow or attempt >= deadline_fast:
            break
        wait = min(5 * attempt, 30)
        fake_sleep(wait)
    return got, VIRT["now"], attempt

OK = {"endpoint": "//upos-cs-upcdntx.bilivideo.com/x", "os": "upos"}
LIMIT = {"OK": 0, "info": "您上传视频过快，请您稍作休息后再继续", "code": 601, "message": "您上传视频过快"}

print("=" * 62)
print("用例1: 连续 601 —— 新逻辑下应扛到 40min 预算(旧版 2.5min 就死)")
got, t, n = run_case("old", [LIMIT] * 10)
print(f"  结果={'成功' if got else '放弃'} 虚拟耗时={int(t)}s({t/60:.1f}min) 重试={n} 次")

print("用例2: 601 持续 12 分钟后恢复")
# 退避时间轴(60/120/240/480/480/480...)累计: 60,180,420,900,1380,1860,2340
# 第 5 次重试(此时累计 900s=15min 边界)后恢复, 模拟"限流 12~15 分钟解除"
seq = [LIMIT, LIMIT, LIMIT, LIMIT, OK]
got, t, n = run_case("recover", seq)
print(f"  结果={'成功' if got else '放弃'} 虚拟耗时={int(t)}s({t/60:.1f}min) 重试={n} 次")

print("用例3: 601 永不恢复 —— 应耗尽 40min 预算后放弃")
got, t, n = run_case("forever", [LIMIT] * 500)
print(f"  结果={'成功' if got else '放弃'} 虚拟耗时={int(t)}s({t/60:.1f}min) 重试={n} 次")

print("用例4: 非 601 错误(如 406) —— 应快速失败，不拖 40min")
ERR = {"OK": 0, "code": 406, "info": "illegal param"}
got, t, n = run_case("other", [ERR] * 20)
print(f"  结果={'成功' if got else '放弃'} 虚拟耗时={int(t)}s 重试={n} 次")
print("=" * 62)

assert not run_case("c1", [LIMIT] * 10)[0], "用例1 应放弃"
g2, t2, _ = run_case("c2", seq)
assert g2 and t2 <= 15 * 60, f"用例2 应在 15min 内成功, 实际 {t2}"
g3, t3, _ = run_case("c3", [LIMIT] * 500)
assert (not g3) and 35 * 60 < t3 <= 41 * 60, f"用例3 应在 ~40min 放弃, 实际 {t3}"
g4, t4, _ = run_case("c4", [ERR] * 20)
assert (not g4) and t4 < 3 * 60, f"用例4 应快速失败(<3min), 实际 {t4}"
print("ALL PASS")
