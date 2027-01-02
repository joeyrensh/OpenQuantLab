#!/usr/bin/env python3
"""
海外代理 IP 获取与测试工具（curl_cffi 异步版 v16 - 支持 HTTP & SOCKS5）
- 代理源：OpenProxyList + Geonode API + Proxifly（中国大陆直连可用）
- 验证：通过代理获取出口 IP → 查询地理位置（非中国即有效）
- 支持 HTTP 与 SOCKS5 双协议混用测试
- 自动平滑兼容历史 JSON 代理数据

用法：
    python3 fetch_overseas_proxies.py --target 10 --timeout 3 --workers 5
"""

import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
import time
import ipaddress
import re
from curl_cffi.requests import AsyncSession
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "overseas_proxy_sources.json"
PROXIES_TXT = SCRIPT_DIR / "overseas_proxies.txt"
PROXIES_JSON = SCRIPT_DIR / "overseas_proxies.json"
COUNTRY_CACHE = {}


def load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def load_proxy_pool():
    """平滑升级并加载历史代理池数据。

    如果历史 Key 是无协议前缀的 "IP:Port"，自动转换为 "http://IP:Port"，保证历史记忆不丢失。
    """
    if PROXIES_JSON.exists():
        with open(PROXIES_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)

        migrated_pool = {}
        for key, info in data.items():
            if not isinstance(info, dict):
                info = {}
            # 历史数据迁移：补全协议前缀
            if "://" not in key:
                new_key = f"http://{key}"
                info["protocol"] = info.get("protocol", "http")
                migrated_pool[new_key] = info
            else:
                if "protocol" not in info:
                    info["protocol"] = key.split("://")[0]
                migrated_pool[key] = info
            info.setdefault("failures", 0)
            info.setdefault("success_count", 0)
            info.setdefault("latency_ms", None)
            info.setdefault("exit_ip", None)
            info.setdefault("country", None)
            info.setdefault("source", None)
            info.setdefault("last_checked", None)
            info.setdefault("last_success", None)
            info.setdefault("verified", True)

        return migrated_pool
    return {}


def save_proxy_pool(pool):
    with open(PROXIES_JSON, "w", encoding="utf-8") as f:
        json.dump(pool, f, indent=2, ensure_ascii=False)
    valid = [
        p for p, info in pool.items()
        if info.get("failures", 0) == 0 and info.get("verified", True)
    ]
    with open(PROXIES_TXT, "w", encoding="utf-8") as f:
        f.write(f"# 海外代理 IP 池 - {datetime.now().strftime('%Y-%m-%d %H:%M')}\n")
        f.write(f"# 总数：{len(valid)}\n#\n")
        for p in valid:
            f.write(p + "\n")
    return len(valid)


def normalize_proxy_candidates(proxies):
    """校验 IPv4、协议和端口，并去除私网或保留地址。"""
    result = []
    seen = set()
    for proxy in proxies:
        if not isinstance(proxy, str):
            continue
        proxy = proxy.strip()
        match = re.fullmatch(r"(https?|socks5)://([^:/\s]+):(\d{1,5})", proxy)
        if not match:
            continue
        protocol, host, port_text = match.groups()
        port = int(port_text)
        if port < 1 or port > 65535:
            continue
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            continue
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            continue
        normalized = f"{protocol}://{host}:{port}"
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def proxy_pool_priority(pool):
    """优先复测低失败次数、成功次数高、近期成功的代理。"""
    def success_timestamp(info):
        value = info.get("last_success") or info.get("last_seen")
        if not value:
            return 0
        try:
            return time.mktime(datetime.fromisoformat(value).timetuple())
        except (TypeError, ValueError):
            return 0

    return sorted(
        pool.items(),
        key=lambda item: (
            item[1].get("failures", 0),
            -item[1].get("success_count", 0),
            -success_timestamp(item[1]),
            item[0],
        ),
    )


# ===== 代理获取函数（升级版：支持 HTTP / SOCKS5）=====


def fetch_text_source(url, source_name):
    """抓取文本格式代理源，自动提取 http/socks5 前缀；若无前缀则拆分为两者同时测试"""
    proxies = []
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        resp = requests.get(url, timeout=15, headers=headers)
        if resp.status_code == 200:
            for line in resp.text.strip().split("\n"):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue

                if line.startswith("http://") or line.startswith("socks5://"):
                    proxies.append(line)
                elif line.startswith("socks4://"):
                    continue  # 忽略 socks4
                elif ":" in line:
                    parts = line.split(":")
                    if len(parts) >= 2 and parts[-1].isdigit():
                        ip_port = f"{parts[0]}:{parts[1]}"
                        proxies.append(f"http://{ip_port}")
                        proxies.append(f"socks5://{ip_port}")
            print(f"   {source_name}: {len(proxies)} 个")
    except Exception as e:
        print(f"   ⚠️ {source_name}: {str(e)[:50]}")
    return proxies


def fetch_geonode_api(url, source_name):
    """抓取 Geonode API，支持生成带对应协议的 URL"""
    proxies = []
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            if "data" in data:
                for p in data["data"]:
                    ip = p.get("ip", "")
                    port = p.get("port", "")
                    protocols = p.get("protocols", ["http"])
                    if ip and port:
                        for proto in protocols:
                            if proto in ["http", "socks5"]:
                                proxies.append(f"{proto}://{ip}:{port}")
                print(f"   {source_name}: {len(proxies)} 个")
    except Exception as e:
        print(f"   ⚠️ {source_name}: {e}")
    return proxies


# ===== 异步验证函数（基于 curl_cffi）=====


async def fetch_exit_ip_via_proxy(proxy_url, timeout):
    """通过代理获取出口 IP；出口IP与代理IP无需相同。"""
    try:
        async with AsyncSession(impersonate="chrome120", verify=False) as session:
            resp = await session.get(
                "https://api.ip.sb/ip",
                proxies={"http": proxy_url, "https": proxy_url},
                timeout=timeout,
                headers={"User-Agent": "curl/7.68.0"},
            )
            if resp.status_code == 200:
                exit_ip = resp.text.strip()
                try:
                    ipaddress.ip_address(exit_ip)
                except ValueError:
                    return None, "invalid_exit_ip"
                if exit_ip:
                    return exit_ip, None
                return None, "empty_exit_ip"
            return None, "exit_http_status"
    except asyncio.TimeoutError:
        return None, "timeout"
    except Exception as exc:
        message = str(exc).lower()
        if "timed out" in message or "timeout" in message:
            return None, "timeout"
        return None, "protocol_error"


async def check_ip_country(ip, timeout):
    """通过 ip-api.com 查询 IP 所属国家（直连不走代理）"""
    if ip in COUNTRY_CACHE:
        return COUNTRY_CACHE[ip], None
    try:
        async with AsyncSession(impersonate="chrome120", verify=False) as session:
            resp = await session.get(f"https://api.ip.sb/geoip/{ip}", timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                country = data.get("country_code", "")
                COUNTRY_CACHE[ip] = country
                return country, None
            return None, "geo_http_status"
    except asyncio.TimeoutError:
        return None, "timeout"
    except Exception as exc:
        message = str(exc).lower()
        if "timed out" in message or "timeout" in message:
            return None, "timeout"
        return None, "geo_lookup_failed"


async def test_proxy_async(proxy_url, timeout):
    """完整测试单个代理：获取出口 IP → 检查是否为非中国 IP"""
    start = time.time()

    # 1. 通过代理获取出口 IP
    exit_ip, exit_reason = await fetch_exit_ip_via_proxy(proxy_url, timeout)
    if not exit_ip:
        return proxy_url, False, time.time() - start, exit_reason

    # 2. 查询该 IP 的国家（本地请求）
    country, country_reason = await check_ip_country(exit_ip, timeout)
    elapsed = time.time() - start
    if not country:
        return proxy_url, False, elapsed, country_reason
    if country and country != "CN":
        return proxy_url, True, elapsed, "success", exit_ip, country
    else:
        return proxy_url, False, elapsed, "cn_exit", exit_ip, country


# ===== 批量异步测试 =====


async def test_proxies_async(proxies, target, timeout, workers):
    """异步并发测试代理，并保留实际完成的测试结果。"""
    valid = []
    outcomes = {}
    tested = 0
    skipped = 0
    total = len(proxies)
    start_time = time.time()
    semaphore = asyncio.Semaphore(workers)
    stop_requested = asyncio.Event()

    async def test_with_semaphore(proxy_url):
        nonlocal tested, valid, skipped
        async with semaphore:
            if stop_requested.is_set():
                skipped += 1
                return proxy_url, None, 0, "not_tested", None, None

            result = await test_proxy_async(proxy_url, timeout)
            proxy_url, passed, elapsed, reason, *details = result
            exit_ip = details[0] if details else None
            country = details[1] if len(details) > 1 else None
            tested += 1
            if passed:
                valid.append(proxy_url)
                if len(valid) >= target:
                    stop_requested.set()
            outcomes[proxy_url] = {
                "passed": passed,
                "elapsed": elapsed,
                "reason": reason,
                "exit_ip": exit_ip,
                "country": country,
            }

            # 进度显示（每 5 个或最后一个）
            if tested % 5 == 0 or tested == total:
                completed = tested + skipped
                percent = int(100 * completed / total) if total else 0
                bar_length = 40
                filled = int(bar_length * completed / total) if total else 0
                bar = "█" * filled + "░" * (bar_length - filled)
                sys.stdout.write(
                    f"\r   进度：[{bar}] {completed}/{total} ({percent}%) | 通过：{len(valid)} |"
                    f" 耗时：{time.time() - start_time:.1f}s"
                )
                sys.stdout.flush()

            return proxy_url, passed, elapsed, reason, exit_ip, country

    tasks = [asyncio.create_task(test_with_semaphore(p)) for p in proxies]

    try:
        for coro in asyncio.as_completed(tasks):
            await coro
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)

    print()  # 换行
    return valid, outcomes


# ===== 代理池维护 =====


def update_proxy_pool(valid_proxies, existing_pool, outcomes, proxy_source, max_failures=3):
    """只更新实际完成测试的代理，超时和未测试状态不计入连续失败。"""
    new_pool = dict(existing_pool)
    new_count = 0
    now = datetime.now().isoformat()
    unknown_failure_reasons = {
        "timeout",
        "geo_lookup_failed",
        "geo_http_status",
        "exit_http_status",
        "empty_exit_ip",
        "invalid_exit_ip",
        "not_tested",
    }

    for proxy in valid_proxies:
        proto = proxy.split("://")[0]
        outcome = outcomes.get(proxy, {})
        if proxy not in new_pool:
            new_pool[proxy] = {
                "protocol": proto,
                "failures": 0,
                "success_count": 1,
                "latency_ms": round(outcome.get("elapsed", 0) * 1000),
                "exit_ip": outcome.get("exit_ip"),
                "country": outcome.get("country"),
                "source": proxy_source.get(proxy),
                "last_checked": now,
                "last_success": now,
                "last_seen": now,
                "verified": True,
            }
            new_count += 1
        else:
            info = new_pool[proxy]
            info["protocol"] = proto
            info["failures"] = 0
            info["success_count"] = info.get("success_count", 0) + 1
            info["latency_ms"] = round(outcome.get("elapsed", 0) * 1000)
            info["exit_ip"] = outcome.get("exit_ip")
            info["country"] = outcome.get("country")
            info["source"] = info.get("source") or proxy_source.get(proxy)
            info["last_checked"] = now
            info["last_success"] = now
            info["last_seen"] = now
            info["verified"] = True

    for proxy, outcome in outcomes.items():
        if outcome.get("passed") or proxy not in new_pool:
            continue
        reason = outcome.get("reason")
        if reason in unknown_failure_reasons:
            continue
        info = new_pool[proxy]
        info["failures"] = info.get("failures", 0) + 1
        info["latency_ms"] = round(outcome.get("elapsed", 0) * 1000)
        info["last_checked"] = now
        info["source"] = info.get("source") or proxy_source.get(proxy)
        if info["failures"] >= max_failures:
            del new_pool[proxy]

    return new_pool, new_count


# ===== 主函数 =====


def main():
    parser = argparse.ArgumentParser(
        description="海外代理 IP 获取与测试（curl_cffi 异步版 v16）"
    )
    parser.add_argument("--target", type=int, default=20, help="目标代理数量")
    parser.add_argument("--timeout", type=int, default=3, help="测试超时（秒）")
    parser.add_argument("--workers", type=int, default=10, help="并发数")
    parser.add_argument("--skip-verify", action="store_true", help="跳过验证，仅获取")
    args = parser.parse_args()

    print("=" * 60)
    print("🌏 海外代理 IP 获取（curl_cffi 异步版 v16 - 支持 HTTP & SOCKS5）")
    print(f"验证：出口 IP → 非中国 | 并发：{args.workers} | 超时：{args.timeout} 秒")
    print("=" * 60)

    config = load_config()
    print(f"\n[步骤 1] 加载配置...")
    print(f"   配置文件：{CONFIG_FILE.name}")

    print(f"\n[步骤 2] 加载现有代理池...")
    existing_pool = load_proxy_pool()
    print(f"   现有代理：{len(existing_pool)} 个")

    print(f"\n[步骤 3] 获取代理...")
    all_proxies = []
    proxy_source = {}
    source_results = {}

    sources = config.get("sources", {})
    for key, source in sources.items():
        if not source.get("enabled", True):
            continue
        name = source["name"]
        url = source.get("url")
        if not url:
            continue
        if "geonode" in key.lower():
            candidates = fetch_geonode_api(url, name)
        else:
            candidates = fetch_text_source(url, name)
        candidates = normalize_proxy_candidates(candidates)
        source_results[key] = candidates
        all_proxies.extend(candidates)
        for proxy in candidates:
            proxy_source.setdefault(proxy, key)

    all_proxies = normalize_proxy_candidates(all_proxies)
    existing_priority = [proxy for proxy, _ in proxy_pool_priority(existing_pool)]
    existing_set = set(existing_priority)
    all_proxies = existing_priority + [
        proxy for proxy in all_proxies if proxy not in existing_set
    ]
    print(f"\n   总计去重后候选代理：{len(all_proxies)} 个")
    for key, candidates in source_results.items():
        print(f"   {key}: {len(candidates)} 个有效候选")

    if args.skip_verify:
        print(f"\n[跳过验证] 保存候选代理，未标记为已验证")
        now = datetime.now().isoformat()
        for proxy in all_proxies:
            if proxy in existing_pool:
                continue
            existing_pool[proxy] = {
                "protocol": proxy.split("://")[0],
                "failures": 0,
                "success_count": 0,
                "latency_ms": None,
                "exit_ip": None,
                "country": None,
                "source": proxy_source.get(proxy),
                "last_checked": None,
                "last_success": None,
                "last_seen": now,
                "verified": False,
            }
        valid_proxies = []
        outcomes = {}
    else:
        print(
            f"\n[步骤 4] 异步验证代理（目标：{args.target}个，并发：{args.workers}）..."
        )
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        valid_proxies, outcomes = loop.run_until_complete(
            test_proxies_async(all_proxies, args.target, args.timeout, args.workers)
        )
        loop.close()
        print(f"\n   总计：{len(valid_proxies)} 个可用代理")
        reason_counts = {}
        for outcome in outcomes.values():
            reason = outcome.get("reason", "unknown")
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if reason_counts:
            reason_summary = "，".join(
                f"{reason}: {count}" for reason, count in sorted(reason_counts.items())
            )
            print(f"   测试结果：{reason_summary}")

    print(f"\n[步骤 5] 更新代理池...")
    maintenance = config.get("maintenance", {})
    max_failures = maintenance.get("max_failures", 3)
    new_pool, new_count = update_proxy_pool(
        valid_proxies,
        existing_pool,
        outcomes,
        proxy_source,
        max_failures,
    )
    valid_count = save_proxy_pool(new_pool)

    print(f"\n{'=' * 60}")
    if valid_count >= args.target:
        print(f"✅ 完成！可用代理：{valid_count} 个")
    else:
        print(f"⚠️ 可用代理：{valid_count} 个（目标：{args.target}个）")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
