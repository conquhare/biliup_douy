# -*- coding: utf-8 -*-
"""实时查询 B 站账号权重（等级/粉丝数 → weight 1/2）。

用法:
    python _check_weight.py            # 查权重
    python _check_weight.py --full     # 顺带打印账号概况(等级/粉丝/硬币/大会员)

判据与 biliup 一致: level > 3 且 follower > 1000 => weight 2 (高权重)，
否则 weight 1 (低权重，投稿限流更严)。
cookies.json 取运行目录 E:/biliup_live_rec/biliup_run/cookies.json。
"""
import json
import os
import ssl
import sys
import urllib.request

RUN_DIR = r"E:\biliup_live_rec\biliup_run"
INFO_URL = "https://api.bilibili.com/x/space/myinfo?jsonp=jsonp"

ctx = ssl._create_unverified_context()


def load_cookie_header():
    path = os.path.join(RUN_DIR, "cookies.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    # cookies.json 结构兼容: {cookie_info:{cookies:[...]}} / {cookies:[...]} / 扁平 kv
    if isinstance(data, dict):
        cookies = (data.get("cookie_info") or {}).get("cookies") or data.get("cookies") or []
        if not cookies and "SESSDATA" in data:
            cookies = [data]
    elif isinstance(data, list):
        cookies = data
    else:
        raise SystemExit(f"无法识别的 cookies.json 结构: {list(data) if isinstance(data, dict) else type(data)}")
    pairs = []
    for c in cookies:
        if isinstance(c, dict) and c.get("name") and "value" in c:
            pairs.append(f"{c['name']}={c['value']}")
        elif isinstance(c, dict) and "SESSDATA" in c:
            pairs.append(f"SESSDATA={c['SESSDATA']}")
            if c.get("bili_jct"):
                pairs.append(f"bili_jct={c['bili_jct']}")
            if c.get("DedeUserID"):
                pairs.append(f"DedeUserID={c['DedeUserID']}")
    if not pairs:
        raise SystemExit("cookies.json 中未找到 SESSDATA")
    return "; ".join(pairs)


def main():
    header = load_cookie_header()
    req = urllib.request.Request(INFO_URL, headers={
        "Cookie": header,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://space.bilibili.com/",
    })
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        body = r.read().decode("utf-8")
    ret = json.loads(body)
    if ret.get("code") != 0:
        print(f"接口返回异常: code={ret.get('code')} message={ret.get('message')}")
        sys.exit(1)
    d = ret["data"]
    level = d.get("level", 0)
    follower = d.get("follower", 0)
    weight = 2 if (level > 3 and follower > 1000) else 1
    print(f"等级 level = {level}")
    print(f"粉丝数 follower = {follower}")
    print(f"用户权重 weight = {weight}  ({'高权重: web端不限制分P' if weight == 2 else '低权重: 投稿限流更严(601窗口更敏感)'})")
    if "--full" in sys.argv:
        print("--- 账号概况 ---")
        print(f"硬币: {d.get('coins')}")
        print(f"关注数: {d.get('following')}")
        vip = d.get("vipStatus") or d.get("vip", {}).get("status")
        print(f"大会员: {'是' if vip else '否'}")
        print(f"投稿通过数: 见创作中心")


if __name__ == "__main__":
    main()
