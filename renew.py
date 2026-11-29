"""CoalByte 免费服务器自动续期（sing-box HY2 流量转发 + 邮箱密码登录鉴权 + Supabase 直写）。"""

import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

BASE = "https://coalbyte.com"
PAGE_PATH = "/en/dashboard/server"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:161.0) Gecko/20100101 Firefox/161.0"

# ================= 环境变量读取 =================
HY2_URI = os.environ.get("HY2_URI", "").strip().strip('"').strip("'")
EMAIL = os.environ.get("CB_EMAIL", "").strip().strip('"').strip("'")
PASSWORD = os.environ.get("CB_PASSWORD", "").strip().strip('"').strip("'")
SERVER_ID = os.environ.get("CB_SERVER_ID", "").strip().strip('"').strip("'")

SB_URL = os.environ.get("CB_SUPABASE_URL", "").strip()
SB_KEY = os.environ.get("CB_SUPABASE_KEY", "").strip()
RENEWAL_DAYS = int(os.environ.get("CB_RENEWAL_DAYS", "5"))
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TG_CHAT_ID", "").strip()

LOCAL_PROXY_PORT = int(os.environ.get("SB_PROXY_PORT", "10808"))
RETRIES = 3
RETRY_WAIT = 15
BJ = timezone(timedelta(hours=8))

# 全局代理 Opener（初始化 sing-box 后赋值）
PROXY_OPENER = None


def setup_and_start_singbox(hy2_uri: str):
    """解析 Hysteria2 链接，自动下载并启动 sing-box 本地代理"""
    global PROXY_OPENER

    normalized_uri = re.sub(r"^hy2://", "hysteria2://", hy2_uri, flags=re.IGNORECASE)
    parsed = urllib.parse.urlparse(normalized_uri)
    password = urllib.parse.unquote(parsed.username or "")
    server = parsed.hostname
    port = parsed.port or 443
    qs = urllib.parse.parse_qs(parsed.query)

    if not server or not password:
        raise ValueError("HY2_URI 格式无效，请检查是否包含服务器地址和密码")

    sni = qs.get("sni", [server])[0]
    alpn = qs.get("alpn", ["h3"])
    insecure = qs.get("insecure", ["0"])[0] in ("1", "true", "True")
    obfs_type = qs.get("obfs", [""])[0]
    obfs_password = qs.get("obfs-password", [""])[0]

    if not os.path.exists("./sing-box"):
        print("[*] 正在下载 sing-box...")
        sb_version = "1.11.4"
        arch = "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"
        url = (
            f"https://github.com/SagerNet/sing-box/releases/download/"
            f"v{sb_version}/sing-box-{sb_version}-linux-{arch}.tar.gz"
        )
        urllib.request.urlretrieve(url, "sb.tar.gz")
        with tarfile.open("sb.tar.gz", "r:gz") as tar:
            for member in tar.getmembers():
                if member.name.endswith("/sing-box"):
                    member.name = "sing-box"
                    tar.extract(member, ".")
        os.chmod("./sing-box", 0o755)
        os.remove("sb.tar.gz")

    outbound = {
        "type": "hysteria2",
        "tag": "hy2-out",
        "server": server,
        "server_port": port,
        "password": password,
        "tls": {
            "enabled": True,
            "server_name": sni,
            "insecure": insecure,
            "alpn": alpn,
        },
    }

    if obfs_type == "salamander" and obfs_password:
        outbound["obfs"] = {
            "type": "salamander",
            "password": obfs_password,
        }

    config = {
        "log": {"level": "warn"},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": "127.0.0.1",
                "listen_port": LOCAL_PROXY_PORT,
            }
        ],
        "outbounds": [outbound],
    }

    with open("sb_config.json", "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)

    print(f"[*] 正在启动 sing-box 流量转发 (127.0.0.1:{LOCAL_PROXY_PORT})...")
    proc = subprocess.Popen(
        ["./sing-box", "run", "-c", "sb_config.json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    time.sleep(3)
    if proc.poll() is not None:
        err = proc.stderr.read().decode("utf-8", "replace")
        raise RuntimeError(f"sing-box 启动失败: {err}")

    proxy_url = f"http://127.0.0.1:{LOCAL_PROXY_PORT}"
    PROXY_OPENER = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )

    # 验证代理连通性
    try:
        req = urllib.request.Request("https://ipinfo.io/json", headers={"User-Agent": "curl/8.0"})
        with PROXY_OPENER.open(req, timeout=15) as resp:
            info = json.loads(resp.read().decode("utf-8", "replace"))
            print(f"[+] sing-box 代理连通成功！出口地区: {info.get('country', 'Unknown')}")
    except Exception as ex:
        proc.terminate()
        raise RuntimeError(f"sing-box 代理无法访问外网，请检查 HY2 节点状态: {ex}")

    return proc


def tg_send(text):
    if not TG_TOKEN or not TG_CHAT:
        return
    body = json.dumps({"chat_id": TG_CHAT, "text": text}).encode()
    req = urllib.request.Request(
        "https://api.telegram.org/bot" + TG_TOKEN + "/sendMessage",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        opener = PROXY_OPENER or urllib.request.build_opener()
        opener.open(req, timeout=15).read()
    except Exception as ex:
        print("TG notify failed: " + str(ex))


def mask(email):
    if len(email) <= 2:
        return email
    return email[0] + "****" + email[-1]


def fmt_remaining(seconds):
    days = int(seconds) // 86400
    hours = (int(seconds) % 86400) // 3600
    return str(days) + "j " + str(hours) + "h"


def http(url, data=None, method=None, headers=None, timeout=30):
    """统一通过 sing-box 代理发送 HTTP 请求"""
    hdrs = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=body, headers=hdrs, method=method or ("POST" if body else "GET")
    )
    opener = PROXY_OPENER or urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def discover_supabase():
    """从 CoalByte 前端 JS 中动态获取 Supabase URL 与公开 anon key"""
    if SB_URL and SB_KEY:
        return SB_URL, SB_KEY
    _, html = http(BASE + PAGE_PATH)
    chunks = re.findall(r'/_next/static/chunks/[^"\\\s]+\.js', html)
    for chunk in chunks:
        try:
            _, js = http(BASE + chunk)
        except Exception:
            continue
        m = re.search(
            r'https://([a-z0-9]{15,})\.supabase\.co"\s*,\s*"(eyJ[A-Za-z0-9_\-\.]{80,})"', js
        )
        if m:
            return "https://" + m.group(1) + ".supabase.co", m.group(2)
    return "", ""


def supabase_login(sb_url: str, anon_key: str, email: str, password: str) -> str:
    """使用邮箱和密码向 Supabase Auth 发起登录，返回用户 JWT access_token"""
    print(f"[*] 正在使用邮箱密码登录账号: {mask(email)}...")
    auth_url = f"{sb_url}/auth/v1/token?grant_type=password"
    headers = {
        "apikey": anon_key,
        "Authorization": f"Bearer {anon_key}",
    }
    try:
        _, raw = http(
            auth_url,
            data={"email": email, "password": password},
            method="POST",
            headers=headers,
        )
        resp = json.loads(raw)
        token = resp.get("access_token", "")
        if not token:
            raise RuntimeError("登录响应中未包含 access_token")
        print("[+] 邮箱密码登录成功，已获取用户鉴权 Token！")
        return token
    except urllib.error.HTTPError as ex:
        err_body = ex.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"邮箱密码登录失败 (HTTP {ex.code}): {err_body}")


def sb_headers(anon_key: str, access_token: str):
    """构造携带已登录用户 Token 的 Supabase REST 请求头"""
    return {
        "apikey": anon_key,
        "Authorization": "Bearer " + access_token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def fetch_rows(sb_url: str, anon_key: str, access_token: str):
    """查询目标服务器记录（指定 CB_SERVER_ID 时精确查询，否则查询该邮箱下全部记录）"""
    q = "/rest/v1/server_renewals?select=*&user_email=eq." + quote(EMAIL)
    if SERVER_ID:
        q += "&server_id=eq." + quote(SERVER_ID)
    _, raw = http(sb_url + q, headers=sb_headers(anon_key, access_token))
    return json.loads(raw)


def main():
    if not HY2_URI:
        print("FAILED HY2_URI not set")
        return 1
    if not EMAIL or not PASSWORD:
        print("FAILED CB_EMAIL / CB_PASSWORD not set")
        return 1

    sb_proc = None
    try:
        # 1. 启动并验证 sing-box HY2 流量转发
        sb_proc = setup_and_start_singbox(HY2_URI)

        # 2. 获取 Supabase 端点与 anon key
        sb_url, anon_key = discover_supabase()
        if not sb_url or not anon_key:
            print("FAILED cannot discover supabase endpoint")
            return 1
        print("[*] Supabase endpoint: " + sb_url)

        # 3. 邮箱密码登录获取用户 access_token
        access_token = supabase_login(sb_url, anon_key, EMAIL, PASSWORD)

        # 4. 执行续期写入与校验
        last = ""
        for attempt in range(1, RETRIES + 1):
            try:
                rows = fetch_rows(sb_url, anon_key, access_token)
                if not rows:
                    target_desc = f"{SERVER_ID} / {mask(EMAIL)}" if SERVER_ID else mask(EMAIL)
                    last = "no server_renewals row for " + target_desc
                    print("attempt " + str(attempt) + " failed: " + last)
                    if attempt < RETRIES:
                        time.sleep(RETRY_WAIT)
                    continue

                active_rows = [r for r in rows if r.get("status") == "active"]
                if not active_rows:
                    statuses = [str(r.get("status")) for r in rows]
                    print("SKIP no active servers, statuses=" + ",".join(statuses))
                    return 0

                renewed_summary = []
                for row in active_rows:
                    sid = str(row.get("server_id", ""))
                    now = datetime.now(timezone.utc)
                    new_exp = (now + timedelta(days=RENEWAL_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "+00:00"
                    stamp = now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "+00:00"

                    q = (
                        "/rest/v1/server_renewals?server_id=eq."
                        + quote(sid)
                        + "&user_email=eq."
                        + quote(EMAIL)
                    )
                    _, raw = http(
                        sb_url + q,
                        data={"expires_at": new_exp, "last_renewed_at": stamp},
                        method="PATCH",
                        headers=dict(sb_headers(anon_key, access_token), Prefer="return=representation"),
                    )
                    patched = json.loads(raw) if raw.strip() else []
                    if not patched:
                        raise RuntimeError(f"PATCH server_id={sid} affected 0 rows (RLS denied?)")

                    # 回查核验写入结果
                    check_rows = fetch_rows(sb_url, anon_key, access_token)
                    matched = [r for r in check_rows if str(r.get("server_id", "")) == sid]
                    exp = str(matched[0].get("expires_at", "")) if matched else ""
                    if not exp.startswith(new_exp[:19]):
                        raise RuntimeError(f"verify mismatch for {sid}: {exp}")

                    remaining = RENEWAL_DAYS * 86400
                    expires_disp = exp[:16].replace("T", " ")
                    print(f"OK server_id={sid} remaining={remaining} expires={exp} days={RENEWAL_DAYS}")
                    renewed_summary.append(f"• {sid[:8]}... -> {fmt_remaining(remaining)}（{expires_disp} UTC）")

                now_bj = datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")
                tg_send(
                    "✅ CoalByte 续期成功\n"
                    + "\n".join(renewed_summary)
                    + "\n👤 账号 " + mask(EMAIL)
                    + "\n⏱️ 运行时间 " + now_bj + "（北京时间）"
                )
                return 0

            except urllib.error.HTTPError as ex:
                last = "HTTP " + str(ex.code) + " " + ex.read().decode("utf-8", "replace")[:200]
            except Exception as ex:
                last = type(ex).__name__ + " " + str(ex)[:200]
            print("attempt " + str(attempt) + " failed: " + last)
            if attempt < RETRIES:
                time.sleep(RETRY_WAIT)

        print("FAILED " + last)
        now_bj = datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")
        tg_send(
            "❌ CoalByte 续期失败\n👤 账号 "
            + mask(EMAIL)
            + "\n⏱️ 运行时间 "
            + now_bj
            + "（北京时间）\n🔧 "
            + last[:150]
        )
        return 1

    except Exception as ex:
        print("FAILED " + str(ex))
        return 1
    finally:
        if sb_proc:
            sb_proc.terminate()
            print("[*] 已关闭 sing-box 进程")
        if os.path.exists("sb_config.json"):
            os.remove("sb_config.json")


if __name__ == "__main__":
    sys.exit(main())
