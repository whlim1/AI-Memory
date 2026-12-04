"""
LM Studio chat completions client for AI Memory Pipeline.

Provides a lightweight wrapper around LM Studio's /v1/chat/completions
endpoint for on-demand summarization and other chat-based tasks.
"""

import logging
import os
import requests
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class LMStudioChatClient:
    """
    Client for LM Studio's chat completions API.

    Uses the /v1/chat/completions endpoint. The model used is determined
    by the SUMMARIZATION_MODEL env var (default: uses whatever model is
    currently loaded in LM Studio).
    """

    def __init__(self, host: str = "localhost", port: int = 1234, model: Optional[str] = None):
        self.host = host
        self.port = port
        self.base_url = f"http://{host}:{port}"
        self.model = model  # None = use whatever is currently loaded
        self.timeout = int(os.getenv("LM_STUDIO_CHAT_TIMEOUT", "60"))

    @staticmethod
    def _strip_thinking(raw_content: str) -> str:
        """Strip reasoning/thinking blocks from model output.

        Handles both Qwen3-style (
</think>

) and Gemma-style (
</think>

Now let me test with a higher max_tokens to see the full summary from qwen3.6:

<tool_call>
<function=shell>
<parameter=command>
$payload = @{
    messages = @(
        @{role="system"; content="You are a summarization assistant. Output ONLY a concise summary of the conversation. No thinking, no explanation."},
        @{role="user"; content="Building a home automation system with Raspberry Pi and Home Assistant. Integrating smart lights, thermostats, and security cameras. Budget is $2000. Prioritize energy efficiency and privacy. Voice control preferred over app. Family of 4 with 2 kids. Concerned about data privacy with cloud solutions."}
    )
    model = "qwen/qwen3.6-35b-a3b"
    temperature = 0.3
    max_tokens = 2048
    stream = $false
} | ConvertTo-Json -Depth 10
$r = Invoke-WebRequest -Uri http://192.168.0.19:1234/v1/chat/completions -Method Post -ContentType "application/json" -Body $payload -UseBasicParsing
$result = $r.Content | ConvertFrom-Json
$content = $result.choices[0].message.content
# Strip thinking blocks
$content = $content -replace '(?s)</think>.*', ''
$content = $content.Trim()
Write-Host "=== qwen3.6-35b-a3b summary (stripped) ==="
Write-Host $content
        """
        Send a chat completion request to LM Studio.

        Args:
            messages: List of {"role": "system"|"user"|"assistant", "content": str}
            temperature: Sampling temperature (default 0.3 for deterministic summaries)
            max_tokens: Maximum tokens in response

        Returns:
            The assistant's response text, or None on failure.
        """
        payload: Dict[str, Any] = {
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if self.model is not None:
            payload["model"] = self.model

        try:
            response = requests.post(
                f"{self.base_url}/v1/chat/completions",
                json=payload,
                timeout=self.timeout,
            )
            if response.status_code != 200:
                logger.warning(
                    "LM Studio chat completions returned %d: %s",
                    response.status_code,
                    response.text[:300],
                )
                return None

            data = response.json()
            raw_content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            content = self._strip_thinking(raw_content)
            logger.info("LM Studio chat completions returned %d chars (raw %d)", len(content), len(raw_content))
            return content

        except requests.RequestException as exc:
            logger.warning("LM Studio chat completions failed: %s", exc)
            return None
        except (KeyError, IndexError, ValueError) as exc:
            logger.warning("Unexpected LM Studio chat completions response: %s", exc)
            return None

    def summarize_session(self, history: List[Dict[str, str]], system_prompt: str = "") -> Optional[str]:
        """
        Generate a summary of session history.

        Args:
            history: List of {"role": str, "content": str} message dicts
            system_prompt: Optional system prompt (default provided)

        Returns:
            Summary text or None on failure.
        """
        if not system_prompt:
            system_prompt = (
                "You are a context summarization assistant. "
                "Your job is to extract key facts, decisions, and context from a conversation "
                "and produce a concise summary that will help future context."
            )

        messages = [{"role": "system", "content": system_prompt}] + history

        result = self.chat(messages, temperature=0.3, max_tokens=1024)
        return result
