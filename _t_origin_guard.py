# -*- coding: utf-8 -*-
"""验证「原始多P 投稿失败时不得清理源分段」的守卫逻辑。

2026-12-17 事故回归：音乐实验室 12_03 场 preupload 连续失败 8 次，
原始稿件未投上，但弹幕版上传后源分段被删 → 无法补投。

用法: /d/programfiles/miniforge3/python.exe _t_origin_guard.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

fails = []


def case(name, got, expect):
    ok = got == expect
    print(('[PASS] ' if ok else '[FAIL] ') + name)
    if not ok:
        print('   期望:', expect, ' 实际:', got)
        fails.append(name)


# ── 1) 上传器返回值解析：兼容 dict（新）与 list（旧） ──────────────────
def parse_result(r):
    """复刻 download.py 中的判定逻辑，纯函数便于单测。"""
    if isinstance(r, dict):
        return bool(r.get('submitted'))
    return True   # 旧格式视为未知，按成功处理（保持向后兼容）


case('新格式 submitted=True → 允许清理',
     parse_result({'submitted': True, 'aid': 123, 'bvid': 'BV1xx', 'parts': 3}), True)

case('新格式 submitted=False → 禁止清理（本次事故场景）',
     parse_result({'submitted': False, 'aid': None, 'bvid': None, 'parts': 0}), False)

case('旧格式 list → 按成功处理（兼容）',
     parse_result([]), True)

case('None 返回 → 按成功处理（兼容）',
     parse_result(None), True)

case('dict 缺 submitted 键 → False（保守）',
     parse_result({'aid': None}), False)

case('dict submitted=1（真值）→ True',
     parse_result({'submitted': 1}), True)

# ── 2) upload() 侧：videos.aid 决定 submitted ─────────────────────────


def submitted_of_aid(aid):
    return aid is not None


case('upload(): aid=117799796088776 → 成功',
     submitted_of_aid(117799796088776), True)
case('upload(): aid=None（preupload 全失败）→ 失败',
     submitted_of_aid(None), False)
case('upload(): aid=0（异常值，非 None）→ 成功',
     submitted_of_aid(0), True)

# ── 3) 源码断言：确认 download.py 里守卫真的接上了 ─────────────────────
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'biliup', 'engine', 'download.py'), encoding='utf-8').read()

case('download.py 接收上传器返回值',
     'uploader.upload(' in src and '_upload_result = ' in src, True)
case('download.py 解析 submitted',
     "_origin_submitted = bool(_upload_result.get('submitted'))" in src, True)
case('download.py 把 origin_submitted 传给弹幕版函数',
     'origin_submitted=_origin_submitted' in src, True)
case('弹幕版函数签名含 origin_submitted 且默认 True',
     'danmaku_render_video=None, origin_submitted=True' in src, True)
case('清理被 origin_submitted 守卫',
     'if origin_submitted:' in src and '_cleanup_segment_videos(save_dir, seg_paths)' in src,
     True)
case('清理只有一处调用（无绕过路径）',
     src.count('_cleanup_segment_videos(save_dir, seg_paths)'), 1)

# 弹幕版函数内部：确认 _cleanup_segment_videos 调用行位于 if origin_submitted 之后
_i = src.index('def _render_and_upload_danmaku_video')
_seg = src[_i:]
case('清理调用位于 if origin_submitted 分支内',
     _seg.index('if origin_submitted:') < _seg.index('_cleanup_segment_videos(save_dir, seg_paths)'),
     True)
case('失败分支有 ERROR 日志且说明保留分段',
     '原始多P 稿件未投稿成功，保留' in _seg, True)

print()
if fails:
    print('FAILED %d' % len(fails))
    sys.exit(1)
print('ALL %d PASS' % 16)
