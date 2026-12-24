"""Multi-provider LLM client & factory (DeepSeek, OpenCode Go, Gemini, plus Custom/reserved).

Zero third-party dependencies (pure Python stdlib urllib).
Key decoupling guarantees:
- Unified `LLMClient` Protocol returning normalized `LLMResponse`.
- Per-provider payload sanitization: strips DeepSeek-only `reasoning_content` / `thinking`
  when calling Gemini, OpenCode Go, or Custom endpoints so mid-session provider switching never 400s.
- OpenCode Go compliance: sends custom `User-Agent: pkm-agent/<version>` and stable `x-opencode-session`.
- `register_llm_provider()` extension hook reserved for future non-OpenAI native adapters.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
import time
from typing import Any, Callable, Protocol
import urllib.error
import urllib.request

from pkm_agent import __version__
from pkm_agent.models import LLMResponse, ToolCall, ToolSpec


CLIENT_USER_AGENT = f"pkm-agent/{__version__}"
_RETRYABLE_HTTP_STATUS = {429, 502, 503, 504}


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    name: str
    label: str
    default_base_url: str
    default_model: str
    env_api_key: str
    env_base_url: str = ""
    supports_thinking: bool = False
    keep_reasoning_content: bool = False
    send_opencode_session: bool = False
    require_api_key: bool = True


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "deepseek": ProviderPreset(
        name="deepseek",
        label="DeepSeek",
        default_base_url="https://api.deepseek.com",
        default_model="deepseek-flash",
        env_api_key="DEEPSEEK_API_KEY",
        env_base_url="DEEPSEEK_BASE_URL",
        supports_thinking=True,
        keep_reasoning_content=True,
        require_api_key=True,
    ),
    "opencode-go": ProviderPreset(
        name="opencode-go",
        label="OpenCode Go",
        default_base_url="https://opencode.ai/inference/go/v1",
        default_model="kimi-k3",
        env_api_key="OPENCODE_API_KEY",
        env_base_url="OPENCODE_BASE_URL",
        supports_thinking=False,
        keep_reasoning_content=False,
        send_opencode_session=True,
        require_api_key=True,
    ),
    "gemini": ProviderPreset(
        name="gemini",
        label="Google Gemini",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash",
        env_api_key="GEMINI_API_KEY",
        env_base_url="GEMINI_BASE_URL",
        supports_thinking=False,
        keep_reasoning_content=False,
        require_api_key=True,
    ),
    "custom": ProviderPreset(
        name="custom",
        label="Custom (OpenAI 兼容 / 预留)",
        default_base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
        env_api_key="OPENAI_API_KEY",
        env_base_url="OPENAI_BASE_URL",
        supports_thinking=False,
        keep_reasoning_content=False,
        require_api_key=False,
    ),
}

# Backwards-compatible alias
PROVIDER_ALIASES: dict[str, str] = {
    "openai": "custom",
    "opencode": "opencode-go",
}

ProviderName = str


class LLMClient(Protocol):
    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        session_id: str = "",
    ) -> LLMResponse: ...


def normalize_provider_name(provider: str) -> str:
    raw = (provider or "auto").strip().lower()
    if raw == "auto":
        if os.environ.get("OPENCODE_API_KEY") and not os.environ.get("DEEPSEEK_API_KEY"):
            return "opencode-go"
        if os.environ.get("GEMINI_API_KEY") and not os.environ.get("DEEPSEEK_API_KEY"):
            return "gemini"
        if os.environ.get("DEEPSEEK_API_KEY") or "deepseek.com" in os.environ.get("OPENAI_BASE_URL", ""):
            return "deepseek"
        return "custom"
    return PROVIDER_ALIASES.get(raw, raw)


def list_provider_presets() -> list[dict[str, str]]:
    return [
        {
            "id": p.name,
            "label": p.label,
            "default_base_url": p.default_base_url,
            "default_model": p.default_model,
        }
        for p in PROVIDER_PRESETS.values()
    ]


class OpenAICompatLLMClient:
    """Zero-dependency OpenAI-compatible Chat Completions client.

    Natively handles DeepSeek, OpenCode Go, Google Gemini (OpenAI-compat endpoint),
    and any future OpenAI-compatible Custom/local gateway (e.g. Ollama/vLLM).
    """

    def __init__(
        self,
        provider: ProviderName = "auto",
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        thinking: bool | None = None,
        max_tokens: int = 8192,
        timeout: float = 120.0,
    ) -> None:
        resolved = normalize_provider_name(provider)
        preset = PROVIDER_PRESETS.get(resolved, PROVIDER_PRESETS["custom"])
        self.provider = resolved
        self.preset = preset
        self.thinking = thinking if thinking is not None else preset.supports_thinking
        self.max_tokens = max_tokens
        self.timeout = timeout

        env_key = os.environ.get(preset.env_api_key, "")
        if not env_key and resolved == "deepseek":
            env_key = os.environ.get("OPENAI_API_KEY", "")
        self.api_key = (api_key if api_key is not None else env_key).strip()

        env_url = os.environ.get(preset.env_base_url, "") if preset.env_base_url else ""
        self.base_url = (base_url or env_url or preset.default_base_url).rstrip("/")
        env_model = os.environ.get("PKM_MODEL", "") if (provider or "auto").strip().lower() == "auto" else ""
        self.model = (model or env_model or preset.default_model).strip()

        if preset.require_api_key and not self.api_key:
            raise ValueError(f"{preset.env_api_key} is required for provider='{resolved}' (or use --demo).")

    def _sanitize_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Strip provider-specific fields (e.g. reasoning_content) when not supported by target provider."""
        if self.preset.keep_reasoning_content:
            return messages
        cleaned: list[dict[str, Any]] = []
        for msg in messages:
            if "reasoning_content" in msg:
                m = dict(msg)
                m.pop("reasoning_content", None)
                cleaned.append(m)
            else:
                cleaned.append(msg)
        return cleaned

    def build_headers(self, session_id: str = "") -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": CLIENT_USER_AGENT,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.preset.send_opencode_session and session_id.strip():
            headers["x-opencode-session"] = session_id.strip()
        return headers

    def build_payload(self, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._sanitize_messages(messages),
            "max_tokens": self.max_tokens,
        }
        if self.preset.supports_thinking:
            payload["thinking"] = {"type": "enabled" if self.thinking else "disabled"}
            if not self.thinking:
                payload["temperature"] = 0.2
        else:
            payload["temperature"] = 0.2

        if tools:
            payload["tools"] = [t.to_openai_tool() for t in tools]
            payload["tool_choice"] = "auto"
        return payload

    @staticmethod
    def parse_raw_response(raw_body: str) -> LLMResponse:
        # DeepSeek non-streaming endpoints may prepend keep-alive blank lines while queued
        cleaned = raw_body.strip()
        if not cleaned:
            raise RuntimeError("LLM returned an empty response body.")
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"LLM returned invalid JSON: {exc}: {cleaned[:300]}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"LLM returned unexpected JSON type: {type(data).__name__}")
        if data.get("error"):
            raise RuntimeError(f"LLM API error payload: {data['error']}")
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict) or not isinstance(choices[0].get("message"), dict):
            raise RuntimeError(f"LLM response missing valid choices[0].message: {cleaned[:300]}")
        choice = choices[0]["message"]
        usage = data.get("usage") or {}

        parsed_calls: list[ToolCall] = []
        for tc in choice.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, str):
                stripped_args = raw_args.strip()
                if not stripped_args:
                    args: dict[str, Any] = {}
                else:
                    try:
                        decoded = json.loads(stripped_args)
                        args = decoded if isinstance(decoded, dict) else {"_raw_arguments": raw_args}
                    except json.JSONDecodeError:
                        args = {"_raw_arguments": raw_args}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {"_raw_arguments": str(raw_args)}
            parsed_calls.append(ToolCall(id=str(tc.get("id") or ""), name=str(fn.get("name") or ""), arguments=args))

        details = usage.get("prompt_tokens_details") or {}
        cache_hits = int(usage.get("prompt_cache_hit_tokens") or details.get("cached_tokens") or 0)

        return LLMResponse(
            content=choice.get("content") or "",
            tool_calls=parsed_calls,
            reasoning_content=choice.get("reasoning_content"),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            cache_hit_tokens=cache_hits,
        )

    def _sync_post(self, payload: dict[str, Any], session_id: str = "", max_retries: int = 2) -> str:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = self.build_headers(session_id=session_id)
        for attempt in range(max_retries + 1):
            req = urllib.request.Request(
                url=f"{self.base_url}/chat/completions",
                data=body,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if exc.code in _RETRYABLE_HTTP_STATUS and attempt < max_retries:
                    retry_after = 0.0
                    try:
                        hdr_val = exc.headers.get("Retry-After") if exc.headers else None
                        if hdr_val:
                            retry_after = min(10.0, max(0.0, float(hdr_val)))
                    except (TypeError, ValueError):
                        retry_after = 0.0
                    time.sleep(retry_after or (0.5 * (2**attempt)))
                    continue
                raise RuntimeError(f"LLM HTTP {exc.code} ({self.provider}/{self.model}): {detail}") from exc
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt < max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue
                raise
        raise RuntimeError(f"LLM request exhausted retries ({self.provider}/{self.model})")

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        session_id: str = "",
    ) -> LLMResponse:
        payload = self.build_payload(messages, tools)
        raw_body = await asyncio.to_thread(self._sync_post, payload, session_id)
        return self.parse_raw_response(raw_body)


def fetch_provider_models(
    provider: str,
    api_key: str = "",
    base_url: str = "",
    timeout: float = 10.0,
) -> list[str]:
    """Fetch live available model IDs from `<base_url>/models` (works for OpenCode Go, DeepSeek, Gemini, Custom)."""
    resolved = normalize_provider_name(provider)
    preset = PROVIDER_PRESETS.get(resolved, PROVIDER_PRESETS["custom"])
    env_url = os.environ.get(preset.env_base_url, "") if preset.env_base_url else ""
    url = f"{(base_url or env_url or preset.default_base_url).rstrip('/')}/models"
    headers = {"User-Agent": CLIENT_USER_AGENT}
    effective_key = (api_key or os.environ.get(preset.env_api_key, "")).strip()
    if effective_key:
        headers["Authorization"] = f"Bearer {effective_key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    items = data.get("data") if isinstance(data, dict) else []
    models = [str(m.get("id")) for m in (items or []) if isinstance(m, dict) and m.get("id")]
    return sorted(set(models))


class DemoMockLLMClient:
    """Offline mock LLM simulating thinking-mode + 3-step MCP ReAct trajectory."""

    def __init__(self) -> None:
        self._turn = 0

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        session_id: str = "",
    ) -> LLMResponse:
        self._turn += 1
        user_goal = next((m["content"] for m in messages if m["role"] == "user"), "")

        if self._turn == 1:
            return LLMResponse(
                content="先检索本地知识库，定位与目标最相关的笔记。",
                reasoning_content="用户询问上下文工程设计要点，应先调用 search_notes 检索相关笔记。",
                tool_calls=[
                    ToolCall(id="call_1", name="search_notes", arguments={"query": "上下文工程", "top_k": 5})
                ],
                prompt_tokens=320,
                completion_tokens=45,
                cache_hit_tokens=0,
            )

        if self._turn == 2:
            return LLMResponse(
                content="命中了 `research/context_engineering.md`，读取完整原文以核对细节。",
                reasoning_content="检索结果已返回候选路径，必须调用 read_note 核对全文避免断章取义。",
                tool_calls=[
                    ToolCall(
                        id="call_2",
                        name="read_note",
                        arguments={"rel_path": "research/context_engineering.md"},
                    )
                ],
                prompt_tokens=510,
                completion_tokens=38,
                cache_hit_tokens=256,
            )

        last_tool_text = next((m["content"] for m in reversed(messages) if m["role"] == "tool"), "")
        return LLMResponse(
            content=(
                f"基于本地知识库原文（来源：`research/context_engineering.md`），针对你的问题“{user_goal}”，"
                "上下文工程的核心要点有 4 项：\n"
                "1. **静态前缀稳定**：保持 System Prompt 与工具 Schema 字节级不变以复用 KV Cache。\n"
                "2. **大输出落盘截断**：超长工具返回自动写入临时文件，仅暴露预览与路径。\n"
                "3. **渐进式披露**：领域规范放进 `skills/*/SKILL.md` 按需加载。\n"
                "4. **会话压缩（Compaction）**：接近窗口阈值时将早期探索压缩为结构化摘要。\n"
                f"\n（本次离线演示已完整核对原文，字符数：{len(last_tool_text)}）"
            ),
            reasoning_content="已读完原文，整理 4 条核心要点并标注来源路径。",
            tool_calls=[],
            prompt_tokens=780,
            completion_tokens=160,
            cache_hit_tokens=512,
        )


# Extension registry reserved for future non-OpenAI native provider adapters (e.g. native Anthropic)
_CUSTOM_PROVIDER_FACTORIES: dict[str, Callable[..., LLMClient]] = {}


def register_llm_provider(name: str, factory: Callable[..., LLMClient]) -> None:
    """Register a custom LLMClient adapter factory by provider name."""
    _CUSTOM_PROVIDER_FACTORIES[name.strip().lower()] = factory


def create_llm_client(
    provider: str = "demo",
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    thinking: bool | None = None,
    max_tokens: int = 8192,
    timeout: float = 120.0,
) -> LLMClient:
    """Factory creating an LLMClient for demo, DeepSeek, OpenCode Go, Gemini, Custom, or registered adapters."""
    raw = (provider or "demo").strip().lower()
    if raw == "demo":
        return DemoMockLLMClient()
    normalized = normalize_provider_name(raw)
    if normalized in _CUSTOM_PROVIDER_FACTORIES:
        return _CUSTOM_PROVIDER_FACTORIES[normalized](
            provider=raw,
            api_key=api_key,
            base_url=base_url,
            model=model,
            thinking=thinking,
            max_tokens=max_tokens,
            timeout=timeout,
        )
    return OpenAICompatLLMClient(
        provider=raw,
        api_key=api_key,
        base_url=base_url,
        model=model,
        thinking=thinking,
        max_tokens=max_tokens,
        timeout=timeout,
    )
