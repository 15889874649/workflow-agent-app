"""OpenAI 兼容 API 客户端。

- chat：优先流式；流式失败（异常或 HTTP 错误）自动降级为非流式（旧项目验证过的模式）。
- list_models：GET /v1/models，失败抛 APIError，调用方降级为手动填写模型名。
- HTTP 层可注入 transport 以便 mock 测试，签名：
    transport(method, url, headers, json_body, stream) -> TransportResponse
  真实实现优先 httpx，缺失时用标准库 urllib（不支持真流式，整段返回后按一行处理）。
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from .config_loader import ApiProfile


class APIError(RuntimeError):
    pass


@dataclass
class TransportResponse:
    status: int = 200
    json_data: Optional[dict[str, Any]] = None
    stream_lines: list[str] = field(default_factory=list)


Transport = Callable[..., TransportResponse]


def _urllib_transport(method, url, headers, json_body, stream, timeout=60):
    data = None
    hdrs = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as e:  # type: ignore[attr-defined]
        body = e.read().decode("utf-8", errors="replace")
        status = e.code
    if stream:
        return TransportResponse(status=status, stream_lines=body.splitlines())
    try:
        return TransportResponse(status=status, json_data=json.loads(body) if body else {})
    except Exception:
        return TransportResponse(status=status, json_data={"raw": body})


def _httpx_transport(method, url, headers, json_body, stream, timeout=60):
    import httpx  # 延迟导入，缺失时上层降级 urllib

    if stream:
        lines: list[str] = []
        with httpx.Client(timeout=timeout) as client:
            with client.stream(method, url, headers=headers, json=json_body) as resp:
                status = resp.status_code
                if status >= 400:
                    resp.read()
                    return TransportResponse(status=status, stream_lines=[])
                for line in resp.iter_lines():
                    if line:
                        lines.append(line)
        return TransportResponse(status=status, stream_lines=lines)
    with httpx.Client(timeout=timeout) as client:
        resp = client.request(method, url, headers=headers, json=json_body)
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text}
        return TransportResponse(status=resp.status_code, json_data=data)


def default_transport(method, url, headers, json_body, stream, timeout=60):
    try:
        return _httpx_transport(method, url, headers, json_body, stream, timeout)
    except ImportError:
        return _urllib_transport(method, url, headers, json_body, stream, timeout)


class OpenAICompatibleClient:
    def __init__(self, profile: ApiProfile, transport: Optional[Transport] = None):
        if profile.protocol != "openai_compatible":
            raise APIError(f"暂不支持的协议类型: {profile.protocol}")
        self.profile = profile
        self.transport = transport or default_transport

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = self.profile.resolve_api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _call(self, method, path, json_body=None, stream=False) -> TransportResponse:
        url = f"{self.profile.base_url}{path}"
        return self.transport(method, url, self._headers(), json_body, stream,
                              timeout=self.profile.timeout_seconds)

    # ---------- 模型列表 ----------
    def list_models(self) -> list[str]:
        resp = self._call("GET", "/models")
        if resp.status >= 400 or not resp.json_data:
            raise APIError(f"拉取模型列表失败（HTTP {resp.status}），请手动填写模型名")
        data = resp.json_data.get("data") or []
        return [str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")]

    # ---------- 对话 ----------
    @staticmethod
    def _body(messages, model, stream, params) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": stream}
        for k, v in (params or {}).items():
            if k not in body:  # 生成参数透传，但不得覆盖协议字段
                body[k] = v
        return body

    def _chat_once(self, messages, model, params=None) -> str:
        resp = self._call("POST", "/chat/completions",
                          self._body(messages, model, False, params))
        if resp.status >= 400 or not resp.json_data:
            raise APIError(f"对话请求失败（HTTP {resp.status}）")
        choices = resp.json_data.get("choices") or []
        if not choices:
            raise APIError("对话响应缺少 choices")
        return (choices[0].get("message") or {}).get("content", "") or ""

    def _chat_stream(self, messages, model, params=None) -> str:
        resp = self._call("POST", "/chat/completions",
                          self._body(messages, model, True, params),
                          stream=True)
        if resp.status >= 400:
            raise APIError(f"流式请求失败（HTTP {resp.status}）")
        parts: list[str] = []
        for line in resp.stream_lines:
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
            except Exception:
                continue
            choices = chunk.get("choices") or []
            if choices:
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    parts.append(delta)
        if not parts:
            raise APIError("流式响应为空")
        return "".join(parts)

    def chat_text(self, messages: list[dict[str, str]], model: str | None = None,
                  stream: bool = True, params: dict[str, Any] | None = None) -> str:
        """返回助手文本。stream=True 时先流式，失败自动降级非流式。

        params 是生成参数透传（如 temperature / max_tokens），合并进请求体，
        但覆盖不了 model / messages / stream 三个协议字段。
        """
        model = model or self.profile.default_model
        if not model:
            raise APIError("未指定模型且 profile 没有 default_model")
        if stream:
            try:
                return self._chat_stream(messages, model, params)
            except Exception:
                return self._chat_once(messages, model, params)
        return self._chat_once(messages, model, params)


def make_mock_transport(stream_should_fail: bool = False,
                        reply_prefix: str = "MOCK回复",
                        responder=None) -> Transport:
    """给 demo / selftest 用的假 transport：不发任何真实请求。

    responder 可选：responder(messages) -> str | None。返回字符串时用它当回复
    （流式则整段作一个分片），返回 None 时走默认的固定回复。用于按提示词内容
    区分回复的演示/测试场景（如复核 Agent 要回 JSON）。
    """
    def transport(method, url, headers, json_body, stream, timeout=60):
        if url.endswith("/models"):
            return TransportResponse(status=200, json_data={
                "data": [{"id": "mock-model-1"}, {"id": "mock-model-2"}]})
        if url.endswith("/chat/completions"):
            custom = responder((json_body or {}).get("messages") or []) \
                if responder else None
            if custom is not None:
                if stream:
                    if stream_should_fail:
                        return TransportResponse(status=500, stream_lines=[])
                    chunk = {"choices": [{"delta": {"content": custom}}]}
                    return TransportResponse(status=200, stream_lines=[
                        f"data: {json.dumps(chunk, ensure_ascii=False)}",
                        "data: [DONE]"])
                return TransportResponse(status=200, json_data={
                    "choices": [{"message": {"content": custom}}]})
            if stream:
                if stream_should_fail:
                    return TransportResponse(status=500, stream_lines=[])
                chunks = [
                    {"choices": [{"delta": {"content": reply_prefix + "："}}]},
                    {"choices": [{"delta": {"content": "已按要求完成本步。"}}]},
                ]
                lines = [f"data: {json.dumps(c, ensure_ascii=False)}" for c in chunks]
                lines.append("data: [DONE]")
                return TransportResponse(status=200, stream_lines=lines)
            return TransportResponse(status=200, json_data={
                "choices": [{"message": {"content": f"{reply_prefix}（非流式）：已按要求完成本步。"}}]})
        return TransportResponse(status=404, json_data={})
    return transport
