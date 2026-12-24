"""One-click Feishu Bot setup helper & CLI wizard (pkm-agent-feishu-setup).

Simplifies Feishu Long-Connection Bot onboarding to 2 inputs (App ID + App Secret):
1. Provides Feishu Open Platform batch-import permissions JSON (copy-paste once).
2. Validates App ID / App Secret against Feishu's tenant_access_token API.
3. Checks whether optional `lark-oapi` SDK is installed.
4. Writes `.agent_state/web_config.json` (0600) with long-connection mode + Feishu Docs MCP enabled.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request


FEISHU_PERMISSIONS_BOT_ONLY: dict[str, Any] = {
    "scopes": {
        "tenant": [
            "im:message",
            "im:message.p2p_msg:readonly",
            "im:message.group_at_msg:readonly",
            "im:message:send_as_bot",
            "im:resource",
        ],
        "user": [],
    }
}

FEISHU_PERMISSIONS_FULL: dict[str, Any] = {
    "scopes": {
        "tenant": [
            "im:message",
            "im:message.p2p_msg:readonly",
            "im:message.group_at_msg:readonly",
            "im:message:send_as_bot",
            "im:resource",
            "docx:document",
            "docx:document:readonly",
            "drive:drive",
            "wiki:wiki",
            "search:docs:read",
        ],
        "user": [],
    }
}


def get_permissions_json(include_docs: bool = True) -> dict[str, Any]:
    return FEISHU_PERMISSIONS_FULL if include_docs else FEISHU_PERMISSIONS_BOT_ONLY


def is_lark_oapi_installed() -> bool:
    return importlib.util.find_spec("lark_oapi") is not None


def verify_feishu_credentials(app_id: str, app_secret: str, timeout: float = 8.0) -> tuple[bool, str]:
    """Verify Feishu App ID & App Secret via tenant_access_token/internal."""
    if not app_id.strip() or not app_secret.strip():
        return False, "App ID 和 App Secret 不能为空"
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    payload = json.dumps({"app_id": app_id.strip(), "app_secret": app_secret.strip()}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("code") == 0 and data.get("tenant_access_token"):
            return True, "飞书凭证校验通过（tenant_access_token 获取成功）"
        return False, f"飞书凭证校验失败：code={data.get('code')} msg={data.get('msg', 'unknown')}"
    except urllib.error.URLError as exc:
        return False, f"无法连接飞书接口（{exc.reason}），请检查网络或稍后重试"
    except Exception as exc:
        return False, f"校验异常：{type(exc).__name__}: {exc}"


def main() -> None:
    from pkm_agent.web_ui import WebConfigStore

    parser = argparse.ArgumentParser(description="pkm-agent 飞书长连接机器人一键配置向导")
    parser.add_argument("--app-id", default="", help="飞书 FEISHU_APP_ID（cli_...）")
    parser.add_argument("--app-secret", default="", help="飞书 FEISHU_APP_SECRET")
    parser.add_argument("--state-dir", default=".agent_state", help="配置存储目录（默认 .agent_state）")
    parser.add_argument("--bot-only", action="store_true", help="仅启用机器人对话，不挂载飞书云文档 MCP")
    parser.add_argument("--skip-verify", action="store_true", help="跳过联网校验直接写入配置")
    parser.add_argument("--print-permissions", action="store_true", help="打印飞书后台批量导入权限 JSON 后退出")
    args = parser.parse_args()

    include_docs = not args.bot_only
    if args.print_permissions:
        print(json.dumps(get_permissions_json(include_docs=include_docs), ensure_ascii=False, indent=2))
        return

    print("=== pkm-agent 飞书长连接机器人一键配置 ===\n")
    print("提示：在飞书开放平台「权限管理 → 批量导入/导出权限」粘贴以下 JSON 即可一次开通全部权限：")
    print(json.dumps(get_permissions_json(include_docs=include_docs), ensure_ascii=False, indent=2))
    print()

    app_id = args.app_id.strip() or input("请输入飞书 App ID (cli_...): ").strip()
    app_secret = args.app_secret.strip() or input("请输入飞书 App Secret: ").strip()
    if not app_id or not app_secret:
        print("错误：App ID 和 App Secret 均不能为空。")
        raise SystemExit(1)

    if not args.skip_verify:
        ok, msg = verify_feishu_credentials(app_id, app_secret)
        print(f"[凭证校验] {msg}")
        if not ok:
            raise SystemExit(1)

    store = WebConfigStore(Path(args.state_dir))
    store.update(
        {
            "feishu_app_id": app_id,
            "feishu_app_secret": app_secret,
            "feishu_enabled": include_docs,
            "feishu_bot_enabled": True,
            "feishu_bot_mode": "long_connection",
        }
    )
    print(f"\n[已保存] 配置已写入 {store.config_file}（权限 0600）")
    if not is_lark_oapi_installed():
        print("[依赖提示] 尚未检测到 lark-oapi，请先运行：pip install -e \".[feishu-ws]\"")
    print("\n下一步：")
    print("1. 启动服务：pkm-agent-web --host 0.0.0.0 --port 8765 --auth-token <你的访问口令>")
    print("2. 在飞书后台「事件与回调」选择「使用长连接接收事件」保存，并订阅 im.message.receive_v1，发布版本即可对话。")


if __name__ == "__main__":
    main()
