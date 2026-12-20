"""交互式创建华兴 OTC 实景工作空间。"""

import json
from argparse import ArgumentParser
from getpass import getpass
from urllib.parse import urlsplit

import httpx

from app.modules.sandbox.service import ROLES


def run() -> int:
    parser = ArgumentParser(description="使用 FDE 会话创建华兴 OTC 实景工作空间")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--code", required=True, help="新工作空间的唯一编码")
    args = parser.parse_args()
    url = urlsplit(args.url)
    if url.username or url.password or url.query or url.fragment or url.path.rstrip("/"):
        parser.error("请输入应用服务根地址")
    if url.scheme != "https" and (
        url.scheme != "http" or url.hostname not in ("localhost", "127.0.0.1", "::1")
    ):
        parser.error("远程服务必须使用 HTTPS")
    token = getpass("FDE Web 会话令牌：")
    passwords = {}
    for code, role in ROLES.items():
        password = getpass(f"{role[0]}的初始口令（至少 16 个字符）：")
        if len(password) < 16 or password in passwords.values():
            parser.error("各岗位初始口令必须不同，且至少 16 个字符")
        passwords[code] = password
    try:
        with httpx.Client(base_url=args.url, timeout=120.0, trust_env=False) as client:
            response = client.post(
                "/api/v1/workspaces/sandbox/otc",
                headers={"Authorization": f"Bearer {token}"},
                json={"code": args.code, "initial_passwords": passwords},
            )
    except httpx.HTTPError:
        print("连接中断。请先核对目标编码是否已创建，再重试。")
        return 1
    if response.status_code != 201:
        print(f"创建失败，HTTP {response.status_code}")
        return 1
    result = response.json()
    for account in result["accounts"]:
        account.pop("initial_password", None)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
