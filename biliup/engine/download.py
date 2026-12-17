import copy
import inspect
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import traceback
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import AsyncGenerator, List, Callable, Optional
from urllib.parse import urlparse

import requests
import stream_gears
from PIL import Image
from httpx import HTTPStatusError
from requests.utils import DEFAULT_ACCEPT_ENCODING

from biliup.Danmaku import IDanmakuClient
from biliup.common.util import client, check_timerange
from biliup.plugins import random_user_agent
from biliup.plugins.bili_webup_sync import BiliWebAsync
from .sync_downloader import SyncDownloader

# from biliup.app import context
logger = logging.getLogger('biliup')

# ── 边录边传（sync-downloader）单段体积上限估算 ──────────────────────
# 背景：单段体积上限这一个值同时决定两件事，必须保持一致 ——
#   1) ffmpeg 的 -fs（到量即结束本段）
#   2) preupload 申报的 total_size；而 queue_reader_generator 里
#      total_chunks = total_size // chunk_size 是**硬上限**，
#      实际数据超出即被静默丢弃（会造成视频尾部丢失）。
# 所以抬高它 = 同时抬高录制上限与申报大小，不会引入数据丢失。
#
# 为什么不能只靠 file_size 卡死：1.5GB / 30min ≈ 6.7Mbps，
# 高码率流会在到达 30 分钟前就被 -fs 提前切断，segment_time 形同虚设。
# 因此按时长 × 码率上限估算，并保证不小于 file_size，让 segment_time 真正生效。
#
# ⚠️ 这个值同时是**数据安全下限**：若实际码率超过它，产出就会超过 total_size，
# 而 total_chunks 是硬上限 → 超出部分被静默丢弃（视频尾部丢失）。
# 30Mbps 可覆盖绝大多数直播流（含 4K）；封顶 8GB 与 stream_gears 一致。
SYNC_SEGMENT_BITRATE_CEILING_MBPS = 30   # 码率上限估算，同时是数据安全下限
SYNC_MAX_SEGMENT_MB = 8 * 1024           # 封顶，与 stream_gears 的 8GB 上限一致

# ── 碎段合并（录制结束后把过短本地分段并入相邻段）──────────────────
# 阈值：真实时长 < 此值的分段视为「碎段」（默认 300s = 5 分钟）。
# 可在配置里用 segment_merge_min_seconds 覆盖；设为 0 或负数即关闭合并。
# 详见 biliup/engine/segment_merge.py 的设计说明与安全约束。
SEGMENT_MERGE_MIN_SECONDS = 300.0


def _cfg_num(cfg, key, default):
    """从配置读取数值项，容忍 OnceConfig / dict / None。

    ⚠️ Rust 注入的 OnceConfig.get(key) 在 key 不存在**且未传 default**时
    会主动抛 AttributeError（crates/stream-gears/src/server.rs:351），
    所以任何配置读取都必须显式带 default。
    """
    if cfg is None:
        return default
    getter = getattr(cfg, 'get', None)
    if getter is None:
        return default
    try:
        val = getter(key, default)
    except Exception:
        return default
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


class DownloadBase(ABC):
    def __init__(self, fname, url, config, suffix=None, opt_args=None):
        self.room_title = None
        if opt_args is None:
            opt_args = []
        self.fname = fname
        self.url = url
        # 录制后保存文件格式而非源流格式 对应原配置文件format 仅ffmpeg及streamlink生效
        if not suffix:
            logger.error(f'检测到suffix不存在，请补充后缀')
        else:
            self.suffix = suffix.lower()
        self.live_cover_path = None
        self.database_row_id = 0
        self.downloader = config.get('downloader', 'stream-gears')
        # ffmpeg.exe -i  http://vfile1.grtn.cn/2018/1542/0254/3368/154202543368.ssm/154202543368.m3u8
        # -c copy -bsf:a aac_adtstoasc -movflags +faststart output.mp4
        self.raw_stream_url = None

        # 主播单独传参会覆盖全局设置。例如新增了一个全局的filename_prefix参数，在下面添加self.filename_prefix = config.get('filename_prefix'),
        # 即可通过self.filename_prefix在下载或者上传时候传递主播单独的设置参数用于调用（如果该主播有设置单独参数，将会优先使用单独参数；如无，则会优先你用全局参数。）
        self.filename_prefix = config.get('filename_prefix')
        self.use_live_cover = config.get('use_live_cover', False)
        self.opt_args = opt_args
        self.live_cover_url = None
        self.fake_headers = {
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'accept-encoding': DEFAULT_ACCEPT_ENCODING,
            'accept-language': 'zh-CN,zh;q=0.8,en-US;q=0.5,en;q=0.3',
            'user-agent': random_user_agent(),
        }
        self.stream_headers = copy.deepcopy(self.fake_headers)
        self.segment_time = config.get('segment_time', '01:00:00')
        # self.time_range = config.get('time_range')
        # self.excluded_keywords = config.get('excluded_keywords')
        self.file_size = config.get('file_size')

        # 是否是下载模式 跳过下播检测
        self.is_download = False

        # 分段后处理
        # self.segment_processor = config.get('segment_processor')
        self.segment_processor_thread = []
        # 分段后处理并行
        self.segment_processor_parallel = config.get('segment_processor_parallel', False)

        # 弹幕客户端
        self.danmaku: Optional[IDanmakuClient] = None

        self.platform = self.__class__.__name__
        self.plugin_msg = f"[{self.platform}]{self.fname} - {self.url}"
        self.config = config

    @abstractmethod
    async def acheck_stream(self, is_check=False):
        # is_check 是否是检测模式 检测模式可以忽略只有下载时需要的耗时操作
        raise NotImplementedError()

    def should_record(self):
        # 检查房间名
        keywords = self.config['streamers'].get(self.fname, {}).get('excluded_keywords')
        if self.room_title and keywords:
            if any(k.strip() in self.room_title for k in keywords):
                return False

        # 检查时间范围
        if not check_timerange(self.fname):
            return False

        return True

    def _segment_time_seconds(self):
        """把配置里的 segment_time（'HH:MM:SS'）解析为秒数。

        供 sync-downloader（边录边传）使用 —— 该下载器此前只按 file_size 切段，
        导致配置里的 segment_time 完全不生效（整场录制只有 1 个分P）。

        解析失败或未配置时返回 0，表示「不按时长切段」，
        此时仍然保留 -fs 体积上限，两者共存不冲突。
        """
        raw = self.segment_time
        if not raw:
            return 0
        parts = str(raw).split(':')
        try:
            parts = [int(p) for p in parts]
        except ValueError:
            logger.warning(f"{self.plugin_msg}: segment_time 格式非法({raw})，仅按文件大小分段")
            return 0
        if len(parts) == 3:
            h, m, s = parts
        elif len(parts) == 2:
            h, (m, s) = 0, parts
        else:
            logger.warning(f"{self.plugin_msg}: segment_time 格式非法({raw})，仅按文件大小分段")
            return 0
        seconds = h * 3600 + m * 60 + s
        return seconds if seconds > 0 else 0

    def _sync_max_file_size_mb(self, segment_seconds):
        """算边录边传的单段体积上限（MB）。

        segment_time 存在时按时长估算（时长优先），否则退回 file_size；
        两者取较大值 —— 这样高码率下允许单段超过 file_size，
        同时 total_size 与 -fs 始终一致，不会触发数据丢弃。
        """
        file_size_mb = int(self.file_size / 1024 / 1024)
        if not segment_seconds:
            return file_size_mb
        estimated_mb = int(segment_seconds * SYNC_SEGMENT_BITRATE_CEILING_MBPS / 8)
        result = max(file_size_mb, estimated_mb)
        if result > SYNC_MAX_SEGMENT_MB:
            logger.warning(
                f"{self.plugin_msg}: 单段体积估算 {result}MB 超过封顶 {SYNC_MAX_SEGMENT_MB}MB，"
                f"已按封顶值录制（{segment_seconds}s @ {SYNC_SEGMENT_BITRATE_CEILING_MBPS}Mbps 理论上限）。"
                f"此时若实际码率超过 {SYNC_MAX_SEGMENT_MB * 8 / segment_seconds:.0f}Mbps，"
                f"超出的数据会被丢弃；建议调小 segment_time 或调大 file_size")
            result = SYNC_MAX_SEGMENT_MB
        # ⚠️ 必须向上对齐到 10MB：queue_reader_generator 要求
        # total_size % chunk_size == 0，否则直接抛 ValueError 导致上传失败。
        # B站 preupload 返回的 chunk_size 常见为 10MB 的整数倍，10MB 对齐最安全。
        aligned = ((result + 9) // 10) * 10
        if aligned != result:
            logger.debug(
                f"{self.plugin_msg}: 单段体积上限 {result}MB 向上对齐为 {aligned}MB（适配 B站 chunk_size）")
        result = aligned
        logger.info(
            f"{self.plugin_msg}: 单段体积上限 {result}MB"
            f"（file_size={file_size_mb}MB，按 {segment_seconds}s 码率上限估算 {estimated_mb}MB，取较大者）")
        return result

    def download(self):
        self.update_headers(self.stream_headers)
        # print(f"{self.plugin_msg}: Plugin settings - {self.__dict__}")
        logger.debug(f"{self.plugin_msg}: Plugin settings - {self.__dict__}")
        # logger.info(f"{self.plugin_msg}: Request headers - {self.fake_headers}")
        logger.info(f"{self.plugin_msg}: Request url - {self.raw_stream_url}")
        # 调试使用边录边上传功能
        # self.downloader = 'sync-downloader'
        if self.is_download:
            if not shutil.which("ffmpeg"):
                logger.error("未安装 FFMpeg 或不存在于 PATH 内")
                logger.info("Current user's PATH is:" + os.getenv("PATH"))
                return False
            else:
                return self.ffmpeg_segment_download()

        if not self.raw_stream_url:
            logger.error(f"{self.plugin_msg}: 无法获取直播流地址")
            return False
        parsed_url_path = urlparse(self.raw_stream_url).path
        if self.downloader != 'stream-gears':
            if not shutil.which("ffmpeg"):
                logger.error("未安装 FFMpeg 或不存在于 PATH 内，本次下载使用 stream-gears")
                logger.info("Current user's PATH is:" + os.getenv("PATH"))
            else:
                # 同步下载上传器
                if self.downloader == 'sync-downloader':
                    logger.info(f"{self.plugin_msg}: 使用同步下载器")
                    # 初始化弹幕客户端（边录边传模式下需要手动调用，
                    # 否则 self.danmaku 为 None，弹幕不会被录制）
                    # 诊断埋点：exe 环境曾出现 danmaku_init 静默失败导致弹幕完全不启动，
                    # 此处记录调用前状态 + 捕获异常栈，定位 Nuitka 打包环境下的差异。
                    logger.info(
                        f"{self.plugin_msg}: [danmaku-diag] 调用 danmaku_init 前 "
                        f"danmaku={self.danmaku!r} downloader={self.downloader!r}")
                    try:
                        self.danmaku_init()
                    except Exception:
                        logger.exception(
                            f"{self.plugin_msg}: [danmaku-diag] danmaku_init() 抛异常")
                    logger.info(
                        f"{self.plugin_msg}: [danmaku-diag] danmaku_init 返回后 "
                        f"danmaku={self.danmaku!r}")
                    # 弹幕客户端 start() 是异步方法，需要在事件循环中运行
                    # 边录边传是同步线程，所以用后台事件循环线程启动弹幕
                    if self.danmaku:
                        import asyncio
                        _danmaku_loop = asyncio.new_event_loop()
                        def _danmaku_runner():
                            asyncio.set_event_loop(_danmaku_loop)

                            async def _keep_alive():
                                await self.danmaku.start()
                                # 保持事件循环存活，让 _run() 任务能持续接收弹幕
                                while self.danmaku._running:
                                    await asyncio.sleep(1)

                            try:
                                _danmaku_loop.run_until_complete(_keep_alive())
                            finally:
                                _danmaku_loop.close()
                        _danmaku_thread = threading.Thread(target=_danmaku_runner, daemon=True,
                                                            name=f"danmaku-{self.fname}")
                        _danmaku_thread.start()
                        logger.info(f"{self.plugin_msg}: 弹幕录制已启动")
                    stream_info = self.config.get('streamers', {}).get(self.fname, {})
                    stream_info.update({'name': self.fname})
                    stream_info['format_title'] = self.gen_download_filename(True)
                    stream_info['url'] = self.url
                    min_size = 10 * 1024 * 1024
                    if not self.file_size:
                        self.file_size = 2 * 1024 * 1024 * 1024
                    self.file_size = ((self.file_size + min_size - 1) // min_size) * min_size  # 向上取整

                    # 创建流地址刷新回调（供 SyncDownloader 在下载失败时使用）
                    def _url_refresh():
                        try:
                            import asyncio
                            loop = asyncio.new_event_loop()
                            asyncio.set_event_loop(loop)
                            refreshed = loop.run_until_complete(self.acheck_stream())
                            loop.close()
                            if refreshed:
                                return self.raw_stream_url
                        except Exception:
                            logger.debug(f"{self.plugin_msg}: URL 刷新跳过")
                        return None

                    segment_seconds = self._segment_time_seconds()

                    # 弹幕合成需要本地落盘（合并分段 + 压制），若未配置 sync_save_dir
                    # 则自动用临时目录，保证「合成弹幕视频」开关能端到端生效。
                    _danmaku_render = bool(getattr(self, 'danmaku_processor', None)
                                          and getattr(self.danmaku_processor.config, 'render_video', False))
                    _save_dir = (self.config or {}).get('sync_save_dir')
                    if _danmaku_render and not _save_dir:
                        _save_dir = os.path.join(os.getcwd(), 'danmaku_tmp')
                        logger.info(f"{self.plugin_msg}: 已开启弹幕合成但未配置 sync_save_dir，"
                                    f"自动使用临时落盘目录: {_save_dir}")

                    sync_download(self.raw_stream_url, self.stream_headers,
                                segment_duration=segment_seconds,
                                max_file_size=self._sync_max_file_size_mb(segment_seconds),
                                output_prefix=self.gen_download_filename(True),
                                stream_info=stream_info,
                                file_name_callback=lambda file_name: self._download_segment_callback(file_name), database_row_id=self.database_row_id,
                                global_config=self.config,
                                refresh_url_callback=_url_refresh,
                                save_dir=_save_dir,
                                danmaku_render_video=_danmaku_render)
                    # 下载结束后停止弹幕线程，让 _keep_alive() 退出循环
                    if self.danmaku:
                        self.danmaku._running = False
                        logger.info(f"{self.plugin_msg}: 弹幕录制已标记停止")
                    return True
                # streamlink无法处理flv,所以回退到ffmpeg
                if self.downloader == 'streamlink' and '.flv' not in parsed_url_path:
                    return self.ffmpeg_download(use_streamlink=True)
                return self.ffmpeg_download()

        if '.flv' in parsed_url_path:
            # 假定flv流
            self.suffix = 'flv'
        else:
            # 其他流stream_gears会按hls保存为ts
            self.suffix = 'ts'
        stream_gears_download(self.raw_stream_url, self.stream_headers, self.gen_download_filename(),
                              self.segment_time,
                              self.file_size,
                              lambda file_name: self._download_segment_callback(file_name))
        return True

    def ffmpeg_segment_download(self):
        """使用 ffmpeg 分段下载直播流"""
        logger.info(f'开始 ffmpeg 分段下载: {self.__class__.__name__} - {self.fname}')
        logger.debug(f'下载地址: {self.raw_stream_url}')
        # ffmpeg 输入参数
        input_args = [
            '-loglevel', 'quiet', '-y'
        ]
        # ffmpeg 输出参数
        output_args = [
            '-bsf:a', 'aac_adtstoasc'
        ]
        input_args += ['-headers', ''.join('%s: %s\r\n' % x for x in self.fake_headers.items()),
                       '-rw_timeout', '20000000']
        if '.m3u8' in urlparse(self.raw_stream_url).path:
            input_args += ['-max_reload', '1000']

        input_args += ['-i', self.raw_stream_url]

        output_args += ['-f', 'segment']
        # output_args += ['-segment_format', self.suffix]
        output_args += ['-segment_list', 'pipe:1']
        output_args += ['-segment_list_type', 'flat']
        output_args += ['-reset_timestamps', '1']
        # output_args += ['-strftime', '1']
        if self.segment_time:
            output_args += ['-segment_time', self.segment_time]
        else:
            # 避免适配两套
            output_args += ['-segment_time', '9999:00:00']

        output_args += ['-c', 'copy']
        output_args += self.opt_args
        file_name = self.gen_download_filename(is_fmt=True)
        args = ['ffmpeg', *input_args, *output_args, f'{file_name}_%d.{self.suffix}']
        logger.debug(f'ffmpeg 命令: {" ".join(args)}')
        segment_count = 0
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            for line in iter(proc.stdout.readline, b''):  # b'\n'-separated lines
                try:
                    ffmpeg_file_name = line.rstrip().decode(errors='ignore')
                    time.sleep(1)
                    # 文件重命名
                    self.download_file_rename(ffmpeg_file_name, f'{file_name}.{self.suffix}')
                    segment_count += 1
                    logger.info(f'分段下载完成 [{segment_count}]: {file_name}.{self.suffix}')
                    self._download_segment_callback(f'{file_name}.{self.suffix}')
                    file_name = self.gen_download_filename(is_fmt=True)
                except:
                    logger.error(f'分段事件失败：{self.__class__.__name__} - {self.fname}', exc_info=True)

        logger.info(f'ffmpeg 分段下载结束: {self.__class__.__name__} - {self.fname}, 共 {segment_count} 个分段, 返回码: {proc.returncode}')
        return proc.returncode == 0

    def ffmpeg_download(self, use_streamlink=False):
        # streamlink进程
        streamlink_proc = None
        # updatedFileList = False
        try:
            # 文件名不含后戳
            fmt_file_name = self.gen_download_filename(is_fmt=True)
            # ffmpeg 输入参数
            input_args = [
                # '-http_proxy', 'http://127.0.0.1:10808',
                # "-fflags", "+genpts",
            ]
            # ffmpeg 输出参数
            output_args = [
                '-c',
                'copy',
            ]
            # https://github.com/biliup/biliup/issues/991
            if use_streamlink and not self.raw_stream_url.startswith('http://localhost:'):
                streamlink_cmd = [
                    'streamlink',
                    '--stream-segment-threads', '3',
                    '--hls-playlist-reload-attempts', '1',
                    # '--http-proxy', 'http://127.0.0.1:7890',
                    # '--hls-live-restart',
                ]
                for key, value in self.stream_headers.items():
                    streamlink_cmd.extend(['--http-header', f'{key}={value}'])
                if self.__class__.__name__ == 'Bililive':
                    # Fix: segment 不携带参数时 404
                    from urllib.parse import parse_qs
                    def parse_query_params(url: str) -> List[str]:
                        query_params = []
                        params = url.split('?')[-1]
                        whitelist = ['uparams', 'upsig', 'sigparams', 'sign', 'flvsk', 'sk', 'mid', 'site']
                        data = parse_qs(params)
                        whitelist.extend(data.get('sigparams', [''])[0].split(','))
                        whitelist.extend(data.get('uparams', [''])[0].split(','))
                        if not params or params.startswith('http'):
                            return query_params
                        for param in params.split('&'):
                            if param.split('=')[0] not in whitelist:
                                continue
                            query_params.extend(["--http-query-param", param])
                        return query_params
                    streamlink_cmd.extend(parse_query_params(self.raw_stream_url))
                streamlink_cmd.extend([
                    self.raw_stream_url,
                    'best',
                    '-O'
                ])
                streamlink_proc = subprocess.Popen(streamlink_cmd, stdout=subprocess.PIPE)
                input_uri = 'pipe:0'
            else:
                input_args += ['-headers', ''.join('%s: %s\r\n' % x for x in self.stream_headers.items()),
                               '-rw_timeout', '20000000']
                if '.m3u8' in urlparse(self.raw_stream_url).path:
                    input_args += ['-max_reload', '1000']
                input_uri = self.raw_stream_url

            input_args += ['-i', input_uri]

            duration = get_duration(self.segment_time, self.time_range)
            if duration:
                output_args += ['-to', duration]
            if self.file_size:
                output_args += ['-fs', str(self.file_size)]

            output_args += self.opt_args

            if self.suffix == 'mp4':
                output_args += ['-bsf:a', 'aac_adtstoasc', '-f', 'mp4']
            elif self.suffix == 'ts':
                output_args += ['-f', 'mpegts']
            elif self.suffix == 'mkv':
                output_args += ['-f', 'matroska']
            else:
                output_args += ['-f', self.suffix]

            args = ['ffmpeg', '-y', *input_args, *output_args,
                    f'{fmt_file_name}.{self.suffix}.part']
            with subprocess.Popen(args, stdin=subprocess.DEVNULL if not streamlink_proc else streamlink_proc.stdout,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
                for line in iter(proc.stdout.readline, b''):  # b'\n'-separated lines
                    decode_line = line.rstrip().decode(errors='ignore')
                    print(decode_line)
                    logger.debug(decode_line)

            if proc.returncode == 0:
                # 文件重命名
                self.download_file_rename(f'{fmt_file_name}.{self.suffix}.part', f'{fmt_file_name}.{self.suffix}')
                # 触发分段事件
                self._download_segment_callback(f'{fmt_file_name}.{self.suffix}')
                return True
            else:
                return False
        finally:
            try:
                if streamlink_proc:
                    streamlink_proc.terminate()
                    streamlink_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                    streamlink_proc.kill()
            except:
                logger.exception(f'terminate {self.fname} failed')

    def _download_segment_callback(self, file_name: str):
        """
        分段后触发返回含后戳的文件名
        """
        exclude_ext_file_name = os.path.splitext(file_name)[0]
        danmaku_file_name = os.path.splitext(file_name)[0] + '.xml'
        if self.danmaku:
            self.danmaku.save(danmaku_file_name)
            # 自动生成 ASS 字幕
            try:
                from biliup.Danmaku import convert_danmaku_to_ass
                ass_file = convert_danmaku_to_ass(danmaku_file_name)
                if ass_file:
                    logger.info(f"ASS 字幕已自动生成: {ass_file}")
            except Exception as e:
                logger.warning(f"自动生成 ASS 字幕失败: {e}")


    def download_success_callback(self):
        pass


    def download_cover(self, fmtname):
        # 获取封面
        if self.use_live_cover and self.live_cover_url is not None:
            try:
                save_dir = f'cover/{self.__class__.__name__}/{self.fname}/'
                if not os.path.exists(save_dir):
                    os.makedirs(save_dir)

                url_path = urlparse(self.live_cover_url).path
                suffix = None
                if '.jpg' in url_path:
                    suffix = 'jpg'
                elif '.png' in url_path:
                    suffix = 'png'
                elif '.webp' in url_path:
                    suffix = 'webp'

                if suffix:
                    live_cover_path = f'{save_dir}{fmtname}.{suffix}'
                    if os.path.exists(live_cover_path):
                        self.live_cover_path = live_cover_path
                    else:
                        response = requests.get(self.live_cover_url, headers=self.fake_headers, timeout=30)
                        with open(live_cover_path, 'wb') as f:
                            f.write(response.content)

                    if suffix == 'webp':
                        with Image.open(live_cover_path) as img:
                            img = img.convert('RGB')
                            img.save(f'{save_dir}{fmtname}.jpg', format='JPEG')
                        os.remove(live_cover_path)
                        live_cover_path = f'{save_dir}{fmtname}.jpg'

                    self.live_cover_path = live_cover_path
                    logger.info(
                        f'{self.plugin_msg}: 封面下载成功，路径：{os.path.abspath(self.live_cover_path)}')
                else:
                    logger.warning(
                        f'{self.plugin_msg}: 封面为不支持的格式：{self.live_cover_url}')
            except:
                logger.exception(f'{self.plugin_msg}: 封面下载失败')

    async def acheck_url_healthy(self, url):
        async def __client_get(url, stream: bool = False):
            client.headers.update(self.fake_headers)
            if stream:
                async with client.stream("GET", url, timeout=60, follow_redirects=False) as response:
                    pass
            else:
                response = await client.get(url)
            if response.status_code not in (301, 302):
                response.raise_for_status()
            return response

        try:
            if '.m3u8' in url:
                r = await __client_get(url)
                import m3u8
                m3u8_obj = m3u8.loads(r.text)
                if m3u8_obj.is_variant:
                    url = m3u8_obj.playlists[0].uri
                    logger.info(f'{self.plugin_msg}: stream url: {url}')
                    r = await __client_get(url)
            else:  # 处理 Flv
                r = await __client_get(url, stream=True)
                if r.headers.get('Location'):
                    url = r.headers['Location']
                    # logger.info(f'{self.plugin_msg}: stream url: {url}')
                    # url = self.replace_url(url)
                    logger.info(f'{self.plugin_msg}: stream url: {url}')
                    r = await __client_get(url, stream=True)
            if r.status_code == 200:
                return url
        except HTTPStatusError as e:
            logger.debug(f'{self.plugin_msg}: url {url}: status_code-{e.response.status_code}')
        except:
            logger.debug(f'{self.plugin_msg}: url {url}: ', exc_info=True)
        return None

    def gen_download_filename(self, is_fmt=False):
        if self.filename_prefix:  # 判断是否存在自定义录播命名设置
            filename = (self.filename_prefix.format(streamer=self.fname, title=self.room_title).encode(
                'unicode-escape').decode()).encode().decode("unicode-escape")
        else:
            filename = f'{self.fname}%Y-%m-%dT%H_%M_%S'
        filename = get_valid_filename(filename)
        if is_fmt:
            file_time = time.time()
            while True:
                fmt_file_name = time.strftime(filename.encode("unicode-escape").decode(),
                                              time.localtime(file_time)).encode().decode("unicode-escape")
                if os.path.exists(f"{fmt_file_name}.{self.suffix}"):
                    file_time += 1
                else:
                    return fmt_file_name
        else:
            return filename

    def update_headers(self, headers):
        pass

    @staticmethod
    def download_file_rename(old_file_name, file_name):
        try:
            os.rename(old_file_name, file_name)
            logger.info(f'更名 {old_file_name} 为 {file_name}')
        except:
            logger.error(f'更名 {old_file_name} 为 {file_name} 失败', exc_info=True)

    def danmaku_init(self):
        pass

    def close(self):
        pass


def stream_gears_download(url, headers, file_name, segment_time=None, file_size=None,
                          file_name_callback: Callable[[str], None] = None):

    segment = stream_gears.PySegment()
    if segment_time:
        seg_time = segment_time.split(':')
        # print(int(seg_time[0]) * 60 * 60 + int(seg_time[1]) * 60 + int(seg_time[2]))
        segment.time = int(seg_time[0]) * 60 * 60 + int(seg_time[1]) * 60 + int(seg_time[2])
    if file_size:
        segment.size = file_size
    if file_size is None and segment_time is None:
        segment.size = 8 * 1024 * 1024 * 1024
    try:
        if file_name_callback:
            stream_gears.download_with_callback(
                url,
                headers,
                file_name,
                segment,
                file_name_callback
            )
        else:
            stream_gears.download(
                url,
                headers,
                file_name,
                segment,
            )
    except Exception as e:
        logger.error(f"stream_gears 下载失败 (url={url[:120]}...): {e}")
        raise


def sync_download(stream_url, headers, segment_duration=0, max_file_size=100, output_prefix="segment", stream_info=None, file_name_callback: Callable[[str], None] = None, database_row_id=0, global_config=None, refresh_url_callback=None, save_dir=None, danmaku_render_video=False):
    logger.info(f"启动同步下载器 max_file_size {max_file_size}MB"
                + (f"，分段时长 {segment_duration}s" if segment_duration else "，仅按文件大小分段"))
    video_queue = queue.SimpleQueue()
    # save_dir 统一来源：显式传入优先，否则取全局 sync_save_dir。
    # tee 落盘与弹幕合成都依赖它，单一来源避免不一致。
    if save_dir is None:
        save_dir = (global_config or {}).get('sync_save_dir')

    def upload(video_queue, stream_info, stop_event: threading.Event):
        data = dict(stream_info)
        if "title" not in data:
            data["title"] = stream_info.get("title", "")

        stream_info.update(data)
        logger.info(f"stream_info: {stream_info}")
        init_params = inspect.signature(BiliWebAsync.__init__).parameters
        filtered_info = {key: value for key, value in stream_info.items() if key in init_params}

        if global_config:
            filtered_info['submit_api'] = global_config.get('submit_api')
            filtered_info['lines'] = global_config.get('lines', 'AUTO')
            filtered_info['save_dir'] = save_dir
        filtered_info['principal'] = ""
        filtered_info["data"] = stream_info
        uploader = BiliWebAsync(**filtered_info, video_queue=video_queue)
        _upload_result = uploader.upload(
            total_size=max_file_size * 1024 * 1024,
            stop_event=stop_event, output_prefix=output_prefix,
            file_name_callback=file_name_callback, database_row_id=database_row_id)
        logger.info(f"{stream_info['name']} 上传器结束")

        # ⭐ 原始多P 稿件是否真的投上了。兼容旧返回（list）→ 视为未知，按成功处理。
        # 2026-12-17 事故：preupload 连续失败 8 次 → videos.aid 为 None，
        # 但 upload() 照常返回，弹幕版上传后源分段被删 → 原始稿件永久无法补投。
        if isinstance(_upload_result, dict):
            _origin_submitted = bool(_upload_result.get('submitted'))
            logger.info(
                f"[origin] 原始多P 投稿状态: submitted={_origin_submitted} "
                f"aid={_upload_result.get('aid')} bvid={_upload_result.get('bvid')} "
                f"parts={_upload_result.get('parts')}")
        else:
            _origin_submitted = True
            logger.warning("[origin] 上传器返回旧格式，无法确认原始投稿状态，按成功处理")

        # ⭐ 碎段合并：把 <5 分钟的本地分段并入相邻段。
        # 必须在 uploader.upload() **之后**做 —— 上传流的 total_size 是 preupload
        # 申报的硬上限，queue_reader_generator 按它截断，多塞数据会被静默丢弃。
        # 这里只动本地 _N.mkv（后续压弹幕版的源），线上分P 已在录制时切好不受影响。
        # 放在弹幕压制**之前**：合并后分段数变少，弹幕版合并源也少一个碎片。
        try:
            _merge_min = _cfg_num(global_config, 'segment_merge_min_seconds',
                                 SEGMENT_MERGE_MIN_SECONDS)
            if _merge_min and _merge_min > 0:
                from biliup.engine.segment_merge import merge_short_segments
                _n = merge_short_segments(save_dir, output_prefix,
                                          min_seconds=_merge_min, dry_run=False)
                if _n:
                    logger.info(f"[merge] 碎段合并完成，共 {_n} 组")
            else:
                logger.info("[merge] 碎段合并已关闭(min_seconds<=0)")
        except Exception:
            logger.exception("[merge] 碎段合并异常（不影响投稿，继续弹幕压制）")

        # ⚠️ 弹幕版：边录边传主流程（原始多P稿件）结束后，若开启 danmaku_render_video，
        # 把全场累计弹幕压制到合并后的视频，作为【独立稿件】上传（两套、两个视频）。
        logger.info(f"[danmaku-video] upload 线程到达弹幕压制入口 render={danmaku_render_video} save_dir={save_dir}")
        _render_and_upload_danmaku_video(
            save_dir, output_prefix, stream_info, global_config, database_row_id,
            danmaku_render_video=danmaku_render_video,
            origin_submitted=_origin_submitted)

    downloader = SyncDownloader(stream_url, headers, segment_duration, max_file_size, output_prefix, video_queue,
                                refresh_url_callback=refresh_url_callback,
                                save_dir=save_dir)

    # 启动上传器
    upload_thread = threading.Thread(target=upload, args=(video_queue, stream_info, downloader.stop_event), daemon=True)
    upload_thread.start()

    downloader.run()
    # 下载器结束后通知上传器没有更多数据，避免消费端无限等待
    video_queue.put(None)
    downloader.stop_event.set()
    logger.info(f"{stream_info['name']} 下载器结束")


def _safe_remove(path):
    """尽力删除文件，忽略一切异常（清理中间产物用）。"""
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _concat_videos(seg_paths: List[str], out_path: str) -> bool:
    """用 ffmpeg concat demuxer 把多段 mkv 无损拼接成一条连续时间轴的视频。

    concat demuxer 会自动把后续分段的 DTS/PTS 偏移到前一段之后，
    因此 -c copy 也能得到时间轴连续、播放无缝的结果（弹幕压制依赖此连续性）。
    """
    if not seg_paths:
        return False
    list_path = out_path + '.concat.txt'
    try:
        with open(list_path, 'w', encoding='utf-8') as f:
            for p in seg_paths:
                # -safe 0 下需要合法路径；Windows 反斜杠统一转正斜杠避免被当转义
                safe = p.replace('\\', '/')
                f.write(f"file '{safe}'\n")
        cmd = ['ffmpeg', '-y', '-loglevel', 'error',
               '-f', 'concat', '-safe', '0', '-i', list_path,
               '-c', 'copy', out_path]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            logger.error(f"[danmaku-video] 拼接视频失败: "
                         f"{proc.stderr.decode('utf-8', 'ignore')[-800:]}")
            return False
        return os.path.exists(out_path) and os.path.getsize(out_path) > 0
    except Exception as e:
        logger.exception(f"[danmaku-video] 拼接视频异常: {e}")
        return False
    finally:
        _safe_remove(list_path)


def _render_and_upload_danmaku_video(save_dir, output_prefix, stream_info, global_config, database_row_id,
                                  danmaku_render_video=None, origin_submitted=True):
    """边录边传结束后，把全场累计弹幕压制到合并视频，作为独立稿件上传。

    设计约束（必读）：边录边传的弹幕是【累计】时间轴 —— 每段
    _download_segment_callback 都调用 danmaku.save() 写出完整 danmaku_list，
    所以单段 XML 里的弹幕时间戳覆盖全场。若逐段压制，弹幕时间轴会与单段视频
    错位。故此处：
      1) 合并所有分段 tee 文件为一条连续时间轴视频；
      2) 取【最后一段】那份含全场弹幕的 XML → ASS；
      3) 压制得到一条弹幕版视频；
      4) 用 BiliWeb 文件上传器作为【独立稿件】提交（与原始多P稿件分离）。
    """
    # 有效性以调用方传入的「已解析」开关为准；未传时回退到全局配置（兼容旧调用）。
    if danmaku_render_video is None:
        _ov = (stream_info or {}).get('override', {})
        if isinstance(_ov, dict) and 'danmaku_render_video' in _ov:
            danmaku_render_video = bool(_ov['danmaku_render_video'])
        else:
            danmaku_render_video = bool((global_config or {}).get('danmaku_render_video', False))
    if not danmaku_render_video:
        logger.info("[danmaku-video] 未开启 danmaku_render_video，跳过弹幕版上传")
        return
    if not save_dir or not os.path.isdir(save_dir):
        logger.warning(
            "[danmaku-video] 未配置本地落盘目录(sync_save_dir)，无法生成弹幕版，跳过。"
            "（开启「合成弹幕视频」需同时启用本地落盘）")
        return

    # 1. 收集分段 tee 文件（按数字序号排序，保证拼接顺序）
    pat = re.compile(re.escape(output_prefix) + r'_(\d+)\.mkv$')
    seg_files = []
    try:
        for name in os.listdir(save_dir):
            m = pat.match(name)
            if m:
                seg_files.append((int(m.group(1)), os.path.join(save_dir, name)))
    except Exception as e:
        logger.warning(f"[danmaku-video] 读取落盘目录失败: {e}")
        return
    seg_files.sort()
    seg_paths = [p for _, p in seg_files]
    if not seg_paths:
        logger.warning(f"[danmaku-video] 落盘目录未找到任何分段文件 {output_prefix}_*.mkv，跳过")
        return

    # 2. 合并为连续时间轴视频
    merged = os.path.join(save_dir, f"{output_prefix}__danmaku_src.mkv")
    if not _concat_videos(seg_paths, merged):
        return

    # 3. 取最后一段的累计弹幕 XML → ASS（覆盖全场弹幕）
    last_idx = seg_files[-1][0]
    last_xml = os.path.join(save_dir, f"{output_prefix}_{last_idx}.xml")
    if not os.path.exists(last_xml):
        xmls = [os.path.join(save_dir, n) for n in os.listdir(save_dir)
                if n.startswith(output_prefix) and n.endswith('.xml')]
        if not xmls:
            logger.warning("[danmaku-video] 未找到任何弹幕 XML，跳过")
            _safe_remove(merged)
            return
        last_xml = max(xmls, key=os.path.getmtime)
    try:
        from biliup.Danmaku import convert_danmaku_to_ass
        _cfg = global_config or {}
        ass_file = convert_danmaku_to_ass(
            last_xml,
            font_name=_cfg.get('danmaku_ass_font', 'Microsoft YaHei'),
            font_size=_cfg.get('danmaku_ass_fontsize', 25),
            color=_cfg.get('danmaku_ass_color', '00FFFFFF'),
            danmaku_speed=_cfg.get('danmaku_ass_speed', 8),
            line_count=_cfg.get('danmaku_ass_line_count', 12),
        )
    except Exception as e:
        logger.exception(f"[danmaku-video] 生成 ASS 失败: {e}")
        ass_file = None
    if not ass_file or not os.path.exists(ass_file):
        logger.warning("[danmaku-video] ASS 字幕生成失败，跳过弹幕版上传")
        _safe_remove(merged)
        return

    # 4. 压制弹幕视频（合并源 → 弹幕版 mp4）
    out_mp4 = os.path.join(save_dir, f"{output_prefix}__danmaku.mp4")
    try:
        from biliup.Danmaku.video_renderer import render_danmaku_video
        result = render_danmaku_video(
            merged, ass_file, out_mp4,
            use_gpu=(global_config or {}).get('danmaku_use_gpu', False),
            video_codec=(global_config or {}).get('danmaku_video_codec', 'libx264'),
            preset=(global_config or {}).get('danmaku_preset', 'medium'),
            crf=(global_config or {}).get('danmaku_crf', 23),
        )
    except Exception as e:
        logger.exception(f"[danmaku-video] 压制弹幕视频异常: {e}")
        result = None
    _safe_remove(merged)  # 合并中间文件可回收
    if not result or not os.path.exists(out_mp4):
        logger.error("[danmaku-video] 弹幕视频压制失败，跳过上传")
        return

    # 5. 作为独立稿件上传（与原始多P稿件分离，两套、两个视频）
    try:
        from biliup.plugins.bili_webup import BiliWeb
        from biliup.engine.upload import UploadBase
        # ⭐ 真因(2026-12-15 定位): global_config 的实际类型是 Rust 注入的 OnceConfig
        # (crates/stream-gears/src/server.rs:311)，不是 dict。
        # OnceConfig.get(key) 在 **key 不存在且未传 default** 时会主动抛
        #   AttributeError("object has no attribute '<key>'")   (server.rs:351-356)
        # 原代码 (global_config or {}).get('description') 未传 default → 该 key 不存在 → 抛异常，
        # 导致弹幕版上传 4/4 全败。异常消息里是 'description'，极易误判为 Nuitka 折叠问题。
        # ✅ 正解: 显式传 default，OnceConfig 与 dict 都不会抛，且能真正读到配置值。
        def _cfg_get(key, default=None):
            if global_config is None:
                return default
            getter = getattr(global_config, 'get', None)
            if getter is None:
                return default
            try:
                val = getter(key, default)   # 关键: 必须带 default
            except Exception:
                return default
            return default if val is None else val

        desc = _cfg_get('description', '')
        # 用副本改写标题/简介，避免与原始稿件同名难以区分（原始稿件已提交完，不受影响）
        _data = dict(stream_info)
        _data['format_title'] = (stream_info.get('format_title') or '') + '【弹幕版】'
        uploader2 = BiliWeb(
            principal="",
            data=_data,
            user=_cfg_get('user', {}),
            user_cookie=_cfg_get('user_cookie', 'cookies.json'),
            submit_api=_cfg_get('submit_api'),
            copyright=_cfg_get('copyright', 2),
            lines=_cfg_get('lines', 'AUTO'),
            tid=_cfg_get('tid', 122),
            tags=_cfg_get('tags'),
            description=f"{desc}【弹幕版】",
            dynamic=_cfg_get('dynamic', ''),
        )
        uploader2.upload([UploadBase.FileInfo(video=out_mp4, danmaku=None)],
                         database_row_id=database_row_id)
        logger.info(f"[danmaku-video] 弹幕版视频已作为独立稿件上传: {out_mp4}")
        # 清理本场原始分段视频（大文件）。ass/xml/json 体积小，保留以备复查/重压制。
        #
        # ⚠️ 只有【原始多P 稿件确认投稿成功】才允许删除源分段。
        # 2026-12-17 事故（音乐实验室 12_03 场）：preupload 连续失败 8 次 → 原始稿件
        # 根本没投上，但弹幕版独立稿件上传成功后就执行了清理 → 648.2MB 源分段被删，
        # 原始多P 永久无法补投，只剩一条弹幕版稿件。
        # 源分段是重压/补投的唯一素材，宁可占磁盘也不能在状态未确认时删除。
        if origin_submitted:
            _cleanup_segment_videos(save_dir, seg_paths)
        else:
            logger.error(
                "[danmaku-video] ⚠️ 原始多P 稿件未投稿成功，保留 %d 个源分段（%s）以备补投。"
                "弹幕版已作为独立稿件上传，二者互不影响。",
                len(seg_paths), save_dir)
    except Exception as e:
        # Nuitka 会把 try 块折叠成单帧，logger.exception 的 traceback 看不到真实抛点。
        # 故显式打全堆栈 + 关键对象状态，定位 .description 之类 AttributeError 的真实来源。
        logger.error(
            "[danmaku-video] 弹幕版视频上传失败: %r (type=%s)\n%s",
            e, type(e).__name__, traceback.format_exc(),
        )
        # 诊断 dump 必须容错：_data / uploader2 可能在异常点尚未赋值，
        # 直接引用会二次抛 UnboundLocalError 把真正的堆栈吞掉（2026-12-15 踩过）。
        try:
            logger.error(
                "[danmaku-video][diag] global_config type=%s desc_key_present=%s "
                "stream_info_keys=%s",
                type(global_config).__name__,
                'description' in global_config if isinstance(global_config, dict) else 'N/A',
                sorted(stream_info.keys()) if isinstance(stream_info, dict) else repr(stream_info)[:200],
            )
        except Exception:
            logger.error("[danmaku-video][diag] config dump 自身失败", exc_info=True)
        try:
            _u2 = locals().get('uploader2')
            logger.error(
                "[danmaku-video][diag] _data=%r uploader2.data=%r uploader2.desc=%r",
                locals().get('_data'), getattr(_u2, 'data', None) if _u2 else None,
                getattr(_u2, 'desc', None) if _u2 else None,
            )
        except Exception:
            logger.error("[danmaku-video][diag] diag dump 自身失败", exc_info=True)
    finally:
        # 上传完成，清理压制产物（原始 tee 分段在弹幕版上传成功后另行清理）
        _safe_remove(out_mp4)


def _cleanup_segment_videos(save_dir: str, seg_paths: List[str]):
    """弹幕版上传成功后清理本场原始分段 mkv，释放磁盘空间。

    只删分段视频本体；ass/xml/json 等小文件保留。每删一个都记日志，
    任一失败仅告警不中断（下次可手动清理）。
    """
    freed = 0
    removed = 0
    for p in seg_paths:
        try:
            if p and os.path.exists(p):
                size = os.path.getsize(p)
                os.remove(p)
                freed += size
                removed += 1
        except Exception as e:
            logger.warning(f"[danmaku-video] 清理分段失败 {p}: {e}")
    logger.info(
        f"[danmaku-video] 已清理本场原始分段 {removed}/{len(seg_paths)} 个，"
        f"释放 {freed / 1024 / 1024:.1f} MB（落盘目录: {save_dir}）")


def get_valid_filename(name):
    """
    Return the given string converted to a string that can be used for a clean
    filename. Remove leading and trailing spaces; convert other spaces to
    underscores; and remove anything that is not an alphanumeric, dash,
    underscore, or dot.
    # >>> get_valid_filename("john's portrait in 2004.jpg")
    >>> get_valid_filename("{self.fname}%Y-%m-%dT%H_%M_%S")
    '{self.fname}%Y-%m-%dT%H_%M_%S'
    """
    # s = str(name).strip().replace(" ", "_") #因为有些人会在主播名中间加入空格，为了避免和录播完毕自动改名冲突，所以注释掉
    s = re.sub(r"(?u)[^-\w.%{}\[\]【】「」（）・°、。+\s]", "", str(name))
    if s in {"", ".", ".."}:
        raise RuntimeError("Could not derive file name from '%s'" % name)

    # 处理%百分号
    directives = {
        'a', 'A', 'w', 'd', 'b', 'B', 'm', 'y', 'Y',
        'H', 'I', 'p', 'M', 'S', 'f', 'z', 'Z',
        'j', 'U', 'W', 'c', 'x', 'X', '%'
    }
    s = re.sub(r"%(.?)", lambda m: f"%{m[1]}" if m[1] in directives else f"%%{m[1]}", s)

    return s


def get_duration(segment_time_str, time_range_str):
    """
    计算当前时间到给定结束时间的时差
    如果计算的时差大于segment_time，则返回segment_time。
    """
    try:
        time_range = json.loads(time_range_str)
        if not isinstance(time_range, (list, tuple)) or len(time_range) != 2:
            return segment_time_str
        end_time = datetime.fromisoformat(time_range[1].replace('Z', '+00:00')).time()
    except Exception as e:
        return segment_time_str

    now = datetime.now(timezone.utc).time()
    now_sec = now.hour * 3600 + now.minute * 60 + now.second
    end_sec = end_time.hour * 3600 + end_time.minute * 60 + end_time.second

    # 计算到结束时间的秒数
    diff = end_sec - now_sec if end_sec >= now_sec else (24 * 3600 - now_sec + end_sec)

    try:
        h, m, s = map(int, segment_time_str.split(':'))
        segment_sec = h * 3600 + m * 60 + s
    except Exception:
        return segment_time_str

    if diff > segment_sec:
        return segment_time_str

    hours = diff // 3600
    minutes = (diff % 3600) // 60
    seconds = diff % 60

    return f"{hours:02}:{minutes:02}:{seconds:02}"


class BatchCheck(ABC):
    @staticmethod
    @abstractmethod
    async def abatch_check(check_urls: List[str]) -> AsyncGenerator[str, None]:
        """
        批量检测直播或下载状态
        返回的是url_list
        """
