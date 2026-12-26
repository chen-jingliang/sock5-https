#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
从 proxy-socks5.com/proxy_list 的服务端渲染表格抓取代理列表，写入 proxy.txt。

为什么旧脚本抓不到：
  旧脚本请求 https://tomcat1235.nyc.mn/proxy_list。
  那个地址会重定向到 https://proxy-socks5.com/（首页），
  首页没有代理表格，所以旧脚本永远返回空列表，却不报错。

正确的数据源（2026-12-26 实测）：
  直接请求 https://proxy-socks5.com/proxy_list，就能拿到一张服务端渲染的
  <table>，共 31 行（表头 + 30 条）。列依次是：类型 | IP | 端口 | 地理信息
  例如：
    socks5 | 148.224.X.84 | 1080 | [家宽][原生IP] 墨西哥 墨西哥城 墨西哥城 入库:12-26 17:08
    socks5 | 47.252.47.39  | 1080 | [机房] 美国 弗吉尼亚州 阿什本 — 阿里云 入库:12-26 16:17

  关于 IP 带 X —— 这是正确的，不是错误（用户 2026-12-26 纠正）：
    - 家宽（住宅）代理：IP 第三段一律是 X，例如 148.224.X.84、103.192.X.178，
      网站就是这么显示的，原样写入，不要丢掉，也不要自己猜第三段是什么。
    - 机房 / 非家宽代理：IP 一律完整、四段数字，例如 47.252.47.39。
  所以本脚本按标签区分，不是一刀切：
    家宽标签 + 第三段 X = 正确，原样写入；
    机房标签 + 完整 IP = 正确，原样写入；
    机房标签 + 第三段 X = 数据被遮住了，是错的，绝不写入。

  关键：登录才会显示完整的机房 IP（2026-12-26 实测）
    - 不登录直接抓：30 条全部是 X，包括机房那 18 条，例如 47.252.X.39。
    - 登录后在浏览器里看：机房 18 条全部完整，例如 47.252.47.39，
      家宽 12 条仍然是 X，例如 148.224.X.84。
    所以 GitHub Actions 里必须设置有效的 PROXY_SITE_COOKIE（登录后的 Cookie，
    已在工作流里以 secrets.PROXY_SITE_COOKIE 传入），脚本才会拿到完整的机房 IP。
    如果机房条目还是 X，说明 Cookie 没设、过期或无效，脚本会直接报错退出，
    不写 proxy.txt，不把遮住的机房 IP 当成正确数据发出去。

  限制（实测）：
    - 普通用户（包括已登录的普通账号）只能看到前 30 条，全站共 4336 条，
      但 /download_proxies 返回 {"error":"仅会员可下载全部代理"}，
      所以普通账号能正确拿到的就是这 30 条。
    - 不要去翻 /proxy_list?page=2，实测第 2 页还是同样的 30 条，会重复。
"""

import os
import re
import sys
from datetime import datetime

import requests
from bs4 import BeautifulSoup

LIST_URL = "https://proxy-socks5.com/proxy_list"
OUTPUT_FILE = "proxy.txt"

FULL_IP_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
# 家宽 IP：第三段是 X，例如 148.224.X.84
RESIDENTIAL_IP_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.X\.(\d{1,3})$")
PORT_RE = re.compile(r"^\d{1,5}$")
TIME_RE = re.compile(r"入库[:：]\s*(\d{1,2}-\d{1,2}\s+\d{1,2}:\d{1,2})")


def build_headers():
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    cookie = os.environ.get("PROXY_SITE_COOKIE", "").strip()
    if cookie:
        if cookie.lower().startswith("cookie:"):
            cookie = cookie[len("cookie:"):].strip()
        headers["Cookie"] = cookie
        print("已使用 PROXY_SITE_COOKIE 发起请求")
    else:
        print("未设置 PROXY_SITE_COOKIE：不登录也能抓到表格，但机房 IP 会是 X，脚本会因此报错")
    return headers


def is_valid_ip(ip):
    """完整 IPv4，或第三段为 X 的家宽 IP。其它一律不接受。"""
    if FULL_IP_RE.match(ip):
        parts = [int(p) for p in ip.split(".")]
        return all(0 <= p <= 255 for p in parts)
    m = RESIDENTIAL_IP_RE.match(ip)
    if m:
        return all(0 <= int(p) <= 255 for p in m.groups())
    return False


def parse_ip_cell(text):
    """
    IP 列的文本形如 'socks5 148.224.X.84 :1080' 或 '47.252.47.39 :1080'，
    里面可能混着协议和端口。只提取其中的 IP 部分。
    """
    for token in re.split(r"\s+", text.strip()):
        token = token.strip(":")
        if is_valid_ip(token):
            return token
    return ""


def parse_geo_cell(text):
    """
    地理信息列形如：
      '[家宽] [原生IP] 墨西哥 墨西哥城 墨西哥城 入库:12-26 17:08 复制 已复制'
      '[机房] 美国 弗吉尼亚州 阿什本 — 阿里云 入库:12-26 16:17 复制 已复制'
    返回 (标签列表, 位置, 入库时间)，例如
      (['家宽', '原生IP'], '墨西哥 墨西哥城 墨西哥城', '12-26 17:08')
    """
    clean = " ".join(text.split())
    time_m = TIME_RE.search(clean)
    stored_at = time_m.group(1) if time_m else ""
    tags = re.findall(r"\[([^\]]+)\]", clean)
    # 去掉标签、入库时间、复制按钮文字，剩下的就是位置
    rest = re.sub(r"\[[^\]]+\]", " ", clean)
    rest = TIME_RE.sub(" ", rest)
    # 先去掉 "已复制"，再去掉 "复制"，否则会剩下一个 "已"
    rest = rest.replace("已复制", " ").replace("复制", " ")
    location = " ".join(rest.split())
    return tags, location, stored_at


def fetch_proxies():
    print(f"正在请求列表页: {LIST_URL}")
    try:
        resp = requests.get(LIST_URL, headers=build_headers(), timeout=30)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"网络请求错误: {e}", file=sys.stderr)
        sys.exit(1)

    soup = BeautifulSoup(resp.text, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        print("列表页里没有找到 <table>，页面结构可能变了", file=sys.stderr)
        sys.exit(1)

    table = tables[0]
    rows = table.find_all("tr")
    print(f"表格共 {len(rows)} 行（含表头）")

    proxies = []
    residential = 0
    datacenter = 0
    masked_datacenter = 0
    skipped = 0

    for row in rows[1:]:  # 跳过表头：类型 | IP | 端口 | 地理信息
        cells = row.find_all(["td", "th"])
        if len(cells) < 4:
            skipped += 1
            continue
        protocol = cells[0].get_text(" ", strip=True).strip().lower()
        ip = parse_ip_cell(cells[1].get_text(" ", strip=True))
        port = cells[2].get_text(" ", strip=True).strip()
        tags, location, stored_at = parse_geo_cell(cells[3].get_text(" ", strip=True))

        if protocol not in ("http", "https", "socks5", "socks4"):
            skipped += 1
            continue
        if not is_valid_ip(ip):
            skipped += 1
            continue
        if not PORT_RE.match(port) or not (1 <= int(port) <= 65535):
            skipped += 1
            continue

        # 按标签区分，绝不自己补数字：
        # 家宽 + 第三段 X = 正确，原样写入；
        # 机房 + 完整 IP = 正确，原样写入；
        # 机房 + 第三段 X = 被遮住了（没登录 / Cookie 无效），绝不写入
        is_residential = "家宽" in tags
        is_datacenter = "机房" in tags
        if "X" in ip:
            if is_residential:
                residential += 1
            elif is_datacenter:
                masked_datacenter += 1
                continue
            else:
                skipped += 1
                continue
        else:
            datacenter += 1

        # 输出格式与上游原有 proxy.txt 完全一致，列要对齐：
        #   代理地址左对齐占 33 列，入库时间从第 34 列开始，
        #   入库时间后面用一个制表符，再写标签和位置。
        #   例如（33 列 + 入库时间 + 制表符）：
        #   socks5://103.192.X.178:1080    入库时间：12-26 16:48\t[家宽] [原生IP] 孟加拉国 达卡专区 达卡
        #   socks5://47.252.47.39:1080       入库时间：12-26 16:17\t[机房] 美国 弗吉尼亚州 阿什本 — 阿里云
        # 千万不要用单个空格连接，那样入库时间那一列会对不齐，看起来很乱。
        proxy_addr = f"{protocol}://{ip}:{port}"
        tag_text = " ".join(f"[{tag}]" for tag in tags)
        tail = " ".join(part for part in (tag_text, location) if part)
        if stored_at:
            line = f"{proxy_addr:<33}入库时间：{stored_at}\t{tail}"
        else:
            line = f"{proxy_addr:<33}\t{tail}"
        proxies.append(line.rstrip())

    print(f"解析到可用代理: {len(proxies)} 条（家宽带 X: {residential} 条，机房完整 IP: {datacenter} 条）")
    print(f"机房 IP 被遮住（X）: {masked_datacenter} 条")
    print(f"跳过（协议/IP/端口不符合）: {skipped} 条")
    if masked_datacenter:
        print(
            f"错误：有 {masked_datacenter} 条机房代理的 IP 还是 X，"
            "说明这次请求没有登录成功，机房的完整 IP 没有显示出来。\n"
            "家宽带 X 是正常的，但机房带 X 不是正确数据，不能写入 proxy.txt。\n"
            "请检查 GitHub Secrets 里的 PROXY_SITE_COOKIE 是不是登录后"
            "的有效 Cookie、是不是过期了，然后重新跑一次。",
            file=sys.stderr,
        )
        sys.exit(1)
    return proxies


def save_to_file(proxies, filename=OUTPUT_FILE):
    # 文件头时间用北京时间（UTC+8），和上游原有格式一致。
    # GitHub Actions 的机器是 UTC 时间，直接用 datetime.now() 会比北京时间慢 8 小时。
    from datetime import timezone, timedelta

    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    with open(filename, "w", encoding="utf-8") as f:
        f.write(f"# 代理列表更新时间: {now}\n")
        f.write(f"# 总计: {len(proxies)} 个代理\n")
        f.write("# 实时抓取于免费公共代理池: https://proxy-socks5.com\n")
        f.write("# 最好用的代理资源\n\n")
        for proxy in proxies:
            f.write(f"{proxy}\n")
    print(f"代理列表已保存到 {filename}，共 {len(proxies)} 条")


def main():
    proxies = fetch_proxies()
    if not proxies:
        print(
            "错误：一条可用的代理都没有，不写入 proxy.txt。\n"
            "请检查列表页 https://proxy-socks5.com/proxy_list 的表格结构是否变了。",
            file=sys.stderr,
        )
        sys.exit(1)
    save_to_file(proxies)
    print("代理列表抓取完成！")


if __name__ == "__main__":
    main()
