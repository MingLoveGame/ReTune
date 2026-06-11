from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class ChatClient(Protocol):
    def chat(self, system: str, prompt: str) -> str:
        ...


@dataclass
class XinferenceChatClient:
    model_uid: str
    endpoint: str = "http://127.0.0.1:9997"

    def __post_init__(self) -> None:
        self._model = None

    def chat(self, system: str, prompt: str) -> str:
        try:
            from xinference.client import RESTfulClient
        except ImportError as exc:
            raise RuntimeError("Install xinference to use XinferenceChatClient") from exc

        if self._model is None:
            client = RESTfulClient(self.endpoint)
            self._model = client.get_model(model_uid=self.model_uid)
        response = self._model.chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ]
        )
        return response["choices"][0]["message"]["content"]

