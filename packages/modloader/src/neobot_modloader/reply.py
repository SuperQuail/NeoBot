from __future__ import annotations

from pathlib import Path
from typing import Any

from neobot_modloader.message import normalize_message_payload


class Reply:
    def __init__(self, context: Any, event: dict[str, Any]) -> None:
        self._context = context
        self._event = event

    @property
    def event(self) -> dict[str, Any]:
        return self._event

    @staticmethod
    def _record_kwargs(record: bool | None) -> dict[str, Any]:
        # 只在显式指定时传参：兼容只实现旧签名的宿主/测试替身。
        return {} if record is None else {"record": record}

    async def send(self, message: Any, *, record: bool | None = None) -> Any:
        return await self._context.reply(
            self._event,
            normalize_message_payload(message),
            **self._record_kwargs(record),
        )

    async def text(self, value: str, *, record: bool | None = None) -> Any:
        return await self.send(value, record=record)

    async def private(
        self, user_id: int | str, message: Any, *, record: bool | None = None
    ) -> Any:
        return await self._context.send_private(
            user_id,
            normalize_message_payload(message),
            **self._record_kwargs(record),
        )

    async def group(
        self, group_id: int | str, message: Any, *, record: bool | None = None
    ) -> Any:
        return await self._context.send_group(
            group_id,
            normalize_message_payload(message),
            **self._record_kwargs(record),
        )

    async def image(
        self,
        *,
        url: str | None = None,
        file: str | None = None,
        path: Path | str | None = None,
        data: bytes | None = None,
        filename: str | None = None,
        record: bool | None = None,
    ) -> Any:
        if path is not None or data is not None:
            conversation = self._context.conversation_from_event(self._event)
            return await self._context.send_image(
                conversation,
                path=Path(path) if path is not None else None,
                data=data,
                filename=filename,
                **self._record_kwargs(record),
            )
        payload: dict[str, Any] = {}
        if url is not None:
            payload["url"] = url
        if file is not None:
            payload["file"] = file
        return await self.send({"type": "image", "data": payload}, record=record)
