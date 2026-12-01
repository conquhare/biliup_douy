# 弹幕客户端基类实现
# 提供统一的弹幕录制、保存接口

import asyncio
import json
import logging
import os
import time
from abc import ABC, abstractmethod
from datetime import datetime
from typing import List, Dict, Any, Optional
import xml.etree.ElementTree as ET
from xml.dom import minidom

logger = logging.getLogger('biliup')


class BaseDanmakuClient(ABC):
    """弹幕客户端基类"""

    def __init__(self, url: str, filename: str, context: dict = None):
        self.url = url
        self.filename = filename
        self.context = context
        self.danmaku_list: List[Dict[str, Any]] = []
        self.start_time = time.time()
        self._running = False
        self._task: Optional[asyncio.Task] = None
        # WebSocket 握手请求头，由 get_ws_info() 填充。
        # 抖音/B站等平台要求携带 Cookie 才会同意协议升级（101），
        # 缺失时服务端返回 200，websockets 抛 InvalidStatus。
        self.ws_headers: Optional[Dict[str, str]] = None
        # 显式代理（websockets 不读系统代理环境变量，需单独指定）
        self.proxy: Optional[str] = None

    @abstractmethod
    async def get_ws_info(self, url: str, context: dict) -> tuple:
        """获取 WebSocket 连接信息"""
        pass

    @abstractmethod
    def decode_msg(self, data: bytes) -> tuple:
        """解码弹幕消息"""
        pass

    async def start(self):
        """启动弹幕录制"""
        if self._running:
            return
        self._running = True
        self.start_time = time.time()
        self._task = asyncio.create_task(self._run())
        logger.info(f'弹幕录制启动: {self.url}')

    async def stop(self):
        """停止弹幕录制"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info(f'弹幕录制停止: {self.url}, 共录制 {len(self.danmaku_list)} 条弹幕')

    def save(self, filename: str):
        """保存弹幕到文件（XML格式）"""
        if not self.danmaku_list:
            logger.warning(f'没有弹幕需要保存: {filename}')
            return

        # 保存为 XML 格式（B站弹幕格式兼容）
        self._save_as_xml(filename)

        # 同时保存为 JSON 格式便于处理
        json_filename = filename.replace('.xml', '.json')
        self._save_as_json(json_filename)

        logger.info(f'弹幕已保存: {filename} ({len(self.danmaku_list)} 条)')

    def _save_as_xml(self, filename: str):
        """保存为 XML 格式（兼容 B 站弹幕格式）"""
        root = ET.Element('i')
        root.set('chatserver', 'chat.bilibili.com')
        root.set('chatid', '0')
        root.set('mission', '0')
        root.set('maxlimit', '1000')
        root.set('state', '0')
        root.set('real_name', '0')
        root.set('platform', 'biliup')

        for danmaku in self.danmaku_list:
            d = ET.SubElement(root, 'd')
            # p 属性: 时间,模式,字号,颜色,发送时间,池,用户ID,rowID
            timestamp = danmaku.get('timestamp', 0)
            content = danmaku.get('content', '')
            color = danmaku.get('color', '16777215')
            name = danmaku.get('name', '匿名')

            p_attr = f"{timestamp:.3f},1,25,{color},{int(time.time())},0,0,0"
            d.set('p', p_attr)
            d.text = content

        # 格式化 XML
        rough_string = ET.tostring(root, encoding='utf-8')
        reparsed = minidom.parseString(rough_string)
        pretty_xml = reparsed.toprettyxml(indent="  ", encoding='utf-8')

        # 写入文件
        os.makedirs(os.path.dirname(filename) if os.path.dirname(filename) else '.', exist_ok=True)
        with open(filename, 'wb') as f:
            f.write(pretty_xml)

    def _save_as_json(self, filename: str):
        """保存为 JSON 格式"""
        data = {
            'url': self.url,
            'start_time': self.start_time,
            'end_time': time.time(),
            'count': len(self.danmaku_list),
            'danmaku_list': self.danmaku_list
        }

        os.makedirs(os.path.dirname(filename) if os.path.dirname(filename) else '.', exist_ok=True)
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    async def _run(self):
        """运行弹幕录制循环（带自动重连）

        连接失效（keepalive ping timeout / 连接已断开等）时，重新
        get_ws_info + connect，而不是放弃本轮。上层 _keep_alive() 只是
        while self._running 空转等待录制结束，若 _run() 直接退出，该段
        之后的所有弹幕都会丢失（实测 2026-11-16 偷心九月天场次）。
        退出条件：stop() 置 self._running=False。
        """
        # 接收异常重试策略（连接已断开时 recv() 会立即抛异常，不能无限重试）
        self.MAX_RECV_ERRORS = 10
        self.RECV_ERROR_BACKOFF_BASE = 1.0
        self.RECV_ERROR_BACKOFF_MAX = 30.0
        # ⚠️ 连接建立失败不再"连续 N 次即永久放弃该场"。实测(2026-11-16 偷心九月天)
        # 中途网络抖动 >2.5min 就会触发旧上限把整场弹幕废掉。改为：退避封顶后**持续重试**
        # 直至录制结束(_running=False)，只有 stop() 能终止。MAX_CONNECT_ERRORS 仅作日志
        # 展示的计数口径保留，不再作为放弃阈值。
        self.MAX_CONNECT_ERRORS = 10          # 仅用于日志展示（第 N/10 次）
        self.CONNECT_ERROR_BACKOFF_MAX = 60.0  # 连接失败重试退避封顶(秒)，长退避持续重试

        import websockets

        # 代理在循环外解析一次即可（websockets 不读系统代理环境变量，需显式传 proxy）
        proxy = self.proxy
        if not proxy:
            try:
                from biliup.common.util import get_proxy_url
                proxy = get_proxy_url()
            except Exception:
                proxy = None
        if proxy:
            logger.debug(f'弹幕 WebSocket 走代理: {proxy}')

        connect_errors = 0
        while self._running:
            try:
                context = dict(self.context) if self.context else {}
                context['url'] = self.url
                ws_url, reg_datas = await self.get_ws_info(self.url, context)
                # ⚠️ 握手头必须在 get_ws_info 之后、循环内构建：self.ws_headers
                # 由 get_ws_info() 生成（含 Cookie/ttwid）。原先在循环外、get_ws_info
                # 之前构建 connect_kwargs，当时 self.ws_headers 仍为 None →
                # additional_headers 从不写入 → Cookie 头从未发出 → 抖音 417
                # "named cookie not present" 拒绝升级（根因，2026-11-23 定位）。
                connect_kwargs = {}
                ws_headers = self.ws_headers if isinstance(self.ws_headers, dict) else None
                if ws_headers:
                    connect_kwargs['additional_headers'] = ws_headers
                if proxy:
                    connect_kwargs['proxy'] = proxy
                await self._connect_once(websockets, ws_url, reg_datas, connect_kwargs)
                connect_errors = 0  # 正常结束（录制停止）则重置
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if not self._running:
                    break  # 录制已停止，不用重连
                # 诊断埋点：握手被拒(HTTP 200)时提取完整响应，定位抖音拒绝原因。
                # websockets 的 InvalidStatus 异常带 .response(status+body)。
                if connect_errors == 0:
                    resp = getattr(e, 'response', None)
                    if resp is not None:
                        body = b''
                        try:
                            body = resp.body or b''
                        except Exception:
                            pass
                        logger.error(
                            f'[danmaku-diag] 握手被拒详情: status={getattr(resp, "status_code", "?")} '
                            f'headers={dict(getattr(resp, "headers", {}) or {})} '
                            f'body={body[:500]!r}')
                    else:
                        logger.error(
                            f'[danmaku-diag] 握手异常(无 response): {type(e).__name__}: {e}')
                connect_errors += 1
                # ⚠️ 不再"连续 N 次即永久放弃该场"：退避封顶后持续重试直至录制结束。
                # 只有 stop() 置 _running=False（上方 if not self._running: break）能终止，
                # 避免中途网络抖动 >2.5min 把整场弹幕废掉（实测 2026-11-16 偷心九月天）。
                backoff = min(self.CONNECT_ERROR_BACKOFF_MAX,
                              self.RECV_ERROR_BACKOFF_BASE * (2 ** (connect_errors - 1)))
                level = logger.error if connect_errors >= self.MAX_CONNECT_ERRORS else logger.warning
                level(
                    f'弹幕连接建立失败（第 {connect_errors} 次，超过 {self.MAX_CONNECT_ERRORS} 次后'
                    f'转为 {backoff:.0f}s 长退避持续重试，不放弃本场；最后错误: {e}）')
                await asyncio.sleep(backoff)

    async def _connect_once(self, websockets, ws_url, reg_datas, connect_kwargs):
        """建立单次连接并接收，连接失效后返回以触发外层重连"""
        consecutive_errors = 0

        async with websockets.connect(ws_url, **connect_kwargs) as websocket:
            logger.info(f'弹幕 WebSocket 已连接: {ws_url}')
            # 发送注册数据
            if reg_datas:
                for data in reg_datas:
                    await websocket.send(data)

            # 启动心跳任务
            heartbeat_task = asyncio.create_task(self._heartbeat(websocket))
            try:
                while self._running:
                    try:
                        data = await asyncio.wait_for(websocket.recv(), timeout=30)
                        msgs, ack = self.decode_msg(data)

                        # 发送确认包
                        if ack:
                            await websocket.send(ack)

                        # 处理弹幕消息
                        for msg in msgs:
                            await self._process_message(msg)

                        # 成功收到消息 → 重置失败计数
                        consecutive_errors = 0

                    except asyncio.TimeoutError:
                        logger.debug('弹幕接收超时')
                        continue
                    except Exception as e:
                        # ⚠️ 连接已断开时 recv() 会立即抛异常（如 keepalive ping timeout）。
                        # 不能在这里无限重试同一连接（连接已死不可能恢复），
                        # 连续失败超阈值即 break → 返回外层 _run() 重新建立连接。
                        consecutive_errors += 1
                        if consecutive_errors >= self.MAX_RECV_ERRORS:
                            logger.warning(
                                f'弹幕连接连续 {consecutive_errors} 次异常，判定连接已失效，'
                                f'准备重连（最后错误: {e}）')
                            break
                        # 指数退避，避免疯狂重试
                        backoff = min(self.RECV_ERROR_BACKOFF_MAX,
                                      self.RECV_ERROR_BACKOFF_BASE * (2 ** (consecutive_errors - 1)))
                        logger.warning(
                            f'弹幕接收异常（第 {consecutive_errors}/{self.MAX_RECV_ERRORS} 次，'
                            f'{backoff:.1f}s 后重试）: {e}')
                        await asyncio.sleep(backoff)
            finally:
                heartbeat_task.cancel()

        # 正常走到这里说明连接关闭，返回外层循环重连（若仍在录制）

    async def _heartbeat(self, websocket):
        """发送心跳包"""
        try:
            while self._running:
                if hasattr(self, 'heartbeat') and self.heartbeat:
                    await websocket.send(self.heartbeat)
                await asyncio.sleep(getattr(self, 'heartbeatInterval', 30))
        except Exception as e:
            logger.debug(f'心跳错误: {e}')

    async def _process_message(self, msg: dict):
        """处理弹幕消息"""
        if msg.get('msg_type') == 'danmaku':
            # 添加时间戳
            msg['timestamp'] = time.time() - self.start_time
            self.danmaku_list.append(msg)

            # 调试日志
            if len(self.danmaku_list) % 100 == 0:
                logger.debug(f'已录制 {len(self.danmaku_list)} 条弹幕')


class IDanmakuClient:
    """弹幕客户端接口（用于类型注解）"""
    pass
