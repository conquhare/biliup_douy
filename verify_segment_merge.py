#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""segment_merge.merge_short_segments() 多场景真实文件回归测试。

目的：确认 concat 列表重复写 `file` 导致「分段被拼接两遍、体积翻倍」的
bug 不再复现（历史症状：seg_2 1800s→3652s、1812MB→3678MB）。

用法：
    /d/programfiles/miniforge3/python.exe verify_segment_merge.py [--keep]

判定（三项全过才 PASS）：
  1) 合并后真实时长 ≈ Σ 源真实时长            （误差 < 1.0s）
  2) 合并后体积     ≈ Σ 源体积                （误差 < 1%）
  3) 视频流 PTS 最大相邻间隔 ≤ 5s             （>5s 为死稿致死线）

额外红线：合并后体积 > Σ 源体积 × 1.5 → 判定翻倍 bug 复现，直接 FAIL。

⚠️ 所有源文件只**复制**到临时目录，绝不修改 bilirun_record 下的原文件。
⚠️ PTS 探测必须流式逐行读（1800s 分段有十几万行 packet），
   subprocess.run(capture_output=True) 会 MemoryError —— 本项目已踩过的坑。
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from biliup.engine import segment_merge as sm  # noqa: E402

RECORD_DIR = r'E:/biliup_live_rec/biliup_run/bilirun_record'
WORK_DIR = os.environ.get('SEGMERGE_VERIFY_DIR') or r'E:/biliup_live_rec/biliup_run/_segmerge_verify'
POOL_DIR = os.path.join(WORK_DIR, 'pool')

# 真实录制分段（同一场 2026-12-14 22_18，编码参数一致，concat -c copy 安全）
LONG_A = os.path.join(RECORD_DIR, '偷心九月天2026-12-14 22_18_1.mkv')   # ~1800.08s
LONG_B = os.path.join(RECORD_DIR, '偷心九月天2026-12-14 22_18_2.mkv')   # ~1800.07s
FRAG_REAL = os.path.join(RECORD_DIR, '偷心九月天2026-12-14 22_18_10.mkv')  # 真实 20.25s 尾段
FRAG_52 = os.path.join(POOL_DIR, 'frag52.mkv')   # 从 LONG_A 裁出的 52.2s 碎片
FRAG_40 = os.path.join(POOL_DIR, 'frag40.mkv')   # 从 LONG_B 裁出的 40s 末段碎片

MIN_SECONDS = sm.DEFAULT_MIN_SECONDS
DUR_TOL = 1.0        # 秒
SIZE_TOL = 0.01      # 1%
PTS_TOL = 5.0        # 秒
DOUBLE_RED_LINE = 1.5


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------

def max_pts_gap(path, timeout=3600):
    """视频流 packet pts_time 序列的最大相邻间隔（秒）。

    必须流式逐行消费 stdout：1800s 分段的 packet 行数可达十几万，
    一次性 read 会 MemoryError。
    """
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
           '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', path]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, encoding='utf-8', errors='replace',
                            bufsize=1 << 20)
    prev = None
    gap = 0.0
    n = 0
    last = None
    try:
        for line in proc.stdout:
            s = line.strip().rstrip(',')
            if not s or s == 'N/A':
                continue
            try:
                t = float(s)
            except ValueError:
                continue
            n += 1
            last = t
            if prev is not None:
                d = t - prev
                if d > gap:
                    gap = d
            prev = t
        proc.wait(timeout=timeout)
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
    return round(gap, 4), n, last


FRAME_W, FRAME_H, FRAME_N = 64, 36, 10
FRAME_MIN_MATCH = 7          # 10 帧里至少 7 帧一致（段边界会有 1-2 帧偏差）


def frame_hashes(path, t, n=FRAME_N, timeout=600):
    """解码 t 起的 n 帧，缩到 64x36 灰度后逐帧 md5。

    与容器/时间戳无关，只反映画面内容 —— 用来验证「某段内容确实位于
    合并文件的某个位置」。concat -c copy 不重编码，帧内容逐帧一致。
    """
    cmd = ['ffmpeg', '-v', 'error', '-ss', '%.3f' % t, '-i', path,
           '-vf', 'scale=%d:%d' % (FRAME_W, FRAME_H), '-frames:v', str(n),
           '-f', 'rawvideo', '-pix_fmt', 'gray', '-']
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout)
    except Exception:  # noqa: BLE001
        return []
    buf = r.stdout or b''
    size = FRAME_W * FRAME_H
    return [hashlib.md5(buf[i * size:(i + 1) * size]).hexdigest()
            for i in range(len(buf) // size)]


def capture_source_frames(items, path_of):
    """合并**前**采集各源的画面指纹（合并会删除源文件）。

    :param items: [(段号, 真实时长), ...] 按时间先后
    :return: [(段号, 探测时间点, [帧 md5...]), ...]
    """
    out = []
    for no, dur in items:
        probe = round(max(0.5, dur / 2.0), 3)      # 取中点，避开段边界
        out.append((no, probe, frame_hashes(path_of[no], probe)))
    return out


def placement_check(merged_path, captured, durs):
    """校验每个源的内容确实落在合并文件里**应有的时间位置**。

    这是 F-1（尾部碎片顺序颠倒）的决定性检查：顺序写反时，
    主体的探测点会落到碎片内容上，帧哈希必然对不上。

    :param captured: capture_source_frames 的返回值
    :param durs: {段号: 真实时长}，用于累加各段的期望起始偏移
    :return: (是否全部命中, [(段号, 期望偏移, 探测点, 命中数/总数), ...])
    """
    rows = []
    ok = True
    offset = 0.0
    for no, probe, src_hashes in captured:
        mh = frame_hashes(merged_path, offset + probe)
        matched = len(set(mh) & set(src_hashes))
        rows.append((no, round(offset, 3), probe, matched, len(src_hashes)))
        if not src_hashes or matched < FRAME_MIN_MATCH:
            ok = False
        offset += durs.get(no) or 0.0
    return ok, rows


def probe_streams(path):
    """打印流信息（诊断用）。"""
    try:
        out = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries',
             'stream=index,codec_type,codec_name,width,height,duration',
             '-of', 'csv=p=0', path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=300)
        return out.stdout.decode('utf-8', 'replace').strip().replace('\n', ' | ')
    except Exception as e:  # noqa: BLE001
        return 'probe-failed: %s' % e


def mb(nbytes):
    return nbytes / 1024.0 / 1024.0


# ---------------------------------------------------------------------------
# concat 列表取证：拦截 _force_delete，让 .concat.txt 留下来供检查
# ---------------------------------------------------------------------------

class ConcatListSpy:
    """临时把 sm._force_delete 换成会「留下」.concat.txt 的版本，采集其内容。"""

    def __init__(self):
        self.captured = []
        self._orig = None

    def __enter__(self):
        self._orig = sm._force_delete
        captured = self.captured

        def _patched(path):
            if path and str(path).endswith('.concat.txt'):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        captured.append((path, f.read()))
                except Exception:  # noqa: BLE001
                    captured.append((path, '<read failed>'))
                return True          # 不真删，留给检查
            return self._orig(path)

        sm._force_delete = _patched
        return self

    def __exit__(self, *exc):
        sm._force_delete = self._orig
        return False


def check_concat_list(content):
    """校验单个 concat 列表自身：无重复 file 条目、file/duration 行数成对。

    重复 file 条目 = 该段被拼接两遍（历史「体积翻倍」bug 的直接签名）。
    """
    file_lines = [ln for ln in content.splitlines() if ln.startswith("file '")]
    dur_lines = [ln for ln in content.splitlines() if ln.startswith('duration ')]
    problems = []
    if len(file_lines) != len(dur_lines):
        problems.append('file 行数 %d != duration 行数 %d'
                        % (len(file_lines), len(dur_lines)))
    norm = [ln[6:-1].replace('\\', '/') for ln in file_lines]
    if len(set(norm)) != len(norm):
        dup = [p for p in set(norm) if norm.count(p) > 1]
        problems.append('concat 列表存在重复 file 条目 → 该段会被拼接两遍: %s'
                        % [os.path.basename(p) for p in dup])
    return problems, file_lines, dur_lines


def decode_at(path, start, dur=2.0, timeout=900):
    """在指定时间点解码一小段，确认可正常解码（用于佐证主体内容位置）。"""
    cmd = ['ffmpeg', '-v', 'error', '-ss', '%.3f' % start, '-i', path,
           '-t', '%.3f' % dur, '-f', 'null', '-']
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=timeout)
        err = (r.stderr or b'').decode('utf-8', 'replace').strip()
        return r.returncode == 0 and not err, err[:300]
    except Exception as e:  # noqa: BLE001
        return False, repr(e)


# ---------------------------------------------------------------------------
# 场景执行
# ---------------------------------------------------------------------------

def prepare_sources(sources, case_dir, prefix):
    """把源文件复制成 {prefix}_{N}.mkv。"""
    os.makedirs(case_dir, exist_ok=True)
    copied = []
    for no, src in sources:
        dst = os.path.join(case_dir, '%s_%d.mkv' % (prefix, no))
        t0 = time.time()
        shutil.copy2(src, dst)
        print('    copy %-42s -> %s  (%.1fMB, %.1fs)'
              % (os.path.basename(src), os.path.basename(dst),
                 mb(os.path.getsize(dst)), time.time() - t0), flush=True)
        copied.append(dst)
    return copied


def run_case(name, sources, prefix, expect_target, expect_src_nos, expect_groups=1,
             decode_probe_at=None, expect_members=None, expect_survivors=()):
    """跑一个场景并校验。返回结果 dict。

    :param expect_groups: 期望合并的组数（同一目标段可能被多个方案依次合并）
    :param decode_probe_at: 在该时间点做一次解码校验（秒），None 表示跳过
    :param expect_members: 应出现在最终合并文件里的段号（默认全部）
    :param expect_survivors: 应保持为独立文件、体积不变的段号
    """
    case_dir = os.path.join(WORK_DIR, name.split(' ')[0])
    print('\n' + '=' * 78)
    print('场景 %s   前缀=%s  碎段阈值=%.0fs' % (name, prefix, MIN_SECONDS))
    print('=' * 78, flush=True)

    paths = prepare_sources(sources, case_dir, prefix)
    path_of = {no: p for (no, _src), p in zip(sources, paths)}

    # 源侧基线（用模块自带的真实时长探测）
    src_rows = []
    for (no, src), p in zip(sources, paths):
        d = sm._seg_real_duration(p)
        sz = os.path.getsize(p)
        src_rows.append((no, d, sz))
        print('    源 seg_%d 真实时长 %s  体积 %.1fMB'
              % (no, ('%.3fs' % d) if d else '未知', mb(sz)), flush=True)

    # 只有**参与本次合并**的段才计入 Σ源；未参与合并的长段保持独立文件。
    # （如 S2: [碎, 长, 长] 只把碎段并入第 2 段，第 3 段不受影响）
    members = sorted(expect_members if expect_members else [no for no, _s in sources])
    dur_of = {no: d for no, d, _s in src_rows}
    size_of = {no: s for no, _d, s in src_rows}
    sum_dur = sum(dur_of[n] for n in members if dur_of.get(n))
    sum_size = sum(size_of[n] for n in members)
    survivor_sizes = {n: size_of[n] for n in expect_survivors}
    print('    参与合并的段: %s   应保持独立的段: %s'
          % (members, list(expect_survivors) or '无'), flush=True)

    # 画面指纹：合并会删除源文件，必须在合并前采集（按段号=时间先后）
    chrono_nos = members
    captured = capture_source_frames([(no, dur_of[no]) for no in chrono_nos], path_of)
    print('    已采集各源画面指纹: %s'
          % [(no, probe, len(h)) for no, probe, h in captured], flush=True)

    # 执行合并
    t0 = time.time()
    with ConcatListSpy() as spy:
        merged_groups = sm.merge_short_segments(case_dir, prefix, MIN_SECONDS, dry_run=False)
    elapsed = time.time() - t0
    print('    合并返回 %d 组，耗时 %.1fs' % (merged_groups, elapsed), flush=True)

    # 列表取证：逐个校验每个 concat 列表自身（重复 file 条目 = 拼接两遍）
    list_problems = []
    list_dump = []
    if spy.captured:
        for li, (lp, content) in enumerate(spy.captured):
            probs, fl, dl = check_concat_list(content)
            list_problems.extend(['列表#%d: %s' % (li + 1, x) for x in probs])
            if li == len(spy.captured) - 1:
                list_dump = fl + dl
            # 清理留下的 .concat.txt
            try:
                os.remove(lp)
            except OSError:
                pass
        if len(spy.captured) != expect_groups:
            list_problems.append('concat 列表数 %d != 期望合并组数 %d'
                                 % (len(spy.captured), expect_groups))
    else:
        list_problems.append('未捕获到 concat 列表（合并可能未执行）')

    # 目标文件
    tgt_path = os.path.join(case_dir, '%s_%d.mkv' % (prefix, expect_target))
    leftovers = sorted(n for n in os.listdir(case_dir)
                       if n.endswith('.merged_bak') or n.endswith('.merged_tmp.mkv'))
    existing = sorted(n for n in os.listdir(case_dir) if n.endswith('.mkv'))

    if not os.path.exists(tgt_path):
        return {'name': name, 'fatal': '目标文件不存在: %s' % os.path.basename(tgt_path),
                'merged_groups': merged_groups, 'existing': existing}

    merged_dur = sm._seg_real_duration(tgt_path)
    merged_size = os.path.getsize(tgt_path)
    gap, pkt_n, last_pts = max_pts_gap(tgt_path)

    # 内容位置校验：每个源的内容必须落在合并文件里应有的时间位置（F-1 决定性检查）
    order_ok, place_rows = placement_check(tgt_path, captured, dur_of)

    dur_err = abs(merged_dur - sum_dur) if merged_dur else float('inf')
    size_ratio = merged_size / sum_size if sum_size else float('inf')
    size_err_pct = abs(size_ratio - 1.0) * 100.0

    # 定点解码校验（佐证该时间点内容完好）
    decode_ok = None
    decode_msg = ''
    if decode_probe_at is not None:
        decode_ok, decode_msg = decode_at(tgt_path, decode_probe_at)

    # 未参与合并的长段必须原样保留（体积不变）
    survivor_problems = []
    for no in expect_survivors:
        p = path_of[no]
        if not os.path.exists(p):
            survivor_problems.append('seg_%d 意外消失' % no)
        elif os.path.getsize(p) != survivor_sizes[no]:
            survivor_problems.append('seg_%d 体积变化 %d -> %d'
                                     % (no, survivor_sizes[no], os.path.getsize(p)))

    checks = {
        '时长一致(<%.0fs)' % DUR_TOL: dur_err < DUR_TOL,
        '体积一致(<%.0f%%)' % (SIZE_TOL * 100): size_err_pct < SIZE_TOL * 100,
        'PTS无跳变(<=%.0fs)' % PTS_TOL: gap <= PTS_TOL,
        '列表无重复file': not list_problems,
        '合并组数==%d' % expect_groups: merged_groups == expect_groups,
        '无残留临时文件': not leftovers,
        '未合并段原样保留': not survivor_problems,
        # ⭐ F-1：内容必须按时间先后落位（尾部碎片并入前一段时主体必须在前）
        '内容顺序=时间先后': order_ok,
    }
    extra = {}
    if decode_ok is not None:
        extra['%.0fs处可正常解码' % decode_probe_at] = decode_ok
    doubled = size_ratio > DOUBLE_RED_LINE
    passed = all(checks.values()) and not doubled

    print('\n    ---- concat 列表（共 %d 行）----' % len(list_dump))
    for ln in list_dump:
        print('      %s' % ln)
    print('    ---- 结果 ----')
    print('    合并后真实时长 %s   Σ源 %.3fs   误差 %.3fs'
          % (('%.3fs' % merged_dur) if merged_dur else '未知', sum_dur, dur_err))
    print('    合并后体积     %.1fMB          Σ源 %.1fMB   比值 %.4f (误差 %.2f%%)'
          % (mb(merged_size), mb(sum_size), size_ratio, size_err_pct))
    print('    视频包数 %d   PTS最大间隔 %.4fs   末包pts %.3fs' % (pkt_n, gap, last_pts or -1))
    print('    内容位置校验（时间先后 %s）:' % chrono_nos)
    for no, off, probe, matched, total in place_rows:
        print('      seg_%d 期望起始 %8.3fs + 探测 %7.3fs → 帧命中 %d/%d  %s'
              % (no, off, probe, matched, total,
                 'OK' if matched >= FRAME_MIN_MATCH else 'MISMATCH'))
    if decode_ok is not None:
        print('    定点解码 %.0fs: %s %s' % (decode_probe_at,
                                          'OK' if decode_ok else 'FAIL', decode_msg))
    print('    目录剩余 mkv: %s' % (existing or '<空>'))
    print('    流信息: %s' % probe_streams(tgt_path))
    for k, v in checks.items():
        print('      [%s] %s' % ('PASS' if v else 'FAIL', k))
    for k, v in extra.items():
        print('      [%s] %s' % ('PASS' if v else '注意', k))
    for pb in list_problems:
        print('      [列表问题] %s' % pb)
    for pb in survivor_problems:
        print('      [未合并段问题] %s' % pb)
    if doubled:
        print('      [!!] 体积比值 %.4f > %.1f —— 翻倍 bug 复现！' % (size_ratio, DOUBLE_RED_LINE))
    print('    => %s' % ('PASS' if passed else 'FAIL'), flush=True)

    return {
        'name': name, 'prefix': prefix, 'expect_target': expect_target,
        'src_nos': expect_src_nos,
        'src_detail': [(r[0], r[1], mb(r[2])) for r in src_rows],
        'sum_dur': sum_dur, 'sum_size_mb': mb(sum_size),
        'merged_dur': merged_dur, 'merged_size_mb': mb(merged_size),
        'dur_err': dur_err, 'size_ratio': size_ratio, 'size_err_pct': size_err_pct,
        'gap': gap, 'pkt_n': pkt_n, 'list': list_dump, 'list_problems': list_problems,
        'survivor_problems': survivor_problems, 'members': members,
        'checks': checks, 'extra': extra, 'order_ok': order_ok,
        'chrono_nos': chrono_nos, 'place_rows': place_rows,
        'decode_ok': decode_ok, 'decode_msg': decode_msg,
        'decode_probe_at': decode_probe_at,
        'expect_groups': expect_groups,
        'doubled': doubled, 'passed': passed,
        'merged_groups': merged_groups, 'existing': existing,
        'leftovers': leftovers, 'elapsed': elapsed,
        'fatal': None,
    }


# ---------------------------------------------------------------------------
# 素材准备
# ---------------------------------------------------------------------------

def _cut_frag(src, dst, seconds):
    """从 src 用 -c copy 裁出 seconds 秒碎片（编码参数一致，concat -c copy 安全）。"""
    if os.path.exists(dst) and os.path.getsize(dst) > 0:
        print('复用已有碎片 %s (%.1fMB)' % (dst, mb(os.path.getsize(dst))))
        return
    os.makedirs(POOL_DIR, exist_ok=True)
    print('生成 %.1fs 碎片（-c copy 自 %s）...' % (seconds, os.path.basename(src)), flush=True)
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-i', src,
                    '-t', str(seconds), '-c', 'copy', dst], check=True, timeout=1800)
    print('  -> %.1fMB' % mb(os.path.getsize(dst)), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--keep', action='store_true', help='保留临时目录便于排查')
    args = ap.parse_args()

    if not os.path.isdir(RECORD_DIR):
        print('录制目录不存在: %s' % RECORD_DIR)
        return 2
    for p in (LONG_A, LONG_B, FRAG_REAL):
        if not os.path.exists(p):
            print('缺少测试素材: %s' % p)
            return 2

    os.makedirs(WORK_DIR, exist_ok=True)
    _cut_frag(LONG_A, FRAG_52, 52.2)
    _cut_frag(LONG_B, FRAG_40, 40)

    cases = [
        # (场景名, [(段号, 源)...], 前缀, 目标段号, 碎段号, 组数, 解码点,
        #  最终合并文件成员, 应保持独立的段)
        # 1) 2 段：碎 + 长
        ('S1_2seg_frag_long', [(1, FRAG_52), (2, LONG_A)], 's1', 2, [1], 1, None,
         [1, 2], ()),
        # 2) 3 段：碎 + 长 + 长（验证 3 项以上的列表不重复拼接；第 3 段不参与）
        ('S2_3seg_frag_long_long',
         [(1, FRAG_52), (2, LONG_A), (3, LONG_B)], 's2', 2, [1], 1, None,
         [1, 2], (3,)),
        # 3) 3 段：碎 + 碎 + 长（连续碎段累积合并）
        ('S3_3seg_frag_frag_long',
         [(1, FRAG_52), (2, FRAG_REAL), (3, LONG_A)], 's3', 3, [1, 2], 1, None,
         [1, 2, 3], ()),
        # 4) 3 段：长 + 长 + 碎末段（末段碎片并到倒数第二段；第 1 段不参与）
        ('S4_3seg_long_long_frag',
         [(1, LONG_A), (2, LONG_B), (3, FRAG_52)], 's4', 2, [3], 1, None,
         [2, 3], (1,)),
        # 5) ⭐F-1 回归：2 段 长 + 碎末段 → 主体必须在前，1800s 处可正常解码
        ('S5_2seg_long_frag_tail',
         [(1, LONG_A), (2, FRAG_52)], 's5', 1, [2], 1, 1800.0,
         [1, 2], ()),
        # 6) ⭐F-1 回归：3 段 碎 + 长 + 碎末段 → 两个方案，第二个顺序必须正确
        ('S6_3seg_frag_long_fragtail',
         [(1, FRAG_52), (2, LONG_A), (3, FRAG_40)], 's6', 2, [1, 3], 2, None,
         [1, 2, 3], ()),
    ]

    results = []
    for (name, sources, prefix, tgt, src_nos, groups, probe_at,
         members, survivors) in cases:
        try:
            results.append(run_case(name, sources, prefix, tgt, src_nos,
                                    expect_groups=groups, decode_probe_at=probe_at,
                                    expect_members=members,
                                    expect_survivors=survivors))
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            results.append({'name': name, 'fatal': repr(e), 'passed': False})
        # 立刻清掉本场景目录，控制磁盘占用
        case_dir = os.path.join(WORK_DIR, name.split(' ')[0])
        if not args.keep:
            shutil.rmtree(case_dir, ignore_errors=True)
            print('    [cleanup] 已删除 %s' % case_dir, flush=True)

    # ---------------- 汇总 ----------------
    print('\n' + '#' * 78)
    print('汇总')
    print('#' * 78)
    hdr = ('%-26s %-8s %12s %12s %8s %12s %12s %8s %8s %s' %
           ('场景', '目标段', 'Σ源时长(s)', '合并时长(s)', '误差(s)',
            'Σ源体积MB', '合并体积MB', '体积比', 'PTS间隔', '内容时序'))
    print(hdr)
    print('-' * len(hdr))
    for r in results:
        if r.get('fatal'):
            print('%-26s FATAL: %s' % (r['name'], r['fatal']))
            continue
        print('%-26s %-8s %12.3f %12.3f %8.3f %12.1f %12.1f %8.4f %8.4f %s' %
              (r['name'], 'seg_%d' % r['expect_target'], r['sum_dur'], r['merged_dur'],
               r['dur_err'], r['sum_size_mb'], r['merged_size_mb'],
               r['size_ratio'], r['gap'],
               'OK' if r.get('order_ok') else 'MISMATCH(%s)' % (r.get('place_rows'),)))

    all_pass = all(r.get('passed') for r in results)
    any_double = any(r.get('doubled') for r in results)
    order_bad = [r['name'] for r in results if not r.get('order_ok', True)]
    print('\n总判定: %s' % ('全部 PASS' if all_pass else '存在 FAIL'))
    print('翻倍 bug: %s' % ('复现（FAIL）' if any_double else '未复现'))
    print('F-1 内容顺序: %s'
          % ('全部正确（主体在前）' if not order_bad
             else '顺序错误 = %s' % ', '.join(order_bad)))
    for r in results:
        if not r.get('passed') or not r.get('order_ok', True):
            print('  明细 %s:' % r['name'])
            if r.get('fatal'):
                print('    fatal=%s' % r['fatal'])
            else:
                for k, v in r['checks'].items():
                    if not v:
                        print('    - %s' % k)
                for pb in r['list_problems']:
                    print('    - list: %s' % pb)
                for pb in r.get('survivor_problems', []):
                    print('    - survivor: %s' % pb)
                for no, off, probe, matched, total in r.get('place_rows', []):
                    if matched < FRAME_MIN_MATCH:
                        print('    - 内容位置: seg_%d 期望起始 %.3fs 探测 %.3fs，帧命中 %d/%d'
                              % (no, off, probe, matched, total))

    # 清理 pool
    if not args.keep:
        shutil.rmtree(WORK_DIR, ignore_errors=True)
        print('\n[cleanup] 临时目录已清理: %s' % WORK_DIR)
    else:
        print('\n[keep] 临时目录保留: %s' % WORK_DIR)
    print('[cleanup] bilirun_record 原文件未做任何修改')
    return 0 if all_pass else 1


if __name__ == '__main__':
    sys.exit(main())
