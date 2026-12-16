# -*- coding: utf-8 -*-
"""监视录制结束并检查弹幕版上传结果。只读，不改任何东西。

用法: python watch_danmaku_result.py [max_wait_min]

判定:
  1) 等 ffmpeg.exe 消失（录制结束）
  2) 再给上传/压制留缓冲期（弹幕版压制+上传可能耗时数分钟）
  3) 扫 ds_update.log 中该场 prefix 的弹幕版结论行
结束打印 RESULT=<SUCCESS|FAILED|NO_DANMAKU_ENTRY|TIMEOUT>
"""
import os
import re
import subprocess
import sys
import time

LOG = r"E:/biliup_live_rec/biliup_run/ds_update.log"
MAX_WAIT = int(sys.argv[1]) * 60 if len(sys.argv) > 1 else 6 * 60
POST_BUFFER = 25 * 60   # 录制结束后最多再等 25 分钟（压制+上传+转码确认）
OK_PAT = "[danmaku-video] 弹幕版视频已作为独立稿件上传"
FAIL_PAT = "[danmaku-video] 弹幕版视频上传失败"
ENTRY_PAT = "[danmaku-video] upload 线程到达弹幕压制入口"


def ffmpeg_pids():
    """零依赖：用 tasklist 查 ffmpeg.exe（本机 psutil 可能未安装）。"""
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ffmpeg.exe", "/FO", "CSV", "/NH"],
                           capture_output=True, text=True, encoding="gbk", errors="replace", timeout=20)
    except Exception:
        return []
    pids = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if not line or "INFO:" in line or "信息:" in line:
            continue
        parts = [c.strip('"') for c in line.split('","')]
        if parts and parts[0].lower().endswith("ffmpeg.exe"):
            try:
                pids.append(int(parts[1]))
            except Exception:
                pass
    return pids


def scan(start_line):
    """返回 (ok列表, fail列表, entry列表)，只看 start_line 之后的新增内容。"""
    with open(LOG, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    new = lines[start_line:]
    ok = [l for l in new if OK_PAT in l]
    bad = [l for l in new if FAIL_PAT in l]
    ent = [l for l in new if ENTRY_PAT in l]
    return ok, bad, ent, len(lines)


# 基线：当前日志行数，只关心这之后新增的内容
with open(LOG, encoding="utf-8", errors="replace") as f:
    baseline = len(f.read().splitlines())
print(f"[start] 日志基线行数={baseline}", flush=True)

t0 = time.time()
pids = ffmpeg_pids()
if pids:
    print(f"[start] 检测到正在录制 ffmpeg={pids}，等待结束", flush=True)
else:
    print("[start] 当前无录制，等待新场次开始", flush=True)

# 阶段1：等待录制结束（先等 ffmpeg 出现，再等它消失）
seen_ffmpeg = bool(pids)
deadline = t0 + MAX_WAIT
while time.time() < deadline:
    cur = ffmpeg_pids()
    if cur and not seen_ffmpeg:
        seen_ffmpeg = True
        print(f"[{int(time.time()-t0)}s] 新录制开始 ffmpeg={cur}", flush=True)
    if seen_ffmpeg and not cur:
        print(f"[{int(time.time()-t0)}s] 录制已结束（ffmpeg 全部退出）", flush=True)
        break
    if int(time.time() - t0) % 300 < 35:   # 每 5 分钟窗口只在第一次命中（30s 轮询）
        ok, bad, ent, n = scan(baseline)
        if ok or bad:
            print(f"[{int(time.time()-t0)}s] 录制中已出现弹幕版结论行（ok={len(ok)} bad={len(bad)}）", flush=True)
            break
    time.sleep(30)
else:
    print("RESULT=TIMEOUT_STILL_RECORDING", flush=True)
    sys.exit(0)

# 阶段2：录制结束后等压制+上传
end_at = time.time()
print(f"[end] 进入上传缓冲期，最多 {POST_BUFFER//60} 分钟", flush=True)
while time.time() - end_at < POST_BUFFER:
    ok, bad, ent, n = scan(baseline)
    if ok or bad:
        break
    time.sleep(30)

ok, bad, ent, n = scan(baseline)
print("\n========== 结果 ==========", flush=True)
print(f"弹幕压制入口 {len(ent)} 次", flush=True)
for l in ent[-3:]:
    print("  ENTRY:", l[:150], flush=True)
print(f"上传成功 {len(ok)} 次", flush=True)
for l in ok[-5:]:
    print("  OK:", l[:170], flush=True)
print(f"上传失败 {len(bad)} 次", flush=True)
for l in bad[-5:]:
    print("  FAIL:", l[:170], flush=True)

# ---------- 配置修复验证：OnceConfig 告警是否消失 ----------
# dev128(0e550bb) 把 download.py 改为 _cfg_get 统一带 default 调用，
# 修好后 baseline 之后不应再出现「global_config 非 dict (type=OnceConfig)」。
CFG_WARN = "global_config 非 dict (type=OnceConfig)"
with open(LOG, encoding="utf-8", errors="replace") as f:
    _new = f.read().splitlines()[baseline:]
cfg_warns = [l for l in _new if CFG_WARN in l]
print("\n---------- 配置修复验证 ----------", flush=True)
print(f"OnceConfig 丢弃配置告警 {len(cfg_warns)} 次（期望 0）", flush=True)
for l in cfg_warns[-3:]:
    print("  CFGWARN:", l[:170], flush=True)
print("CFG_FIX=" + ("PASS(配置已生效)" if not cfg_warns else "FAIL(仍在丢弃配置)"), flush=True)

if ok:
    print("RESULT=SUCCESS", flush=True)
elif bad:
    print("RESULT=FAILED", flush=True)
elif ent:
    print("RESULT=NO_DANMAKU_ENTRY(压制入口到了但无上传结论)", flush=True)
else:
    print("RESULT=NO_DANMAKU_ENTRY(本场未触发弹幕版流程)", flush=True)
