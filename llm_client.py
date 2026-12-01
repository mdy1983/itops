# -*- coding: utf-8 -*-
"""
llm_client.py — 腾讯云 TokenHub 大模型接口封装（OpenAI 兼容）

给钉钉问答机器人用：收到 @提问 后，把「巡检背景资料 + 用户问题」
发给大模型，拿到回答再回复到群里。

特点：
  * 纯 requests 实现，无额外依赖
  * 自动重试 + 超时控制
  * 兼容推理型模型（glm-5.3-flash 等 content 为空、正文在 reasoning_content 的返回）
  * 失败时返回错误提示，调用方拿 None 判断
"""

from __future__ import annotations

import logging
import threading
import time

import requests

log = logging.getLogger("vncmon.llm")

DEFAULT_BASE_URL = "https://tokenhub.tencentmaas.com/v1"
DEFAULT_MODEL = "deepseek-v3.2"
DEFAULT_TIMEOUT = 60
DEFAULT_MAX_TOKENS = 1200


class LLMClient:
    """TokenHub chat/completions 客户端。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = "",
        model: str = "",
        timeout: int = DEFAULT_TIMEOUT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = 0.5,
        proxy: str = "",
    ):
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self.model = (model or DEFAULT_MODEL).strip()
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.proxy = proxy or ""
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def chat(
        self,
        messages: list[dict],
        model: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: int | None = None,
        retries: int = 2,
    ) -> str | None:
        """对话补全。成功返回回答文本，失败返回 None（错误记在 last_error）。

        兼容推理型模型：content 为空时自动取 reasoning_content。
        """
        if not self.enabled:
            self.last_error = "未配置大模型 API Key"
            return None

        payload = {
            "model": model or self.model,
            "messages": messages,
            "max_tokens": max_tokens if max_tokens is not None else self.max_tokens,
            "temperature": temperature if temperature is not None else self.temperature,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}/chat/completions"
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None

        last_exc = None
        for attempt in range(1, retries + 1):
            try:
                started = time.time()
                resp = requests.post(
                    url, json=payload, headers=headers,
                    timeout=timeout or self.timeout, proxies=proxies,
                )
                if resp.status_code != 200:
                    # 4xx 是请求本身的问题，重试意义不大
                    if 400 <= resp.status_code < 500 and resp.status_code != 429:
                        self.last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                        log.error("LLM 接口 %s", self.last_error)
                        return None
                    last_exc = f"HTTP {resp.status_code}: {resp.text[:200]}"
                else:
                    data = resp.json()
                    choice = (data.get("choices") or [{}])[0]
                    msg = choice.get("message") or {}
                    content = (msg.get("content") or "").strip()
                    if not content:
                        # 推理型模型：正文可能只在 reasoning_content 里
                        content = (msg.get("reasoning_content") or "").strip()
                    if content:
                        log.info("LLM 回答完成（%.1fs，%d 字，模型 %s）",
                                 time.time() - started, len(content), payload["model"])
                        return content
                    finish = choice.get("finish_reason")
                    self.last_error = f"模型未返回内容（finish_reason={finish}）"
                    log.error("LLM 接口 %s", self.last_error)
                    return None
            except requests.Timeout:
                last_exc = "请求超时"
            except Exception as exc:
                last_exc = f"{type(exc).__name__}: {exc}"
            log.warning("LLM 调用失败（第 %d/%d 次）：%s", attempt, retries, last_exc)
            if attempt < retries:
                time.sleep(2 * attempt)

        self.last_error = str(last_exc or "未知错误")
        return None


# ---------------------------------------------------------------------------
# 进程内单例（机器人每次 @提问 都要用，避免重复建连）
# ---------------------------------------------------------------------------
_shared: LLMClient | None = None
_lock = threading.Lock()


def get_llm(cfg: dict) -> LLMClient:
    """根据 config.json 的 llm 段取共享客户端。"""
    global _shared
    lcfg = (cfg or {}).get("llm", {})
    with _lock:
        if _shared is None:
            _shared = LLMClient(
                api_key=lcfg.get("api_key", ""),
                base_url=lcfg.get("base_url", ""),
                model=lcfg.get("model", ""),
                timeout=int(lcfg.get("timeout", 60)),
                max_tokens=int(lcfg.get("max_tokens", 1200)),
                temperature=float(lcfg.get("temperature", 0.5)),
            )
        return _shared
