"""
LM Studio chat completions client for AI Memory Pipeline.

Provides a lightweight wrapper around LM Studio's /v1/chat/completions
endpoint for on-demand summarization and other chat-based tasks.
"""

import logging
import os
import re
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

    # Pre-compiled regex patterns for thinking-block stripping.
    _QWEN3_THINK_PATTERN = re.compile(r'</think>.*?</think>', re.DOTALL)
    _GEMMA_THINK_PATTERN = re.compile(r'<\|channel\|thought\|>.*?<\|end_of_thought\|>', re.DOTALL)

    def __init__(self, host: str = "localhost", port: int = 1234, model: Optional[str] = None):
        self.host = host
        self.port = port
        self.base_url = f"http://{host}:{port}"
        self.model = model  # None = use whatever is currently loaded
        self.timeout = int(os.getenv("LM_STUDIO_CHAT_TIMEOUT", "60"))

    @staticmethod
    def _strip_thinking(raw_content: str) -> Optional[str]:
        """Strip reasoning/thinking blocks from model output.

        Handles Qwen3-style (</think>...</think>) and Gemma-style
        (<|channel|thought|>...<|end_of_thought|>) thinking blocks.

        Returns None if stripping removes all content (indicates a failure
        to produce a usable response).
        """
        content = LMStudioChatClient._QWEN3_THINK_PATTERN.sub('', raw_content)
        content = LMStudioChatClient._GEMMA_THINK_PATTERN.sub('', content)
        stripped = content.strip()
        return stripped if stripped else None

    def chat(self, messages: List[Dict[str, str]], temperature: float = 0.3, max_tokens: int = 1024) -> Optional[str]:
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
            choices = data.get("choices")
            if not choices:
                logger.warning("LM Studio chat completions returned empty choices")
                return None
            raw_content = choices[0].get("message", {}).get("content", "")
            content = self._strip_thinking(raw_content)
            if content is None:
                logger.warning("LM Studio returned content that was fully stripped by thinking-block removal")
                return None
            logger.info("LM Studio chat completions returned %d chars (raw %d)", len(content), len(raw_content))
            return content

        except requests.RequestException as exc:
            logger.warning("LM Studio chat completions failed: %s", exc)
            return None
        except (KeyError, ValueError) as exc:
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
