"""Keep provider connections inside a bounded, cancellable request window."""
import time
from contextlib import asynccontextmanager

from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError
from pydantic_ai.models.wrapper import WrapperModel


class ScheduledModel(WrapperModel):
    def __init__(self, model, pool, current):
        super().__init__(model)
        self.pool, self.current = pool, current

    @asynccontextmanager
    async def admission(self):
        async with self.pool.slot():
            if not self.current():
                raise ModelAPIError(self.model_name, '推理配置已更改，请重新发起任务。')
            if self.pool.retry_at > time.monotonic():
                raise ModelHTTPError(429, self.model_name, '当前推理服务正在限流，请稍后重试。')
            try:
                yield
            except ModelHTTPError as exc:
                if exc.status_code == 429:
                    self.pool.retry_at = time.monotonic() + 15
                raise

    async def request(self, *args, **kwargs):
        async with self.admission():
            return await self.wrapped.request(*args, **kwargs)

    @asynccontextmanager
    async def request_stream(self, *args, **kwargs):
        async with self.admission():
            async with self.wrapped.request_stream(*args, **kwargs) as response:
                yield response
