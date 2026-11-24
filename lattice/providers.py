"""Real external models for the knowledge oracle (standard library only).

`OpenAICompatOracle` speaks the widely used "chat completions" JSON protocol, so the same class works for
DeepSeek and for many other providers. `DeepSeekOracle` is just the DeepSeek defaults.

Security rules:
  * The API key is read from an environment variable (or passed in code). It is NEVER stored in the repo,
    never logged, and never put in an error message (the gateway records only the error TYPE).
  * The oracle only ever receives what the Gateway lets out. It is stateless: one question, one answer.
  * The answer is untrusted text; the Gateway labels it that way before the agent sees it.
  * No key => constructing the oracle fails immediately (fail closed), instead of failing mid-task.
"""
from __future__ import annotations

import json
import os
import urllib.request

SYSTEM_PROMPT = (
    "You are a general technical reference. Answer the question concisely and accurately. "
    "The question is general by design; do not ask for project details."
)


class OracleError(Exception):
    pass


class OpenAICompatOracle:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        key_env: str = "OPENAI_API_KEY",
        timeout: float = 60,
        max_tokens: int = 800,
        temperature: float = 0.2,
        system_prompt: str = SYSTEM_PROMPT,
    ):
        key = api_key or os.environ.get(key_env, "")
        if not key.strip():
            raise ValueError(f"no API key: set the {key_env} environment variable")
        if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1") and not base_url.startswith("http://localhost"):
            raise ValueError("the provider URL must use https (plain http is only allowed on localhost)")
        self._key = key.strip()
        self.base_url, self.model, self.timeout = base_url.rstrip("/"), model, timeout
        self.max_tokens, self.temperature, self.system_prompt = max_tokens, temperature, system_prompt

    def __repr__(self) -> str:                      # never show the key, even in a debugger or a log line
        return f"{type(self).__name__}(model={self.model!r})"

    def build_payload(self, question: str) -> dict:
        return {
            "model": self.model,
            "messages": [{"role": "system", "content": self.system_prompt}, {"role": "user", "content": question}],
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "stream": False,
        }

    def ask(self, question: str) -> str:
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(self.build_payload(question)).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self._key}"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:     # errors propagate; the key is not in them
            data = json.loads(r.read())
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise OracleError("unexpected response shape") from None
        if not isinstance(text, str) or not text.strip():
            raise OracleError("empty answer")
        return text.strip()


class DeepSeekOracle(OpenAICompatOracle):
    """DeepSeek defaults. Model names change over time, so pass `model=` or set DEEPSEEK_MODEL."""

    def __init__(self, model: str | None = None, api_key: str | None = None, **kw):
        super().__init__(
            base_url=kw.pop("base_url", "https://api.deepseek.com"),
            model=model or os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"),
            api_key=api_key, key_env="DEEPSEEK_API_KEY", **kw,
        )
