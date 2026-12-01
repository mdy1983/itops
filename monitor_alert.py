# -*- coding: utf-8 -*-
"""
monitor_alert.py — 钉钉告警发送

支持：
  * 群机器人 Webhook（主通道）：markdown 消息，可 @人 / @所有人，支持加签
  * 图片：钉钉自定义机器人不支持直接发图，这里用「企业内部应用」的
    Client ID / Client Secret 换 access_token，把截图上传成媒体文件，
    再以 markdown 图片的形式嵌进告警（带 token 的下载直链）。

    可用性取决于两点：1) 应用有媒体上传权限；2) 钉钉客户端能访问该直链。
    若上传失败会自动降级为纯文字告警（附本地截图路径），不影响告警可达性。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import requests

TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
UPLOAD_URL = "https://oapi.dingtalk.com/media/upload"
DOWNLOAD_URL = "https://oapi.dingtalk.com/media/downloadFile"

BASE_DIR = Path(__file__).resolve().parent
MUTE_FILE = BASE_DIR / "data" / "alert_mute.json"


def mute_reason(now=None) -> str:
    """告警静音开关（按日期，自动过期）。

    读 `data/alert_mute.json`：
        {"dates": ["2026-09-26"], "reason": "展厅演示，今日告警静音"}
    今天命中 → 返回原因描述（发送方据此**跳过推送**）；否则返回 ""。

    设计要点：
      * **按日期过期**，不用手工恢复（临时静音当天忘了解除也不会长期失效）
      * 文件缺失/损坏 = 不静音（fail-open，绝不因为配置文件问题吞掉真告警）
      * 只拦「推送」，监控、截图、报表、平台上报照常
    """
    try:
        data = json.loads(MUTE_FILE.read_text(encoding="utf-8"))
    except Exception:                                          # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""
    dates = data.get("dates") or []
    if isinstance(dates, str):
        dates = [dates]
    today = (now or datetime.now()).strftime("%Y-%m-%d")
    if any(str(d).strip() == today for d in dates):
        return str(data.get("reason") or "手工静音")
    return ""


class DingTalkApp:
    """企业内部应用：用 Client ID / Client Secret 换取 access_token。"""

    def __init__(self, client_id: str, client_secret: str, timeout: int = 15):
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self._token = None
        self._expire_at = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def access_token(self) -> str | None:
        if not self.enabled:
            return None
        now = time.time()
        if self._token and now < self._expire_at - 60:
            return self._token
        try:
            resp = requests.post(
                TOKEN_URL,
                json={"appKey": self.client_id, "appSecret": self.client_secret},
                timeout=self.timeout,
            )
            data = resp.json()
            token = data.get("accessToken")
            if not token:
                return None
            self._token = token
            self._expire_at = now + float(data.get("expireIn", 7200))
            return token
        except Exception:
            return None

    def upload_image(self, path: str) -> str | None:
        """上传图片，返回 media_id。"""
        token = self.access_token()
        if not token:
            return None
        try:
            with open(path, "rb") as fh:
                resp = requests.post(
                    UPLOAD_URL,
                    params={"access_token": token, "type": "image"},
                    files={"media": (os.path.basename(path), fh, "image/png")},
                    timeout=60,
                )
            data = resp.json()
            return data.get("media_id")
        except Exception:
            return None

    def image_url(self, media_id: str) -> str:
        token = self.access_token()
        return f"{DOWNLOAD_URL}?access_token={token}&media_id={urllib.parse.quote(media_id)}"


class DingTalkWebhook:
    """群机器人 Webhook。"""

    def __init__(
        self,
        webhook_url: str = "",
        secret: str = "",
        at_mobiles=None,
        at_all: bool = False,
        timeout: int = 15,
    ):
        self.webhook_url = (webhook_url or "").strip()
        self.secret = (secret or "").strip()
        self.at_mobiles = list(at_mobiles or [])
        self.at_all = bool(at_all)
        self.timeout = timeout
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return self.webhook_url.startswith("http")

    def _signed_url(self) -> str:
        if not self.secret:
            return self.webhook_url
        ts = str(round(time.time() * 1000))
        string_to_sign = f"{ts}\n{self.secret}"
        digest = hmac.new(
            self.secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
        ).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))
        sep = "&" if "?" in self.webhook_url else "?"
        return f"{self.webhook_url}{sep}timestamp={ts}&sign={sign}"

    def send_markdown(self, title: str, text: str) -> bool:
        m = mute_reason()
        if m:
            self.last_error = f"告警静音中（{m}），本条未发送"
            return False
        if not self.enabled:
            self.last_error = "未配置群机器人 Webhook 地址"
            return False
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": title[:60], "text": text},
            "at": {"atMobiles": self.at_mobiles, "isAtAll": self.at_all},
        }
        try:
            resp = requests.post(
                self._signed_url(),
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json;charset=utf-8"},
                timeout=self.timeout,
            )
            data = resp.json()
            if data.get("errcode") == 0:
                return True
            self.last_error = f"HTTP {resp.status_code}: {json.dumps(data, ensure_ascii=False)}"
            return False
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False

    def send_action_card(self, title: str, text: str, buttons=None,
                         single_title: str = "", single_url: str = "",
                         btn_orientation: str = "1") -> bool:
        """发送动作卡片（actionCard）。

        buttons: [(按钮标题, 跳转URL), ...] —— 独立跳转样式，点击后在钉钉
                 客户端内打开该 URL（移动端在钉钉内打开，PC 端默认侧边栏）。
                 钉钉限制按钮数量（按 4 个以内准备）。
        也支持整体跳转样式：给 single_title + single_url（此时忽略 buttons）。
        注意：actionCard 不支持 at 字段，需要 @人时只能写进 text。
        """
        m = mute_reason()
        if m:
            self.last_error = f"告警静音中（{m}），本条未发送"
            return False
        if not self.enabled:
            self.last_error = "未配置群机器人 Webhook 地址"
            return False
        body = (text or "")
        if self.at_all:
            body += "\n\n@所有人"
        elif self.at_mobiles:
            body += "\n\n" + " ".join(f"@{m}" for m in self.at_mobiles)
        card: dict = {"title": title[:60], "text": body}
        if single_title and single_url:
            card["singleTitle"] = single_title[:20]
            card["singleURL"] = single_url
        else:
            btns = [{"title": str(t)[:20], "actionURL": str(u)}
                    for t, u in list(buttons or [])[:4]]
            if not btns:
                self.last_error = "actionCard 缺少按钮"
                return False
            card["btnOrientation"] = str(btn_orientation)
            card["btns"] = btns
        payload = {"msgtype": "actionCard", "actionCard": card}
        try:
            resp = requests.post(
                self._signed_url(),
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json;charset=utf-8"},
                timeout=self.timeout,
            )
            data = resp.json()
            if data.get("errcode") == 0:
                return True
            self.last_error = f"HTTP {resp.status_code}: {json.dumps(data, ensure_ascii=False)}"
            return False
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False

    def send_text(self, text: str) -> bool:
        m = mute_reason()
        if m:
            self.last_error = f"告警静音中（{m}），本条未发送"
            return False
        if not self.enabled:
            self.last_error = "未配置群机器人 Webhook 地址"
            return False
        payload = {
            "msgtype": "text",
            "text": {"content": text},
            "at": {"atMobiles": self.at_mobiles, "isAtAll": self.at_all},
        }
        try:
            resp = requests.post(
                self._signed_url(),
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json;charset=utf-8"},
                timeout=self.timeout,
            )
            data = resp.json()
            if data.get("errcode") == 0:
                return True
            self.last_error = f"HTTP {resp.status_code}: {json.dumps(data, ensure_ascii=False)}"
            return False
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False


def build_alert_markdown(
    target_name: str,
    host: str,
    screen_index: int,
    screen_total: int,
    kind_label: str,
    detail: str,
    when: str,
    shot_path: str = "",
    image_url: str = "",
    extra_lines=None,
) -> tuple[str, str]:
    """构造告警 markdown，返回 (title, text)。"""
    title = f"大屏监控告警：{target_name} 第{screen_index}屏 {kind_label}"
    lines = [
        f"### 🚨 大屏画面异常告警",
        f"",
        f"**监控目标**：{target_name}（{host}）",
        f"**异常屏幕**：第 {screen_index} / {screen_total} 屏",
        f"**异常类型**：**{kind_label}**",
        f"**判定依据**：{detail}",
        f"**发现时间**：{when}",
    ]
    if extra_lines:
        lines.extend(extra_lines)
    lines.append("")
    lines.append(f"**截图留档**：`{shot_path}`")
    if image_url:
        lines.append("")
        lines.append(f"![异常截图]({image_url})")
    lines.append("")
    lines.append("> 由展厅大屏自动巡检程序上报")
    return title, "\n".join(lines)
