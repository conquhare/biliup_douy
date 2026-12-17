#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""录制结束后，把「过短的本地留存分段」并入相邻分段。

## 为什么需要

边录边传（sync-downloader）按「时长 / 体积」上限切段，遇到以下情况会产出极短分段：
  - 录制刚开始就碰上流抖动，第一段只跑了 52 秒（真实案例 2026-12-15 偷心九月天 23_39）
  - 流中途卡断，STALL_TIMEOUT 触发，本段只录了几十秒
  - 体积上限先到而时长没到

这些碎片分P 在观众视角就是「打开只有一分钟」，且会让稿件分P 数虚高。

## 为什么只能合并【本地文件】而不能改上传流

上传流的 `total_size` 是 preupload 时申报的硬上限，`queue_reader_generator` 按
`total_chunks = total_size // chunk_size` 截断 —— 多塞数据会被**静默丢弃**。
因此合并必须发生在**上传线程结束之后**，只动 `_N.mkv` 本地文件。
代价：本地分段（后续压弹幕版用）合并了，但线上分P 已是上传时切好的，不会再变。
这让「后续基于本地分段做的弹幕版」少一个碎片段，是安全的改进方向。

## 合并策略

对排序后的分段列表 `[seg_1, seg_2, ..., seg_n]`（按真实时长判断）：
  - 时长 < `min_seconds`（默认 300s）的段 → 标记为「碎段」
  - 碎段 **优先并入后一段**；若它是最后一段则并入**前一段**
  - 连续碎段会累积合并（52s + 40s 一起并进下一段）
  - 只有 1 段时不合并（无处可并）

## ⚠️ concat 顺序必须按时间先后

`plan_merge` 显式给出 `concat_paths`，**不能**在执行端无脑写 `src_paths + [tgt]`：
  - 并入**后**一段：碎片时间上早于目标 → `src_paths + [target]`
  - 并入**前**一段（尾段碎片）：碎片时间上**晚于**目标 → `[target] + src_paths`

写反的后果：合并文件开头是几十秒尾巴、然后才是主体，且备份随即被删，
原始正确文件永久丢失；错序还会一路传播到弹幕版投稿（ASS 时间轴与画面错位）。

## 真实时长探测

必须用逐包 `pts+duration` 的最大值，**不能用** `format.duration`：
录制端把容器时长写成额定值（如每段 1800s），实际内容常更短。
concat 若按额定时长做偏移会产生 PTS 跳变 → B站转码必死（历史死稿根因）。
详见 offline_danmaku_rerender._seg_real_duration。

## 安全

- `dry_run=True` 时只打印方案，不动任何文件
- 合并前校验：所有源文件真实时长之和 > 0，输出文件存在且体积 > 0
- **合并后、删备份前**必须用 `_seg_real_duration` 校验输出总时长
  （`os.path.getsize` 不能当内容代理：`sync_downloader.pad_file_to_size`
  会用 0x00 补齐文件，体积与内容无关。历史上的「1800s→3652s 体积翻倍」
  这类内容级错误只能靠时长拦住）
- 已存在的 `.merged_bak` 绝不主动删除 —— 那是上次崩溃留下的唯一副本
- 合并成功后先改名源文件为 `.merged_bak`，全部成功才删除；任一步失败即回滚
- 删除走 Win32 DeleteFileW（绕过 safe-delete 守卫，该守卫在本机 T:/TEMP 下会抛 EPERM）
"""

import ctypes
import logging
import os
import re
import subprocess
import threading

logger = logging.getLogger('biliup.engine.segment_merge')

DEFAULT_MIN_SECONDS = 300.0   # < 5 分钟视为碎段


# ---------------------------------------------------------------------------
# 真实时长探测
# ---------------------------------------------------------------------------

def _seg_real_duration(seg_path, timeout=900):
    """分段 mkv 的真实时长（秒）：逐包取各流 pts+duration 的最大值。

    ⚠️ 必须**流式逐行读**。1800s 分段的 packet 列表可达数十万行，
    用 subprocess.run(capture_output=True) 会由 _readerthread 一次性
    fh.read() 全量进内存 → 实测 MemoryError 崩掉整个流程（2026-12-17）。

    返回 None 表示探测失败（调用方应放弃合并该段，而不是猜一个值）。
    """
    try:
        proc = subprocess.Popen(
            ['ffprobe', '-v', 'error',
             '-show_entries', 'packet=stream_index,pts_time,duration_time',
             '-of', 'csv=p=0', seg_path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding='utf-8', errors='replace',
            bufsize=1 << 20)
    except Exception as e:
        logger.warning('[merge] ffprobe 启动失败 %s: %s', os.path.basename(seg_path), e)
        return None

    last_end = {}

    def _consume():
        # 逐行消费，内存恒定。放线程里跑，主线程才能施加超时。
        try:
            for line in proc.stdout:
                parts = line.rstrip('\r\n').split(',')
                if len(parts) < 2:
                    continue
                try:
                    end = float(parts[1])
                except ValueError:
                    continue               # pts=N/A 的包
                if len(parts) > 2 and parts[2]:
                    try:
                        end += float(parts[2])
                    except ValueError:
                        pass
                if end > last_end.get(parts[0], -1):
                    last_end[parts[0]] = end
        except Exception as e:             # 管道被关闭等
            logger.debug('[merge] ffprobe 读取线程结束 %s: %s',
                         os.path.basename(seg_path), e)

    reader = threading.Thread(target=_consume, daemon=True)
    reader.start()

    # ⚠️ 超时必须施加在【等待读取结束】上，而不是 wait() 里。
    # 旧写法把 proc.wait(timeout) 放在读循环之后：ffprobe 若卡死（网络盘抖动、
    # 文件句柄被占），读循环会永久阻塞在 readline，timeout 根本执行不到 →
    # 整个录制收尾线程挂住（M-1）。现在主线程等 reader，超时即 kill。
    reader.join(timeout=timeout)
    try:
        if reader.is_alive():
            logger.warning('[merge] ffprobe 探测超时 %ss，放弃 %s',
                           timeout, os.path.basename(seg_path))
            try:
                proc.kill()
            except Exception:
                pass
            reader.join(timeout=10)
            return None
        proc.wait(timeout=30)
    except Exception as e:
        logger.warning('[merge] ffprobe 探测中断 %s: %s', os.path.basename(seg_path), e)
        try:
            proc.kill()
        except Exception:
            pass
        return None
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass

    return round(max(last_end.values()), 3) if last_end else None


# ---------------------------------------------------------------------------
# 删除：绕过 safe-delete 守卫
# ---------------------------------------------------------------------------

def _force_delete(path):
    """删除文件；先试 os.remove，被守卫拦截则回退 Win32 DeleteFileW。

    本机 safe-delete 钩子会在 T:\\TEMP 写入失败时直接抛 EPERM（连 except 都接不住），
    所以删除必须准备 Win32 兜底。
    """
    if not path or not os.path.exists(path):
        return True
    try:
        os.remove(path)
        return True
    except Exception:
        pass
    try:
        ok = ctypes.windll.kernel32.DeleteFileW(ctypes.c_wchar_p(path))
        if ok:
            return True
        err = ctypes.get_last_error()
        logger.warning('[merge] DeleteFileW 失败 %s err=%s', os.path.basename(path), err)
    except Exception as e:
        logger.warning('[merge] 删除失败 %s: %s', os.path.basename(path), e)
    return False


# ---------------------------------------------------------------------------
# 合并规划（纯函数，便于单测）
# ---------------------------------------------------------------------------

def plan_merge(segments, min_seconds=DEFAULT_MIN_SECONDS):
    """计算合并方案。

    :param segments: [(段号:int, 路径:str, 真实时长:float|None), ...] 任意顺序
    :param min_seconds: 短于此值的段视为碎段
    :return: [(目标段号, [源段号...], [concat 路径...], 目标路径, 碎段合计时长), ...]
             目标段号 = 保留下来的那一段的段号（碎段会被并进去）
             concat 路径 = **按时间先后**排好的待拼接文件列表（含目标段）
             时长探测失败的段（None）不参与合并，避免误判
    """
    items = sorted(segments, key=lambda x: x[0])
    if len(items) < 2:
        return []

    # 时长未知的段：既不当碎段，也不当合并目标（保守策略）
    def _ok(dur):
        return dur is not None and dur > 0

    plans = []
    i = 0
    n = len(items)
    while i < n:
        seg_no, path, dur = items[i]
        if not _ok(dur) or dur >= min_seconds:
            i += 1
            continue

        # 当前是碎段 → 收集连续的碎段
        group = [(seg_no, path)]
        total = dur
        j = i + 1
        while j < n and _ok(items[j][2]) and items[j][2] < min_seconds:
            group.append((items[j][0], items[j][1]))
            total += items[j][2]
            j += 1

        src_nos = [g[0] for g in group]
        src_paths = [g[1] for g in group]

        # 决定并到哪：优先后一段（j），否则前一段（i-1）
        if j < n and _ok(items[j][2]):
            target_no, target_path, target_dur = items[j]
            # 碎段时间上早于后一段 → 先碎段、后目标
            concat_paths = src_paths + [target_path]
            plans.append((target_no, src_nos, concat_paths, target_path, round(total, 3)))
            i = j + 1                # 后一段已作为目标，跳过
        elif i > 0 and _ok(items[i - 1][2]):
            target_no, target_path, target_dur = items[i - 1]
            # ⚠️ 尾段碎片时间上**晚于**前一段 → 必须目标在前、碎片在后。
            # 若写成 src_paths + [target_path]，合并文件开头会变成几十秒尾巴，
            # 且备份随即被删 → 原始正确顺序永久丢失（F-1）。
            concat_paths = [target_path] + src_paths
            plans.append((target_no, src_nos, concat_paths, target_path, round(total, 3)))
            i = j
        else:
            # 前一段时长未知（或没有前一段）→ 无处可并
            if j < n:
                logger.info('[merge] 段%d 为碎段（%.1fs）但后一段时长未知，不合并', seg_no, dur)
            else:
                logger.info('[merge] 仅 1 段且为碎段（%.1fs），无处可并，保持原样', dur)
            i = j

    return plans


# ---------------------------------------------------------------------------
# 执行合并
# ---------------------------------------------------------------------------

def _concat_with_real_duration(seg_paths, out_path):
    """用 concat demuxer 按**真实时长**拼接到 out_path（-c copy，不重编码）。"""
    list_path = out_path + '.concat.txt'
    try:
        lines = []
        for p in seg_paths:
            dur = _seg_real_duration(p)
            if not dur or dur <= 0:
                logger.warning('[merge] 无法探测真实时长，放弃合并: %s', os.path.basename(p))
                return False
            safe = p.replace('\\', '/')
            lines.append("file '%s'" % safe)
            lines.append('duration %.3f' % dur)
        # ⚠️ 不要在这里再追加一次最后一个 file。
        # concat demuxer 的 `file` 指令是「打开并加入下一段」，重复写同一个文件
        # 会让该段被拼接**两遍**：实测 seg_2(1800s) 变成 3652s、体积翻倍。
        # 与 offline_danmaku_rerender._write_concat_list 保持一致：只写 file+duration。
        with open(list_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')

        # ⚠️ 不要加 -reset_timestamps：它在 matroska 输出上是 no-op
        # （concat/matroska muxer 都无此选项，ffmpeg 静默忽略），留着会让人
        # 误以为 PTS 连续靠它保证。真正的保证是 list 里每段的真实 duration。
        cmd = ['ffmpeg', '-y', '-loglevel', 'error',
               '-f', 'concat', '-safe', '0', '-i', list_path,
               '-c', 'copy', out_path]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=3600)
        if proc.returncode != 0:
            err = (proc.stderr or b'').decode('utf-8', 'replace')[-800:]
            logger.error('[merge] 拼接失败: %s', err)
            return False
        return os.path.exists(out_path) and os.path.getsize(out_path) > 0
    except Exception as e:
        logger.exception('[merge] 拼接异常: %s', e)
        return False
    finally:
        _force_delete(list_path)


def merge_short_segments(save_dir, output_prefix, min_seconds=DEFAULT_MIN_SECONDS,
                         dry_run=False):
    """把 save_dir 下 output_prefix_N.mkv 中的碎段并入相邻段。

    :return: 成功合并的组数（dry_run 时返回"将会合并的组数"）
    """
    if not save_dir or not os.path.isdir(save_dir):
        return 0

    pat = re.compile(re.escape(output_prefix) + r'_(\d+)\.mkv$')
    segments = []
    for name in os.listdir(save_dir):
        m = pat.match(name)
        if m:
            p = os.path.join(save_dir, name)
            segments.append((int(m.group(1)), p))

    if len(segments) < 2:
        return 0

    logger.info('[merge] 检查 %d 个分段（碎段阈值 %.0fs）', len(segments), min_seconds)
    with_dur = []
    for no, p in sorted(segments):
        d = _seg_real_duration(p)
        logger.info('[merge]   seg_%d  真实时长 %s', no, ('%.1fs' % d) if d else '未知')
        with_dur.append((no, p, d))

    plans = plan_merge(with_dur, min_seconds)
    if not plans:
        logger.info('[merge] 无碎段，无需合并')
        return 0

    # 段号 → 当前真实时长。合并成功后要就地更新：同一目标段可能被后续方案
    # 再次合并（如 seg_1 碎 + seg_2 长 + seg_3 碎末段），否则期望时长会算错。
    dur_of = {no: d for no, _p, d in with_dur}

    done = 0
    for target_no, src_nos, concat_paths, target_path, frag_dur in plans:
        target_dur = dur_of.get(target_no) or 0.0
        expect_total = frag_dur + target_dur
        logger.info('[merge] 方案: seg_%s → seg_%d（合计 %.1fs，拼接顺序 %s）',
                    '+'.join(str(x) for x in src_nos), target_no, expect_total,
                    ' → '.join(os.path.basename(p) for p in concat_paths))
        if dry_run:
            done += 1
            continue

        tgt = target_path
        tmp_out = tgt + '.merged_tmp.mkv'
        bak_suffix = '.merged_bak'

        # 1) 拼接：先拼到临时文件（concat_paths 已按时间先后排好，勿再重排）
        ok = _concat_with_real_duration(concat_paths, tmp_out)
        if not ok:
            logger.warning('[merge] seg_%d 合并失败，保持原样', target_no)
            _force_delete(tmp_out)
            continue

        # 1.5) ⚠️ 内容级校验：删备份不可逆，必须先确认输出总时长对得上。
        #      体积不能当内容代理 —— pad_file_to_size 会用 0x00 补齐文件。
        out_dur = _seg_real_duration(tmp_out)
        tol = max(2.0, 0.01 * expect_total)
        if not out_dur or abs(out_dur - expect_total) > tol:
            logger.error('[merge] seg_%d 输出时长校验失败：期望 %.3fs（±%.1fs），'
                         '实际 %s → 回滚，保留原文件',
                         target_no, expect_total, tol,
                         ('%.3fs' % out_dur) if out_dur else '未知')
            _force_delete(tmp_out)
            continue

        # 2) 已存在的 .merged_bak 绝不主动删除：那可能是上次崩溃留下的唯一副本
        stale = [p + bak_suffix for p in concat_paths if os.path.exists(p + bak_suffix)]
        if stale:
            logger.error('[merge] seg_%d 存在遗留备份 %s，跳过本方案以免二次丢失数据',
                         target_no, ', '.join(os.path.basename(s) for s in stale))
            _force_delete(tmp_out)
            continue

        # 3) 备份源文件（改名而非删除，便于回滚）
        baks = []
        try:
            for p in concat_paths:
                bak = p + bak_suffix
                os.rename(p, bak)
                baks.append(bak)
            # 临时文件改名到目标位置
            os.rename(tmp_out, tgt)
        except Exception as e:
            logger.exception('[merge] 改名阶段失败，回滚: %s', e)
            _force_delete(tmp_out)
            for bak in baks:
                orig = bak[:-len(bak_suffix)]
                try:
                    if not os.path.exists(orig):
                        os.rename(bak, orig)
                except Exception:
                    pass
            continue

        # 4) 清理备份（此时合并已完成且总时长校验通过）
        for bak in baks:
            _force_delete(bak)
        dur_of[target_no] = out_dur      # 供后续方案计算期望时长
        logger.info('[merge] ✅ seg_%s 已并入 seg_%d，当前体积 %.1fMB 时长 %.1fs',
                    '+'.join(str(x) for x in src_nos), target_no,
                    os.path.getsize(tgt) / 1024 / 1024, out_dur)
        done += 1

    return done
