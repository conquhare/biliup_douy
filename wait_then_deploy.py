# -*- coding: utf-8 -*-
"""等待所有 ffmpeg 录制结束后自动部署新 exe。只读等待 + 最后调部署脚本。

用法: python wait_then_deploy.py <run_id> [max_wait_min]

阶段:
  1) 轮询 ffmpeg.exe; 全部消失后连续 3 次确认(90s)才认为真的录完
  2) 调 replace_exe_ci.py 部署(需先把 RUN_ID 改成目标值)
结束打印 DEPLOY_STARTED / TIMEOUT_STILL_RECORDING
"""
import os
import re
import subprocess
import sys
import time

import psutil

REPO = r"E:/biliup_live_rec/biliup_code"
SCRIPT = os.path.join(REPO, "replace_exe_ci.py")
RUN_ID = sys.argv[1] if len(sys.argv) > 1 else ""
MAX_WAIT = int(sys.argv[2]) * 60 if len(sys.argv) > 2 else 8 * 60


def ffmpeg_pids():
    out = []
    for p in psutil.process_iter(["name", "pid"]):
        try:
            if (p.info["name"] or "").lower() == "ffmpeg.exe":
                out.append(p.info["pid"])
        except Exception:
            pass
    return out


# 写入目标 RUN_ID
src = open(SCRIPT, encoding="utf-8").read()
new_src = re.sub(r'^RUN_ID = "[^"]*".*$',
                 f'RUN_ID = "{RUN_ID}"          # 弹幕版 OnceConfig 修复 对应的 CI run',
                 src, count=1, flags=re.M)
if new_src != src:
    open(SCRIPT, "w", encoding="utf-8", newline="").write(new_src)
    print(f"[init] RUN_ID 已改为 {RUN_ID}", flush=True)
else:
    print(f"[init] RUN_ID 已是 {RUN_ID}", flush=True)

t0 = time.time()
idle_streak = 0
print(f"[start] ffmpeg={ffmpeg_pids()}，等待全部结束", flush=True)

while time.time() - t0 < MAX_WAIT:
    cur = ffmpeg_pids()
    if cur:
        if idle_streak:
            print(f"[{int(time.time()-t0)}s] 又有新录制开始 {cur}，重置计数", flush=True)
        idle_streak = 0
        if int(time.time() - t0) % 600 < 45:
            print(f"[{int(time.time()-t0)}s] 仍在录制 ffmpeg={cur}", flush=True)
    else:
        idle_streak += 1
        print(f"[{int(time.time()-t0)}s] 无 ffmpeg，确认 {idle_streak}/3", flush=True)
        if idle_streak >= 3:
            print(f"[{int(time.time()-t0)}s] 确认录制全部结束，开始部署", flush=True)
            # replace_exe_ci.py 自身 print 走 UTF-8，这里必须同码解码，否则中文全是乱码
            r = subprocess.run([sys.executable, SCRIPT], cwd=REPO,
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
            print("--- 部署输出 ---", flush=True)
            print(r.stdout[-3000:] if r.stdout else "(空)", flush=True)
            if r.stderr:
                print("--- stderr ---", flush=True)
                print(r.stderr[-1500:], flush=True)
            print("DEPLOY_STARTED", flush=True)
            sys.exit(0)
    time.sleep(30)

print("TIMEOUT_STILL_RECORDING", flush=True)
