"""Pydantic request models for the prefetch API."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class SeekRequest(BaseModel):
    block: int = Field(
        ...,
        ge=0,
        description="Target block index (0-based, 4 KiB per block). "
        "May equal block_count to move the pointer to EOF.",
    )


class PauseRequest(BaseModel):
    block: Optional[int] = Field(
        default=None,
        ge=0,
        description="Optional exact block index whose prefetch should be "
        "paused. Omit to pause the next prefetch block read that starts.",
    )


class WaitIdleRequest(BaseModel):
    timeout: float = Field(default=5.0, ge=0.0, le=60.0)
    include_orphans: bool = Field(
        default=False,
        description="Also wait for abandoned out-of-range reads to finish "
        "and have their late results discarded.",
    )


class ConfirmRequest(BaseModel):
    receipt: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="取块凭据：/v1/blocks/next 返回的 receipt。"
        "凭据仅在本次服务运行内有效，可乱序确认或重发，同一块只记一次。",
    )


class VerifyIORequest(BaseModel):
    delay_ms: Optional[int] = Field(
        default=None,
        ge=0,
        le=10000,
        description="演示插桩：给每次确认落盘加的人为延迟（毫秒），"
        "用于观察“等确认落盘时仍能取块”。",
    )
    fail_next: Optional[bool] = Field(
        default=None,
        description="演示插桩：武装一次性写入失败——下一次确认落盘报错 500 "
        "且该次确认不计入进度。",
    )
