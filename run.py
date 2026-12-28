import hashlib
import os
import shutil
import subprocess
import xml.dom.minidom
from datetime import datetime

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

# ============================================================
# Step 0: 准备环境
# ============================================================
os.system("chmod +x ./7zzs")

# 唯一的 POST 是只读的 Omaha 版本查询，可以安全重试。
http = requests.Session()
retries = Retry(
    total=3,
    backoff_factor=1,
    allowed_methods={"GET", "POST"},
    status_forcelist=(429, 500, 502, 503, 504),
    raise_on_status=False,
)
http.mount("https://", HTTPAdapter(max_retries=retries))

# ============================================================
# Step 1: 自动拉取最新 chrome_plus (version.dll)
# ============================================================
CHROME_PLUS_API = "https://api.github.com/repos/Bush2021/chrome_plus/releases/latest"
chrome_plus_version = "unknown"


def get_latest_chrome_plus():
    """通过 GitHub API 获取 chrome_plus 最新 release 中的 version.dll（必须成功）"""
    global chrome_plus_version

    # 1. 获取最新 release 信息
    print("[chrome_plus] 查询最新版本...")
    # 仅向 GitHub API 发送令牌，避免共享 runner 的匿名请求限额。
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    resp = http.get(CHROME_PLUS_API, timeout=30, headers=headers)
    print(f"[chrome_plus] API 状态: {resp.status_code}")
    if resp.status_code in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
        raise RuntimeError(f"GitHub API 请求额度已用尽 (HTTP {resp.status_code})")
    resp.raise_for_status()
    release = resp.json()
    tag = release["tag_name"]
    print(f"[chrome_plus] 最新版本: {tag}")

    # 2. 查找资产
    asset_url = None
    for asset in release["assets"]:
        name = asset["name"]
        if "x86_x64_arm64" in name and name.endswith(".7z"):
            asset_url = asset["browser_download_url"]
            print(f"[chrome_plus] 资产: {name}")
            break
    if not asset_url:
        available = [a["name"] for a in release["assets"]]
        raise RuntimeError(f"未找到匹配资产, 可用: {available}")

    # 3. 下载
    print(f"[chrome_plus] 下载中...")
    resp = http.get(asset_url, timeout=120)
    resp.raise_for_status()
    with open("chrome_plus.7z", "wb") as f:
        f.write(resp.content)
    print(f"[chrome_plus] 下载完成 ({len(resp.content)} bytes)")

    # 4. 列出内容 + 解压
    print("[chrome_plus] 7z 包内容:")
    os.system("./7zzs l chrome_plus.7z")
    ret = os.system("./7zzs x chrome_plus.7z")
    print(f"[chrome_plus] 7zzs 返回码: {ret}")
    if ret != 0:
        raise RuntimeError(f"7z 解压失败 (返回码: {ret})")

    # 5. 打印解压后目录树（调试用）
    print("[chrome_plus] 解压后目录结构:")
    os.system("find . -maxdepth 3 -not -path './.git/*' -not -path './.github/*' | sort | head -40")

    # 6. 用 os.walk 查找 x64/version.dll
    found = None
    for root, dirs, files in os.walk("."):
        dirs[:] = [d for d in dirs if d not in (".git", "build", ".github")]
        if "version.dll" in files:
            path = os.path.normpath(os.path.join(root, "version.dll"))
            print(f"[chrome_plus]  发现: {path}")
            if "x64" in path.replace("\\", "/").split("/"):
                found = path
                break
    if not found:
        raise RuntimeError("未找到 x64/version.dll")

    # 7. 移动到根目录
    print(f"[chrome_plus] 选用: {found}")
    shutil.move(found, "version.dll")

    # 8. 清理临时文件
    os.remove("chrome_plus.7z")
    for item in os.listdir("."):
        item_path = os.path.join(".", item)
        if os.path.isdir(item_path) and item not in ("build", ".git", ".github"):
            shutil.rmtree(item_path, ignore_errors=True)

    chrome_plus_version = tag
    print(f"[chrome_plus] ✓ version.dll 已更新到 {tag}")
    return True


print("[chrome_plus] 开始拉取最新 version.dll...")
try:
    get_latest_chrome_plus()
except Exception as e:
    print(f"::error title=chrome_plus::拉取 version.dll 失败: {e}")
    import traceback
    traceback.print_exc()
    exit(1)

# ============================================================
# Step 2: 通过 Google Omaha API 获取最新 Chrome 离线包
# ============================================================
url = "https://tools.google.com/service/update2"

# https://github.com/google/omaha/blob/master/doc/ServerProtocolV3.md
data = """<?xml version="1.0" encoding="UTF-8"?>
<request protocol="3.0" updater="Omaha" updaterversion="1.3.36.112" shell_version="1.3.36.111"
	installsource="update3web-ondemand" dedup="cr" ismachine="0" domainjoined="0">
	<os platform="win" version="10.0.22000.282" arch="x64"/>
	<app appid="{8A69D345-D564-463C-AFF1-A69D9E530F96}" ap="x64-stable-multi-chrome" lang="en-us">
		<updatecheck />
	</app>
</request>"""

response = http.post(url, data=data, timeout=(10, 90))
response.raise_for_status()

dom = xml.dom.minidom.parseString(response.text)

print(dom.toprettyxml(indent="  "))

package = dom.getElementsByTagName("package")[0]
name = package.getAttribute("name")
expected_hash = package.getAttribute("hash_sha256")

# Omaha 会返回多个镜像。只使用 HTTPS，下载失败或校验不符时换下一个。
for node in dom.getElementsByTagName("url"):
    base = node.getAttribute("codebase")
    if not base.startswith("https://"):
        continue
    print(f"[Chrome] 下载: {base}{name}")
    try:
        with http.get(base + name, stream=True, timeout=(10, 120)) as resp:
            resp.raise_for_status()
            digest = hashlib.sha256()
            with open("chrome.7z.exe", "wb") as file:
                for chunk in resp.iter_content(1024 * 1024):
                    digest.update(chunk)
                    file.write(chunk)
    except requests.RequestException as e:
        print(f"[Chrome] 下载失败: {e}")
        continue
    if digest.hexdigest() == expected_hash:
        break
    print("[Chrome] 安装包 SHA-256 校验失败")
else:
    raise RuntimeError("未能从 Omaha 提供的 HTTPS 地址下载并校验 Chrome 安装包")

subprocess.run(["./7zzs", "x", "chrome.7z.exe"], check=True)
# 部分安装包会直接解出 Chrome-bin，另一些会解出内层 chrome.7z。
if os.path.isfile("chrome.7z"):
    subprocess.run(["./7zzs", "x", "chrome.7z"], check=True)

# ============================================================
# Step 3: 组装 Chrome + chrome_plus -> 便携版
# ============================================================
version = "0.0.0.0"
path = "Chrome-bin"
for i in os.listdir(path):
    if os.path.isdir(os.path.join(path, i)):
        version = i
        break

print(f"Chrome 版本: {version}")
if version == "0.0.0.0":
    print("错误：未能解析 Chrome 版本号")
    exit(1)

# 将 version.dll 和 chrome++.ini 放入 Chrome 目录
shutil.move(r"version.dll", "Chrome-bin")
shutil.move(r"chrome++.ini", "Chrome-bin")

os.rename(r"Chrome-bin", "Chrome")
shutil.move(r"Chrome", "build/release/Chrome")

# ============================================================
# Step 4: 写入构建信息（供 GitHub Actions artifact 命名及 Release 发行）
# ============================================================
date_str = datetime.now().strftime("%Y-%m-%d")
build_name = f"Win64_{version}_cp{chrome_plus_version}_{date_str}"
build_info = {
    "BUILD_NAME": build_name,
    "CHROME_VERSION": version,
    "CHROME_PLUS_VERSION": chrome_plus_version,
}
for variable in ("GITHUB_ENV", "GITHUB_OUTPUT"):
    output_file = os.getenv(variable)
    if output_file:
        with open(output_file, "a", encoding="utf-8") as f:
            for key, value in build_info.items():
                f.write(f"{key}={value}\n")

print(f"构建完成: {build_name}")
