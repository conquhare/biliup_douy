import asyncio
import base64
import concurrent.futures
import hashlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
import queue
import urllib.parse
from dataclasses import asdict, dataclass, field, InitVar
from json import JSONDecodeError
from os.path import splitext, basename
from typing import Callable, Dict, Union, Any, List
from urllib import parse
from urllib.parse import quote

# import aiohttp
from concurrent.futures.thread import ThreadPoolExecutor
import concurrent
import requests.utils
import rsa
import xml.etree.ElementTree as ET
from requests.adapters import HTTPAdapter, Retry

from ..engine import Plugin
from ..engine.upload import UploadBase, logger


logger = logging.getLogger('biliup.engine.bili_web_sync')

# ⭐ 跨场追加判定阈值（用户规则 2026-12-28）：同一房间两次成功投稿间隔 ≤ 此值
# （断流重连/跨00点接续）→ 允许追加到上一场稿件；间隔 > 此值（隔了几个小时的新一场）
# → 必须开新稿件。旧 bug: sync_downloader_map 只按房间 id 复用上一场 aid 且从不清除，
# 次日场次全被追加进前几场的稿件（如 11-21 22_40 挂进 11-19 22_56 的 BV，371 稿件中
# 132 处跨场拼接）。修复需走 CI 重建（Python 固化进 pyd）。
_SESSION_GAP_SECONDS = 6 * 3600


def resolve_ass_file(save_path, save_dir=None):
    """根据录制路径定位实际生成的 ASS 字幕文件。

    抽成模块级纯函数（不依赖 self / 网络），便于在没有开播的情况下
    用单元测试验证多段录制下的文件名错位问题。

    背景：边录边传是异步分片上传，弹幕在【最后一段】结束时才 save()，
    但此刻传入的save_path 仍是【当前段】的名字。实测 3 段录制时：
      当前段 save_path = xxx_1.mkv → 直接推导 xxx_1.ass
      实际生成         = xxx_2.ass（最后一段的回调产物）
    导致 os.path.exists 恒为 False，字幕上传被静默跳过。

    返回：存在的 ass 路径；找不到时返回推导出的期望路径（供调用方告警打印）。
    """
    ass_file = os.path.splitext(save_path)[0] + '.ass'
    if not save_path or os.path.exists(ass_file):
        return ass_file

    # 退路：save_dir 下按前缀找最新生成的 ass（文件名带分片序号）
    try:
        prefix = os.path.splitext(os.path.basename(save_path))[0]
        stem = prefix.rsplit('_', 1)[0]  # 去掉 _1 / _2 分片后缀
        candidates = []
        search_dir = save_dir or os.path.dirname(save_path) or '.'
        for name in os.listdir(search_dir):
            if name.startswith(stem) and name.endswith('.ass'):
                path = os.path.join(search_dir, name)
                candidates.append((os.path.getmtime(path), path))
        if candidates:
            return max(candidates)[1]
    except Exception as e:
        logger.warning(f"查找字幕文件失败: {e}")
    return ass_file


@Plugin.upload(platform="bili_web_sync")
class BiliWebAsync(UploadBase):
    def __init__(
            self, principal, data, submit_api=None, copyright=2, postprocessor=None, dtime=None,
            dynamic='', lines='AUTO', threads=3, tid=122, tags=None, cover_path=None, description='',
            dolby=0, hires=0, no_reprint=0, is_only_self=0, charging_pay=0, credits=None,
            user_cookie='cookies.json', copyright_source=None, extra_fields="", video_queue=None,
            save_dir=None
    ):
        super().__init__(principal, data, persistence_path='bili.cookie', postprocessor=postprocessor)
        if credits is None:
            credits = []
        if tags is None:
            tags = []
        self.lines = lines
        self.submit_api = submit_api
        self.threads = threads
        self.tid = tid
        self.tags = tags
        self.dtime = dtime
        if cover_path:
            self.cover_path = cover_path
        elif "live_cover_path" in self.data:
            self.cover_path = self.data["live_cover_path"]
        else:
            self.cover_path = None
        self.desc = description
        self.credits = credits
        self.dynamic = dynamic
        self.copyright = copyright
        self.dolby = dolby
        self.hires = hires
        self.no_reprint = no_reprint
        self.is_only_self = is_only_self
        self.charging_pay = charging_pay
        self.copyright_source = copyright_source
        self.extra_fields = extra_fields

        self.user_cookie = user_cookie
        self.video_queue: queue.SimpleQueue = video_queue
        self.save_dir = save_dir

    def upload(self, total_size: int, stop_event: threading.Event, output_prefix: str, file_name_callback: Callable[[str], None] = None, database_row_id=0) -> List[UploadBase.FileInfo]:
        # print("开始同步上传")
        logger.info(f"开始同步上传 {database_row_id}")
        # ⚠️ context 必须在此导入：投稿收尾(228/229行)的 sync_downloader_map 判定依赖它。
        # 旧代码漏了这句 → videos.aid 非空时 229 行 NameError 杀死 upload 线程(子线程异常走 stderr 被丢弃, 静默),
        # 导致永远到不了 download.py 的弹幕版压制(_render_and_upload_danmaku_video)。
        from biliup.app import context
        file_index = 1
        videos = Data()
        bili = BiliBili(videos, save_dir=self.save_dir)
        bili.database_row_id = database_row_id

        bili.login(self.persistence_path, self.user_cookie)
        videos.title = self.data["format_title"][:80]  # 稿件标题限制80字
        if self.credits:
            videos.desc_v2 = self.creditsToDesc_v2()
        else:
            videos.desc_v2 = [{
                "raw_text": self.desc,
                "biz_id": "",
                "type": 1
            }]
        videos.desc = self.desc
        videos.copyright = self.copyright
        if self.copyright == 2:
            videos.source = self.data.get("url", "")  # 添加转载地址说明
        # 设置视频分区,默认为174 生活，其他分区
        videos.tid = self.tid
        videos.set_tag(self.tags)
        if self.dtime:
            videos.delay_time(int(time.time()) + self.dtime)
        if self.cover_path:
            videos.cover = bili.cover_up(self.cover_path).replace('http:', '')

        # 其他参数设置
        videos.extra_fields = self.extra_fields
        videos.dolby = self.dolby
        videos.hires = self.hires
        videos.no_reprint = self.no_reprint
        videos.is_only_self = self.is_only_self
        videos.charging_pay = self.charging_pay

        thread_list = []
        while True:
            file_name = f"{output_prefix}_{file_index}.mkv"
            data_size = 0
            video_upload_queue = queue.SimpleQueue()

            # 先读取第一个数据块，空分段直接跳过上传
            # 避免为 0 字节分段启动上传线程和调用 preupload API
            try:
                first_data = self.video_queue.get(timeout=30)
            except queue.Empty:
                if stop_event.is_set():
                    break
                continue

            if first_data is None:
                # 空分段（ffmpeg 无输出数据），跳过上传
                logger.info(f"[consumer] {file_name} 空分段（0字节），跳过上传")
                stop_event.set()
                break

            data_size = len(first_data)
            video_upload_queue.put(first_data)

            # 有数据，启动上传线程
            t = threading.Thread(target=bili.upload_stream, args=(video_upload_queue,
                                 file_name, total_size, self.lines, videos, stop_event, file_name_callback), daemon=True, name=f"upload_{file_index}")
            thread_list.append(t)
            t.start()

            # 继续读取剩余数据
            while True:
                try:
                    data = self.video_queue.get(timeout=10)
                except queue.Empty:
                    if stop_event.is_set():
                        video_upload_queue.put(None)
                        break
                    continue

                if data is None:
                    video_upload_queue.put(None)
                    break

                video_upload_queue.put(data)
                data_size += len(data)
            logger.info(f"[consumer] 读取 {file_name} {data_size} 字节")
            file_index += 1
            logger.info(f"[consumer] bili.video.videos {bili.video.videos}")
            if data_size < 100:
                logger.info(f"[consumer] 数据量过小 ({data_size} 字节)，停止下载")
                stop_event.set()
                video_upload_queue.put(None)

            if stop_event.is_set():
                video_upload_queue.put(None)
                break

        logger.info("等待上传线程结束")
        for t in thread_list:
            t.join()

        # 检查是否已有 aid（upload_stream 中已投稿），避免重复投稿
        if videos.aid is not None:
            logger.info(f"稿件已投稿 (aid={videos.aid})，跳过最终投稿")
        elif videos.videos:
            try:
                ret = bili.submit(self.submit_api, videos=videos)
                logger.info(f"最终投稿成功: {ret}")
            except Exception as e:
                logger.error(f"最终投稿失败: {e}")
        else:
            logger.info("没有有效分段需要投稿，跳过最终投稿")

        # 边录边传：全部投稿完成后，按分P切片统一上传整场弹幕字幕。
        # ⚠️ 必须在最终投稿之后——分P时长要等转码出来才能切片。
        logger.info(f"[finalize-entry] 投稿收尾，准备字幕上传判定 aid={videos.aid} db_row={database_row_id} in_map={str(database_row_id) in context['sync_downloader_map']}")
        if videos.aid is not None and str(database_row_id) in context["sync_downloader_map"]:
            try:
                last_part = (videos.videos or [{}])[-1].get('title') or ''
                ass_path = resolve_ass_file(
                    os.path.join(self.save_dir or '', last_part + '.mkv'), self.save_dir)
                logger.info(f"[finalize-entry] resolve_ass_file 返回: {ass_path}")
                bili._finalize_subtitles(videos.aid, ass_path)
                logger.info("[finalize-entry] _finalize_subtitles 已返回")
            except Exception as e:
                logger.warning(f"弹幕字幕统一上传失败（不影响录制与投稿）: {e}")

        # ⚠️ 返回值必须带投稿状态：调用方（download.py 的 sync_download）要据此决定
        # 能否清理本地分段。2026-12-17 事故：preupload 连续失败 → videos.aid 为 None，
        # 但 upload() 照常返回，调用方误以为投稿成功，弹幕版上传后把源分段删了，
        # 原始多P 稿件永久无法补投。
        file_list = []
        _submitted = videos.aid is not None
        logger.info(
            f"[upload-return] upload() 即将 return，交还控制权给 sync_download "
            f"(aid={videos.aid} bvid={getattr(videos, 'bvid', None)} 投稿成功={_submitted})")
        return {
            'submitted': _submitted,
            'aid': videos.aid,
            'bvid': getattr(videos, 'bvid', None),
            'parts': len(videos.videos or []),
            'file_list': file_list,
        }

    def creditsToDesc_v2(self):
        desc_v2 = []
        desc_v2_tmp = self.desc
        for credit in self.credits:
            try:
                num = desc_v2_tmp.index("@credit")
                desc_v2.append({
                    "raw_text": " " + desc_v2_tmp[:num],
                    "biz_id": "",
                    "type": 1
                })
                desc_v2.append({
                    "raw_text": credit["username"],
                    "biz_id": str(credit["uid"]),
                    "type": 2
                })
                self.desc = self.desc.replace(
                    "@credit", "@" + credit["username"] + "  ", 1)
                desc_v2_tmp = desc_v2_tmp[num + 7:]
            except IndexError:
                logger.error('简介中的@credit占位符少于credits的数量,替换失败')
        desc_v2.append({
            "raw_text": " " + desc_v2_tmp,
            "biz_id": "",
            "type": 1
        })
        desc_v2[0]["raw_text"] = desc_v2[0]["raw_text"][1:]  # 开头空格会导致识别简介过长
        return desc_v2


class BiliBili:
    def __init__(self, video: 'Data', save_dir=None):
        self.app_key = None
        self.appsec = None
        # if self.app_key is None or self.appsec is None:
        self.app_key = 'ae57252b0c09105d'
        self.appsec = 'c75875c596a69eb55bd119e74b07cfe3'
        self.__session = requests.Session()
        self.video = video
        self.__session.mount('https://', HTTPAdapter(max_retries=Retry(total=5)))
        self.__session.headers.update({
            'user-agent': "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/63.0.3239.108",
            'referer': "https://www.bilibili.com/",
            'connection': 'keep-alive'
        })
        self.cookies = None
        self.access_token = None
        self.refresh_token = None
        self.account = None
        self.__bili_jct = None
        self._auto_os = None
        self.persistence_path = 'engine/bili.cookie'

        self.save_dir = save_dir
        self.save_path = ''
        if self.save_dir and not os.path.exists(self.save_dir):
            os.makedirs(self.save_dir)

        self.database_row_id = 0

    def myinfo(self, cookies: dict = None):
        if cookies:
            requests.utils.add_dict_to_cookiejar(self.__session.cookies, cookies)
        response = self.__session.get('https://api.bilibili.com/x/space/myinfo', timeout=15)
        return response.json()

    def login(self, persistence_path, user_cookie):
        self.persistence_path = user_cookie
        if os.path.isfile(user_cookie):
            print('使用持久化内容上传')
            self.load()
        if self.cookies:
            try:
                self.login_by_cookies(self.cookies)
            except:
                logger.exception('login error')
                self.login_by_password(**self.account)
        else:
            self.login_by_password(**self.account)
        self.store()

    def load(self):
        try:
            with open(self.persistence_path) as f:
                self.cookies = json.load(f)

                self.access_token = self.cookies['token_info']['access_token']
                self.refresh_token = self.cookies['token_info']['refresh_token']
        except (JSONDecodeError, KeyError):
            logger.exception('加载cookie出错')

    def store(self):
        with open(self.persistence_path, "w") as f:
            json.dump({**self.cookies,
                       'access_token': self.access_token,
                       'refresh_token': self.refresh_token
                       }, f)

    def login_by_password(self, username, password):
        print('使用账号上传')
        key_hash, pub_key = self.get_key()
        encrypt_password = base64.b64encode(rsa.encrypt(f'{key_hash}{password}'.encode(), pub_key))
        payload = {
            "actionKey": 'appkey',
            "appkey": self.app_key,
            "build": 6270200,
            "captcha": '',
            "challenge": '',
            "channel": 'bili',
            "device": 'phone',
            "mobi_app": 'android',
            "password": encrypt_password,
            "permission": 'ALL',
            "platform": 'android',
            "seccode": "",
            "subid": 1,
            "ts": int(time.time()),
            "username": username,
            "validate": "",
        }
        response = self.__session.post("https://passport.bilibili.com/x/passport-login/oauth2/login", timeout=5,
                                       data={**payload, 'sign': self.sign(parse.urlencode(payload))})
        r = response.json()
        if r['code'] != 0 or r.get('data') is None or r['data'].get('cookie_info') is None:
            raise RuntimeError(r)
        try:
            for cookie in r['data']['cookie_info']['cookies']:
                self.__session.cookies.set(cookie['name'], cookie['value'])
                if 'bili_jct' == cookie['name']:
                    self.__bili_jct = cookie['value']
            self.cookies = self.__session.cookies.get_dict()
            self.access_token = r['data']['token_info']['access_token']
            self.refresh_token = r['data']['token_info']['refresh_token']
        except:
            raise RuntimeError(r)
        return r

    def login_by_cookies(self, cookie):
        cookies_dict = {c['name']: c['value'] for c in cookie['cookie_info']['cookies']}
        requests.utils.add_dict_to_cookiejar(self.__session.cookies, cookies_dict)
        if 'bili_jct' in cookies_dict:
            self.__bili_jct = cookies_dict['bili_jct']
        data = self.__session.get("https://api.bilibili.com/x/web-interface/nav", timeout=5).json()
        if data["code"] != 0:
            raise Exception(data)
        print('使用cookies上传')

    def sign(self, param):
        return hashlib.md5(f"{param}{self.appsec}".encode()).hexdigest()

    def get_key(self):
        url = "https://passport.bilibili.com/x/passport-login/web/key"
        payload = {
            'appkey': f'{self.app_key}',
            'sign': self.sign(f"appkey={self.app_key}"),
        }
        response = self.__session.get(url, data=payload, timeout=5)
        r = response.json()
        if r and r["code"] == 0:
            return r['data']['hash'], rsa.PublicKey.load_pkcs1_openssl_pem(r['data']['key'].encode())

    def probe(self):
        ret = self.__session.get('https://member.bilibili.com/preupload?r=probe', timeout=5).json()
        logger.info(f"线路:{ret['lines']}")
        data, auto_os = None, None
        min_cost = 0
        if ret['probe'].get('get'):
            method = 'get'
        else:
            method = 'post'
            data = bytes(int(1024 * 0.1 * 1024))
        for line in ret['lines']:
            start = time.perf_counter()
            try:
                test = self.__session.request(method, f"https:{line['probe_url']}", data=data, timeout=30)
            except Exception as e:
                # 单条线路探测失败（SSL 证书 / 连接 / 超时等）不应中断整体探测，
                # 继续尝试剩余候选线路，避免一条线路异常导致整个上传线程崩溃
                logger.warning(f"线路探测失败，跳过 {line.get('query')}: {type(e).__name__}: {e}")
                continue
            cost = time.perf_counter() - start
            print(line['query'], cost)
            if test.status_code != 200:
                logger.warning(f"线路 {line.get('query')} 返回状态码 {test.status_code}，跳过")
                continue
            if not min_cost or min_cost > cost:
                auto_os = line
                min_cost = cost
        if auto_os is None:
            logger.error("所有上传线路探测均失败")
            return None
        auto_os['cost'] = min_cost
        return auto_os

    def upload_stream(
            self,
            stream_queue: queue.SimpleQueue,
            file_name,
            total_size,
            lines='AUTO',
            videos: 'Data' = None,
            stop_event: threading.Event = None,
            file_name_callback: Callable[[str], None] = None,
            submit_api: Callable[[str], None] = None
    ):
        # ⚠️ 本方法运行在 daemon 线程(upload_N)，异常默认只进无人收取的 stderr。
        # 2026-12-24~12-27 事故: bcut 参数导致 ?uploads 400 → KeyError 每段静默死亡,
        # ds_update.log 只剩"开始上传/os: upos"再无下文, 全部场次 0 投稿无人察觉。
        # 此处整体兜底: 任何异常必须落 ERROR 日志并置 stop_event, 禁止静默死亡。
        try:
            return self._upload_stream_impl(stream_queue, file_name, total_size, lines,
                                            videos, stop_event, file_name_callback, submit_api)
        except Exception as e:
            import traceback as _tb
            logger.error(f"{file_name} 上传线程异常(原先会静默死亡): {type(e).__name__}: {e}\n"
                         f"{_tb.format_exc()}")
            stop_event.set()

    def _upload_stream_impl(
            self,
            stream_queue: queue.SimpleQueue,
            file_name,
            total_size,
            lines='AUTO',
            videos: 'Data' = None,
            stop_event: threading.Event = None,
            file_name_callback: Callable[[str], None] = None,
            submit_api: Callable[[str], None] = None
    ):
        from biliup.app import context

        logger.info(f"{file_name} 开始上传")
        if self.save_dir:
            self.save_path = os.path.join(self.save_dir, file_name)
        else:
            self.save_path = file_name
        cs_upcdn = ['alia', 'bda', 'bda2', 'bldsa', 'qn', 'tx', 'txa']
        jd_upcdn = ['jd-alia', 'jd-bd', 'jd-bldsa', 'jd-tx', 'jd-txa']
        preferred_upos_cdn = None
        if not self._auto_os:
            if lines in cs_upcdn:
                self._auto_os = {"os": "upos", "query": f"upcdn={lines}&probe_version=20221109",
                                 "probe_url": f"//upos-cs-upcdn{lines}.bilivideo.com/OK"}
                preferred_upos_cdn = lines
            elif lines in jd_upcdn:
                lines = lines.split('-')[1]
                self._auto_os = {"os": "upos", "query": f"upcdn={lines}&probe_version=20221109",
                                 "probe_url": f"//upos-jd-upcdn{lines}.bilivideo.com/OK"}
                preferred_upos_cdn = lines
            else:
                self._auto_os = self.probe()
            if not self._auto_os:
                # 所有候选线路均不可用，抛出明确错误，避免后续以 None 取值产生 TypeError
                raise RuntimeError("上传线路探测失败：所有候选线路均不可用（详见上方告警日志）")
            logger.info(f"线路选择 => {self._auto_os['os']}: {self._auto_os['query']}. time: {self._auto_os.get('cost')}")
        if self._auto_os['os'] == 'upos':
            upload = self.upos_stream
        else:
            logger.error(f"NoSearch:{self._auto_os['os']}")
            raise NotImplementedError(self._auto_os['os'])
        logger.info(f"os: {self._auto_os['os']}")
        query = {
            'r': self._auto_os['os'],
            'profile': 'ugcupos/bup',
            'ssl': 0,
            'version': '2.8.12',
            'build': 2081200,
            'name': file_name,
            'size': total_size,
        }
        # 2026-12-27 回退 bcut-pc 参数(37d5270, 2026-12-23 引入):
        # preupload 用 ugcfx/bcut-pc 时 B 站分配 ugcfxever 桶, 该桶拒绝
        # POST ?uploads 分片初始化(HTTP 400 InvalidArgument ec=400001004,
        # 实测 _t_probe_preupload_full.py), 旧 bup 档案的 ugcever 桶正常。
        # 只抄了 preupload 参数没抄配套上传协议 => 每个分段上传线程 KeyError
        # 静默死亡, 12-24~12-27 全部场次 0 投稿、分段只进不出撑爆磁盘。
        # 回退旧参数; 601 限流防护由下方双策略退避承担, 不依赖 bcut。
        # query.update({'profile': 'ugcfx/bcut-pc', 'version': '3.11.20', 'build': 22559864})
        # query.pop('ssl', None)
        # 2026-12-23: sync 链路 preupload 原先无任何重试，遇 601 限流/缺endpoint 一击即溃
        # (实测12-22 03:40 与 04:34 两次分段直接丢弃)。此处补双策略退避，与 bili_webup.py 一致:
        #   code=601(上传过快) => 长退避 60s 起翻倍封顶 600s，总预算 40min
        #   其他缺字段         => 快重试 8 次(5/10/15/20/25/30/30/30s，约 135s)
        import time as _time
        _RATE_LIMIT_CODE = 601
        _FAST_DEADLINE = 8
        _SLOW_BUDGET = 40 * 60
        ret = {}
        _attempt = 0
        _t_start = _time.time()
        _slow = False
        while True:
            resp = self.__session.get(
                f"https://member.bilibili.com/preupload?{self._auto_os['query']}", params=query,
                timeout=5)
            ret = resp.json()
            logger.debug(f"preupload: {ret}")
            if "chunk_size" in ret:
                if _slow:
                    logger.info(f"preupload 限流恢复，重试 {_attempt} 次后拿到 chunk_size")
                break
            _attempt += 1
            if ret.get('code') == _RATE_LIMIT_CODE:
                _slow = True
                wait = min(60 * (2 ** (min(_attempt, 4) - 1)), 600)
                if _time.time() - _t_start + wait > _SLOW_BUDGET:
                    logger.error(f"preupload 限流(code=601)退避已超 {_SLOW_BUDGET // 60}min 预算，放弃: {ret.get('info')}")
                    break
                logger.warning(f"preupload 被限流(code=601: {ret.get('info')})，第{_attempt}次长退避，等{wait}s"
                               f"（已耗 {int(_time.time() - _t_start)}s / 预算 {_SLOW_BUDGET}s）")
                _time.sleep(wait)
                continue
            if _slow:
                # 限流退避途中偶发非601响应不放弃，继续长退避直到预算耗尽
                logger.warning(f"preupload 限流退避中收到非601响应(os={ret.get('os')}, keys={list(ret.keys())[:5]})，继续长退避")
                wait = min(60 * (2 ** (min(_attempt, 4) - 1)), 600)
                if _time.time() - _t_start + wait > _SLOW_BUDGET:
                    logger.error(f"preupload 退避已超 {_SLOW_BUDGET // 60}min 预算，放弃")
                    break
                _time.sleep(wait)
                continue
            if _attempt >= _FAST_DEADLINE:
                logger.error(f"preupload 连续失败 {_attempt} 次，放弃")
                break
            wait = min(5 * _attempt, 30)
            logger.warning(f"preupload 缺 chunk_size(os={ret.get('os')}, keys={list(ret.keys())[:5]})，第{_attempt}次重试，等{wait}s")
            _time.sleep(wait)
        if "chunk_size" not in ret:
            # preupload 未返回 chunk_size，无法上传。打「上传完成」日志供前端清除状态条目。
            logger.warning(f"{file_name} preupload 未返回 chunk_size，跳过上传: {ret}")
            logger.info(f"上传完成 {file_name} （preupload 异常，跳过投稿）")
            stop_event.set()
            return
        logger.debug(f"preupload: {ret}")
        if preferred_upos_cdn:
            # 如果返回的endpoint不在probe_url中，则尝试在endpoints中校验probe_url是否可用
            if ret['endpoint'] not in self._auto_os['probe_url']:
                for endpoint in ret['endpoints']:
                    if endpoint in self._auto_os['probe_url']:
                        ret['endpoint'] = endpoint
                        logger.info(f"修改endpoint: {ret['endpoint']}")
                        break
                else:
                    logger.warning(f"选择的线路 {self._auto_os['os']} 没有返回对应 endpoint，不做修改")
        video_part = asyncio.run(upload(stream_queue, file_name, total_size, ret))
        if video_part is None:
            stop_event.set()
            # print("异常流 直接退出")
            return
        video_part['title'] = video_part['title'][:80]

        # ⭐ 尾巴分段过滤：下播/断流瞬间产生的最后一段往往只有几百 KB，
        # 但preupload 申请时声明的 total_size 是整个段的配额（常见 1.5GB），
        # 结果 B站稿件里会出现一个几秒的垃圾分P（实测10-09 场次第 2 段仅 519286 字节）。
        # 阈值取 1MB：低于此值视为无效尾巴段，不追加分P、不触发弹幕保存回调。
        # size 为 None 说明拿不到真实体积（旧链路），保守放行不做过滤。
        MIN_VALID_SEGMENT_BYTES = 1 * 1024 * 1024
        actual_size = video_part.pop('size', None)
        if actual_size is not None and actual_size < MIN_VALID_SEGMENT_BYTES:
            logger.warning(
                f"{file_name} 实际仅 {actual_size} 字节（< 1MB），判定为无效尾巴分段，"
                f"跳过投稿。本场有效分P 已保留，如无有效分段请手动确认投稿。")
            stop_event.set()
            return

        _map_key = str(self.database_row_id)
        if _map_key in context["sync_downloader_map"]:
            _last_ts = context.get('sync_session_last_ts', {}).get(_map_key)
            if _last_ts is not None and _time.time() - _last_ts > _SESSION_GAP_SECONDS:
                # 间隔超过阈值 → 判定为新的一场，丢弃旧稿件上下文（开新稿件）
                context["sync_downloader_map"].pop(_map_key, None)
                logger.info(f"{file_name}: 距上一场投稿已超过 {_SESSION_GAP_SECONDS // 3600} 小时，"
                            f"判定为新场次，开新稿件（不复用旧 aid/title）")
        if _map_key in context["sync_downloader_map"]:
            context_data = context["sync_downloader_map"][_map_key].copy()
            context_data.pop('subtitle', None)
            videos = Data(**context_data)

        videos.append(video_part)  # 添加已经上传的视频
        edit = False if videos.aid is None else True
        ret = self.submit(submit_api=submit_api, edit=edit, videos=videos)
        if ret["code"] != 0:
            logger.error(f"投稿失败 [{ret['code']}]: {ret.get('message', '未知错误')}")
            return
        # logger.info(f"上传成功: {ret}")
        if edit:
            logger.info(f"编辑添加成功: {ret}")
        else:
            logger.info(f"上传成功: {ret}")
        aid = ret['data']['aid']
        videos.aid = aid
        context['sync_downloader_map'][str(self.database_row_id)] = videos.__dict__
        # 记录本房间最后一次成功投稿时间，供跨场追加阈值判定（见 _SESSION_GAP_SECONDS）
        context.setdefault('sync_session_last_ts', {})[str(self.database_row_id)] = _time.time()
        logger.info(f"上传完成 {file_name} {context['sync_downloader_map'][str(self.database_row_id)] }")

        # 先触发分段回调：保存弹幕 XML 并生成 ASS 字幕（边录边传模式下视频不落盘，
        #弹幕/字幕依赖此回调生成到 save_dir）
        if file_name_callback:
            file_name_callback(self.save_path)

        # ⚠️ 这里【不】逐段上传字幕，原因（实测踩过）：
        #   ① 弹幕 ASS 是整场累计时间轴，此刻挂到当前分P 必然整体错位；
        #   ② 直播中稿件被持续追加分P、反复转码，字幕接口此时不可用，
        #      旧代码在此轮询 allow_submit 6 分钟纯属浪费（还会占住上传线程）。
        # 正确时机：全部投稿完成后由 upload() -> _finalize_subtitles 按分P切片统一上传。

    async def upos_stream(self, stream_queue, file_name, total_size, ret):
        # print("--------------, ", file_name)
        chunk_size = ret['chunk_size']
        auth = ret["auth"]
        endpoint = ret["endpoint"]
        biz_id = ret["biz_id"]
        upos_uri = ret["upos_uri"]
        url = f"https:{endpoint}/{upos_uri.replace('upos://', '')}"  # 视频上传路径
        headers = {
            "X-Upos-Auth": auth
        }
        # 向上传地址申请上传，得到上传id等信息
        # 2026-12-27: ?uploads 可能 400(如 ugcfxever 桶/风控), .json() 后取
        # ["upload_id"] 的 KeyError 曾致 daemon 上传线程静默死亡(12-24~12-27 全场次 0 投稿)。
        # 显式检查并抛带上下文的错误, 由 upload_stream 顶层兜底落 ERROR 日志。
        _uploads_resp = self.__session.post(f'{url}?uploads&output=json', timeout=15,
                                            headers=headers).json()
        if "upload_id" not in _uploads_resp:
            raise RuntimeError(f"?uploads 初始化失败(upload_id 缺失): {_uploads_resp}")
        upload_id = _uploads_resp["upload_id"]
        # 开始上传
        parts = []  # 分块信息
        chunks = math.ceil(total_size / chunk_size)  # 获取分块数量

        start = time.perf_counter()

        # print("-----------")
        # print(upload_id, chunks, chunk_size, total_size)
        # 上传起始日志。字段含义（B 站 upos 分片协议）：
        #   upload_id  —— 本次上传会话 id，后续分片上传都挂在它下面
        #   chunks     —— 总分片数 = ceil(total_size / chunk_size)
        #   chunk_size —— 标准分片大小，B 站固定下发（如 10MB = 10485760 字节）
        #   total_size —— 文件总字节数；末包 = total_size - (chunks-1)*chunk_size，
        #                 必然 ≤ chunk_size，是零头、比标准分片小（正常现象）
        logger.info(
            f"{file_name} - upload_id: {upload_id}, chunks: {chunks}, chunk_size: {chunk_size}, total_size: {total_size}")
        n = 0
        st = time.perf_counter()
        max_workers = 3
        semaphore = threading.Semaphore(max_workers)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = []
            for index, chunk in enumerate(self.queue_reader_generator(stream_queue, chunk_size, total_size)):
                if not chunk:
                    break
                const_time = time.perf_counter() - st
                speed = len(chunk) * 8 / 1024 / 1024 / const_time
                logger.info(f"{file_name} - chunks-({index+1}/{chunks}) - down - speed: {speed:.2f}Mbps")
                n += len(chunk)
                params = {
                    'uploadId': upload_id,
                    'chunks': chunks,
                    'total': total_size,
                    'chunk': index,
                    'size': chunk_size,
                    'partNumber': index + 1,
                    'start': index * chunk_size,
                    'end': index * chunk_size + chunk_size
                }
                params_clone = params.copy()
                semaphore.acquire()
                future = executor.submit(self.upload_chunk_thread,
                                         url, chunk, params_clone, headers, file_name)
                future.add_done_callback(lambda x: semaphore.release())
                futures.append(future)
                st = time.perf_counter()

                for f in list(futures):
                    if f.done():
                        futures.remove(f)

                # 等待所有分片上传完成，并按顺序收集结果
            for future in concurrent.futures.as_completed(futures):
                pass

            results = [{
                "partNumber": i + 1,
                "eTag": "etag"
            } for i in range(chunks)]
            parts.extend(results)

        if n == 0:
            # 无有效分片（空流/尾巴碎片被过滤）。必须打「上传完成」格式的日志：
            # 前端 parseUploads 以「uploaded >> / 上传完成」为清除信号，
            # 缺这行会导致 UI 顶栏永久显示「↑ 上传中: xxx 0」。
            logger.info(f"上传完成 {file_name} （无有效分片，跳过投稿）")
            return None
        # 上传统计日志。字段含义：
        #   total_size —— 文件总字节数（应上传的量）
        #   n          —— 实际累计写入的字节 = Σ各分片长度（n += len(chunk)），
        #                 正常应 ≈ total_size；末包补零对齐后 n 可能略大于有效内容
        logger.info(f"{file_name} - total_size: {total_size}, n: {n}")
        cost = time.perf_counter() - start
        p = {
            'name': file_name,
            'uploadId': upload_id,
            'biz_id': biz_id,
            'output': 'json',
            'profile': 'ugcupos/bup'
        }
        attempt = 1
        while attempt <= 3:  # 一旦放弃就会丢失前面所有的进度，多试几次吧
            try:
                r = self.__session.post(url, params=p, json={"parts": parts}, headers=headers, timeout=15).json()
                if r.get('OK') == 1:
                    logger.info(f'{file_name} uploaded >> {total_size / 1000 / 1000 / cost:.2f}MB/s. {r}')
                    # size 一并返回：调用方用它判断是否属于无效尾巴分段
                    return {"title": splitext(file_name)[0], "filename": splitext(basename(upos_uri))[0],
                            "desc": "", "size": n}
                raise IOError(r)
            except IOError:
                logger.info(f"请求合并分片 {file_name} 时出现问题，尝试重连，次数：" + str(attempt))
                attempt += 1
                time.sleep(10)
        pass

    def upload_chunk_thread(self, url, chunk, params_clone, headers, file_name, max_retries=3, backoff_factor=1):
        st = time.perf_counter()
        retries = 0
        while retries < max_retries:
            try:
                r = requests.put(url=url, params=params_clone, data=chunk, headers=headers)

                # 如果上传成功，退出重试循环
                if r.status_code == 200:
                    const_time = time.perf_counter() - st
                    speed = len(chunk) * 8 / 1024 / 1024 / const_time
                    logger.info(
                        f"{file_name} - chunks-{params_clone['chunk'] +1 } - up status: {r.status_code} - speed: {speed:.2f}Mbps"
                    )
                    return {
                        "partNumber": params_clone['chunk'] + 1,
                        "eTag": "etag"
                    }

                # 如果上传失败，但未达到最大重试次数，等待一段时间后重试
                else:
                    retries += 1
                    logger.warning(
                        f"{file_name} - chunks-{params_clone['chunk']} - up failed: {r.status_code}. Retrying {retries}/{max_retries}")

                    # 计算退避时间，逐步增加重试间隔
                    backoff_time = backoff_factor ** retries
                    time.sleep(backoff_time)

            except Exception as e:
                retries += 1
                logger.error(f"upload_chunk_thread err {str(e)}. Retrying {retries}/{max_retries}")

                # 计算退避时间，逐步增加重试间隔
                backoff_time = backoff_factor ** retries
                time.sleep(backoff_time)

        # 如果重试了所有次数仍然失败，记录错误
        logger.error(f"{file_name} - chunks-{params_clone['chunk']} - Upload failed after {max_retries} attempts.")
        return None

    def queue_reader_generator(self, simple_queue: queue.SimpleQueue, chunk_size: int, max_size: int):
        """
        从 simple_queue 中读取数据并按 chunk_size 大小分块产出 (yield)
        当队列中获取到 None 或者数据总量达到 max_size 后，就用 0x00 补齐到 chunk_size

        :param simple_queue: queue.SimpleQueue 实例，数据流会以多个分包 (bytes) 入队，最后以 None 表示结束
        :param chunk_size: 消费者每次想要获取的数据块大小
        :param max_size: 需要最终补齐的总大小（单位：字节），必须是 chunk_size 的整数倍
        :return: 生成器，按 chunk_size 大小分批次产出数据
        """
        if max_size % chunk_size != 0:
            raise ValueError("max_size must be a multiple of chunk_size")

        total_chunks = max_size // chunk_size
        chunks_yielded = 0
        current_buffer = bytearray()
        save_file = None
        if self.save_dir:
            save_file = open(self.save_path, "wb")

        while chunks_yielded < total_chunks:
            try:
                data = simple_queue.get(timeout=10)
            except queue.Empty:
                break

            if data is None:
                # 数据流结束，用0x00填充剩余的块
                remaining_chunks = total_chunks - chunks_yielded
                if remaining_chunks == total_chunks:
                    # 一个完整 chunk 都没凑齐（如下播瞬间的 <10MB 尾巴碎片）。
                    # 丢弃是正确行为：避免上传 83% 是 0x00 填充的垃圾分P。
                    # 但必须打日志——否则前端 parseUploads 的「开始上传」条目
                    # 永远等不到「上传完成/uploaded >>」清除信号，顶栏永久卡显。
                    logger.info(
                        f"{file_name} 实际数据不足一个分片"
                        f"（缓冲 {len(current_buffer)} 字节 < chunk_size {chunk_size}），"
                        f"判定为无效尾巴分段，跳过上传")
                    break
                if len(current_buffer) > 0:
                    # 处理当前缓冲区中的最后一块数据。
                    # 分片上传按固定 chunk_size（如 10MB=10485760 字节）切片，
                    # 但文件总大小一般不是 chunk_size 的整数倍 —— 最后一包是
                    # 「总大小 − 前面所有整片」剩下的零头，必然小于一个整片。
                    # B 站 upos 分片协议要求每片等长，故用 0x00 把末包补齐到
                    # chunk_size 再上传；播放/转码按 total_size 截断，尾部填充
                    # 的 0x00 不会进入有效内容，属正常现象、非数据错误。
                    padding_size = chunk_size - len(current_buffer)
                    if padding_size > 0:
                        current_buffer += b'\x00' * padding_size
                        # 末包是文件零头，补 0x00 对齐到 chunk_size；播放按 total_size 截断
                        logger.info(f"末包补零 {padding_size} 字节（约 {padding_size / 1024 / 1024:.1f}MB）")
                    yield bytes(current_buffer)
                    chunks_yielded += 1
                    remaining_chunks -= 1
                break
                logger.info(f"还差 {remaining_chunks} 个完整包")

                # 输出剩余的全0块
                for _ in range(remaining_chunks):
                    yield b'\x00' * chunk_size
                    chunks_yielded += 1
                break

            save_file and save_file.write(data)

            # 将新数据添加到缓冲区
            current_buffer.extend(data)

            # 输出完整的块
            while len(current_buffer) >= chunk_size and chunks_yielded < total_chunks:
                yield bytes(current_buffer[:chunk_size])
                current_buffer = current_buffer[chunk_size:]
                chunks_yielded += 1

        # print("本段分p完成")
        save_file and save_file.close()
        yield None

    def submit(self, submit_api=None, edit=False, videos=None):

        # 不能提交 extra_fields 字段，提前处理
        post_data = asdict(videos)
        if post_data.get('extra_fields'):
            for key, value in json.loads(post_data.pop('extra_fields')).items():
                post_data.setdefault(key, value)

        self.__session.get('https://member.bilibili.com/x/geetest/pre/add', timeout=5)

        if submit_api is None:
            total_info = self.myinfo()
            if total_info.get('data') is None:
                logger.error(total_info)
            total_info = total_info.get('data')
            if total_info['level'] > 3 and total_info['follower'] > 1000:
                user_weight = 2
            else:
                user_weight = 1
            logger.info(f'推测的用户权重: {user_weight}')
            # submit_api = 'web' if user_weight == 2 else 'client'
            # web 目前（2025-01-26）全量分p功能
            submit_api = 'web'
        ret = None
        if submit_api == 'web':
            ret = self.submit_web(post_data, edit=edit)
            if ret["code"] == 21138:
                time.sleep(5)
                logger.info(f'改用客户端接口提交{ret}')
                submit_api = 'client'
        if submit_api == 'client':
            ret = self.submit_client(post_data, edit=edit)
        if not ret:
            raise Exception(f'不存在的选项：{submit_api}')
        if ret["code"] == 0:
            return ret
        else:
            err_msg = ret.get('message', '未知错误')
            err_code = ret['code']
            # 常见错误码建议
            err_tips = {
                -1160: '投稿过于频繁，请24小时后重试',
                -101: '账号未登录或登录已过期',
                -102: '账号未实名认证',
            }
            tip = err_tips.get(err_code, '')
            tip_suffix = f' → 建议: {tip}' if tip else ''
            logger.error(f'投稿失败 [{err_code}]: {err_msg}{tip_suffix}')
            return ret

    def submit_web(self, post_data, edit=False):
        logger.info('使用网页端api提交')
        if not self.__bili_jct:
            raise RuntimeError("bili_jct is required!")
        api = 'https://member.bilibili.com/x/vu/web/add?csrf=' + self.__bili_jct
        if edit:
            api = 'https://member.bilibili.com/x/vu/web/edit?csrf=' + self.__bili_jct
        return self.__session.post(api, timeout=5,
                                   json=post_data).json()

    def submit_client(self, post_data, edit=False):
        logger.info('使用客户端api端提交')
        if not self.access_token:
            if self.account is None:
                raise RuntimeError("Access token is required, but account and access_token does not exist!")
            self.login_by_password(**self.account)
            self.store()
        api = 'http://member.bilibili.com/x/vu/client/add?access_key=' + self.access_token
        if edit:
            api = 'http://member.bilibili.com/x/vu/client/edit?access_key=' + self.access_token
        logger.debug(f"client api submit: {post_data}")
        while True:
            ret = self.__session.post(api, timeout=5, json=post_data).json()
            if ret['code'] == -101:
                logger.info(f'刷新token{ret}')
                if self.account is None:
                    raise RuntimeError("Account info is required for token refresh!")
                self.login_by_password(**self.account)
                self.store()
                continue
            return ret

    # ------------------------------------------------------------------ 字幕

    def _ass_to_bcc(self, ass_path: str, offset: float = 0.0, duration: float = None):
        """ASS -> B站字幕接口要求的 BCC 结构。

        BCC 由 B站字幕保存接口 x/v2/dm/subtitle/draft/save 直接消费
        （2026-10-27 在真实稿件 BV1MUno6bEup 上端到端验证通过：2023 条弹幕
        成功挂载到稿件分P）。body 每项 {from, to, location, content}，单位秒。

        offset/duration 用于把整场累计的弹幕切成各分P 片段：只保留
        [offset, offset+duration) 区间，并把时间轴平移到 0 起点。
        duration=None 表示一直取到结尾（用于最后一个分P）。
        """
        def to_sec(t):
            try:
                h, m, s = t.strip().split(':')
                return int(h) * 3600 + int(m) * 60 + float(s)
            except Exception:
                return None

        body = []
        # 安全边界：弹幕条目自身有停留时长（实测 4s），切片末尾会溢出到分P外；
        # B站会判 79014「字幕时间点超过视频时间长度」，故留 1s 余量。
        hard_end = None if duration is None else max(duration - 1.0, 0.0)
        end_limit = None if hard_end is None else offset + hard_end
        with open(ass_path, encoding='utf-8', errors='replace') as f:
            for line in f:
                if not line.startswith('Dialogue'):
                    continue
                cols = line.rstrip('\n').split(',', 9)
                if len(cols) < 10:
                    continue
                start, end = to_sec(cols[1]), to_sec(cols[2])
                if start is None or end is None:
                    continue
                if start < offset or (end_limit is not None and start >= end_limit):
                    continue
                text = re.sub(r'\{[^}]*\}', '', cols[9])
                text = text.replace('\\N', '\n').replace('\\n', '\n').strip()
                if not text:
                    continue
                to = min(end - offset, hard_end) if hard_end is not None else end - offset
                body.append({'from': round(start - offset, 3), 'to': round(to, 3),
                             'location': 2, 'content': text})
        return {'font_size': 0.4, 'font_color': '#FFFFFF', 'background_alpha': 0.5,
                'background_color': '#9C27B0', 'Stroke': 'none', 'body': body}

    def _get_aid_info(self, aid, max_wait=180):
        """取稿件 bvid 与分P 列表 [(cid, 时长秒, 分P标题)]。

        刚投稿时新分P 的时长还是 0（未转码），必须等到拿到时长才能切片，否则
        字幕整体错位。最多等 max_wait 秒。
        """
        deadline = time.time() + max_wait
        last_err = '未知'
        logger.info(f'[aid-info] 开始轮询稿件分P aid={aid} max_wait={max_wait}s')
        while True:
            try:
                r = self.__session.get('https://api.bilibili.com/x/web-interface/view',
                                       params={'aid': aid}, timeout=15).json()
                if r.get('code') == 0:
                    d = r.get('data') or {}
                    pages = [(p['cid'], p.get('duration') or 0, p.get('part') or '')
                             for p in (d.get('pages') or [])]
                    total = sum(p[1] for p in pages)
                    if d.get('bvid') and pages and total > 0:
                        return d['bvid'], pages
                    last_err = f'分P时长未就绪(pages={len(pages)}, 总时长={total}s)'
                else:
                    last_err = f"code={r.get('code')} {r.get('message')}"
            except Exception as e:
                last_err = repr(e)[:120]
            if time.time() >= deadline:
                logger.warning(f'获取稿件分P信息超时（{max_wait}s），放弃本次字幕上传 '
                               f'(aid={aid})；最后状态: {last_err}')
                return None, []
            logger.info(f'稿件分P信息未就绪（{last_err}），20s 后重试')
            time.sleep(20)

    def _save_subtitle_bcc(self, bvid, cid, bcc, tag='', lan='zh'):
        """把 BCC 字幕保存（=发布）到稿件指定分P。

        ⭐ 实测要点（2026-10-27 真机验证，勿改回旧写法）：
          - 端点 x/v2/dm/subtitle/draft/save（POST urlencoded），data 直接放 BCC
            JSON：**不需要**先 x/upload/web/image 传文件，也不需要 preSave；
          - lan 必须是短码（zh / en / ja…，官方表
            i0.hdslb.com/bfs/subtitle/subtitle_lan.json），
            zh-CN / zh-Hans 会被判 79011「不合法的语言」；
          - 必须带 bvid + oid(cid) + type=1 + submit=true + sign=false；
          - 上传 .ass 走老接口会被判 79008「字幕不合法」，故统一转 BCC；
          - allow_submit=False **不影响**本接口生效（旧代码据此跳过上传是错的，
            导致字幕 100% 不上传）。
        """
        if not self.__bili_jct:
            logger.warning('无法上传字幕: bili_jct 缺失')
            return False
        if not (bcc or {}).get('body'):
            logger.info(f'字幕片段为空，跳过: {tag}')
            return False
        try:
            payload = {
                'lan': lan, 'submit': 'true', 'csrf': self.__bili_jct,
                'sign': 'false', 'bvid': bvid, 'type': '1', 'oid': str(cid),
                'data': json.dumps(bcc, ensure_ascii=False),
            }
            r = self.__session.post(
                'https://api.bilibili.com/x/v2/dm/subtitle/draft/save',
                data=payload,
                headers={
                    'origin': 'https://account.bilibili.com',
                    'referer': f'https://account.bilibili.com/subtitle/edit/#/editor'
                               f'?bvid={bvid}&cid={cid}',
                },
                timeout=60)
            body = r.json()
            if body.get('code') == 0:
                logger.info(f'字幕上传成功: {tag}（{len(bcc["body"])} 条, '
                            f'cid={cid}, lan={lan}）')
                return True
            logger.warning(f'字幕保存失败 [{body.get("code")}]: '
                           f'{body.get("message")} ({tag}, cid={cid})')
        except Exception as e:
            logger.warning(f'字幕保存异常 ({tag}, cid={cid}): {e}')
        return False

    def _finalize_subtitles(self, aid, ass_file=None):
        """录制结束后统一上传弹幕字幕（边录边传专用）。

        ⭐ 边录边传（sync）模式下弹幕 ASS 是**整场累计**时间轴——实测同场次
        _5/_6/_7/_8.ass 每条都从 0:00:03 覆盖到 3:26:12。整份挂到任一分P 都会
        整体错位，必须按各分P真实时长切片后逐 P 上传。
        """
        if not ass_file:
            ass_file = resolve_ass_file(self.save_path, self.save_dir)
        if not ass_file or not os.path.exists(ass_file):
            logger.warning(f'未找到 ASS 字幕文件，跳过字幕上传: {ass_file}')
            return
        logger.info(f'[finalize-sub] 开始获取稿件分P信息 aid={aid} ass={ass_file}')
        bvid, pages = self._get_aid_info(aid)
        logger.info(f'[finalize-sub] _get_aid_info 返回 bvid={bvid} pages={len(pages or [])}')
        if not bvid or not pages:
            logger.info('[finalize-sub] 无 bvid/pages，跳过字幕切片上传')
            return
        # 每个分P 都按 B站返回的真实时长切片（含最后一个）：
        # 弹幕 ASS 常比视频总时长更长（直播结束后仍在录），不截断会被判 79014。
        offset = 0.0
        for idx, (cid, dur, title) in enumerate(pages, 1):
            bcc = self._ass_to_bcc(ass_file, offset=offset, duration=dur)
            self._save_subtitle_bcc(bvid, cid, bcc, tag=f'P{idx} {title}')
            offset += dur

    def cover_up(self, img: str):
        """
        :param img: img path or stream
        :return: img URL
        """
        from PIL import Image
        from io import BytesIO

        with Image.open(img) as im:
            # 宽和高,需要16：10
            xsize, ysize = im.size
            if xsize / ysize > 1.6:
                delta = xsize - ysize * 1.6
                region = im.crop((delta / 2, 0, xsize - delta / 2, ysize))
            else:
                delta = ysize - xsize * 10 / 16
                region = im.crop((0, delta / 2, xsize, ysize - delta / 2))
            buffered = BytesIO()
            region.save(buffered, format=im.format)
        r = self.__session.post(
            url='https://member.bilibili.com/x/vu/web/cover/up',
            data={
                'cover': b'data:image/jpeg;base64,' + (base64.b64encode(buffered.getvalue())),
                'csrf': self.__bili_jct
            }, timeout=30
        )
        buffered.close()
        res = r.json()
        if res.get('data') is None:
            raise Exception(res)
        return res['data']['url']

    def get_tags(self, upvideo, typeid="", desc="", cover="", groupid=1, vfea=""):
        """
        上传视频后获得推荐标签
        :param vfea:
        :param groupid:
        :param typeid:
        :param desc:
        :param cover:
        :param upvideo:
        :return: 返回官方推荐的tag
        """
        url = f'https://member.bilibili.com/x/web/archive/tags?'
        f'typeid={typeid}&title={quote(upvideo["title"])}&filename=filename&desc={desc}&cover={cover}'
        f'&groupid={groupid}&vfea={vfea}'
        return self.__session.get(url=url, timeout=5).json()

    def __enter__(self):
        return self

    def __exit__(self, e_t, e_v, t_b):
        self.close()

    def close(self):
        """Closes all adapters and as such the session"""
        self.__session.close()


@dataclass
class Data:
    """
    cover: 封面图片，可由recovers方法得到视频的帧截图
    """
    copyright: int = 2
    source: str = ''
    tid: int = 21
    cover: str = ''
    title: str = ''
    desc_format_id: int = 0
    desc: str = ''
    desc_v2: list = field(default_factory=list)
    dynamic: str = ''
    subtitle: dict = field(init=False)
    tag: Union[list, str] = ''
    videos: list = field(default_factory=list)
    dtime: Any = None
    open_subtitle: InitVar[bool] = False
    dolby: int = 0
    hires: int = 0
    no_reprint: int = 0
    is_only_self: int = 0
    charging_pay: int = 0
    extra_fields: str = ""

    aid: int = None
    # interactive: int = 0
    # no_reprint: int 1
    # charging_pay: int 1

    def __post_init__(self, open_subtitle):
        self.subtitle = {"open": int(open_subtitle), "lan": ""}
        if self.dtime and self.dtime - int(time.time()) <= 14400:
            self.dtime = None
        if isinstance(self.tag, list):
            self.tag = ','.join(self.tag)

    def delay_time(self, dtime: int):
        """设置延时发布时间，距离提交大于2小时，格式为10位时间戳"""
        if dtime - int(time.time()) > 7200:
            self.dtime = dtime

    def set_tag(self, tag: list):
        """设置标签，tag为数组"""
        self.tag = ','.join(tag)

    def append(self, video):
        self.videos.append(video)
