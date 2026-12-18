"""Local update policy and persisted schedule, advanced by successful reports."""

from __future__ import annotations

import logging
import random
from typing import Literal

from pydantic import Field, ValidationError

from client.paths import client_config_path
from protocol.device_status import ClientVersions, ReleaseVersion
from protocol.version import client_version, version_key

logger = logging.getLogger(__name__)


def enabled() -> bool:
    import yaml

    try:
        config = yaml.safe_load(client_config_path().read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        logger.warning("invalid client settings, automatic updates disabled")
        return False
    return config is None or (
        isinstance(config, dict) and config.get("auto_update", True) is True
    )


class UpdateState(ClientVersions):
    pending: ReleaseVersion | None = None
    due_at: int | None = Field(default=None, ge=0, le=253402214400)
    retry_at: int | None = Field(default=None, ge=0, le=253402214400)
    failures: int = Field(default=0, ge=0, le=6)
    last_target: ReleaseVersion | None = None
    last_failure: str | None = Field(default=None, max_length=160)
    last_result: Literal["failed", "started", "success"] | None = None

    @classmethod
    def restore(cls, raw: object) -> UpdateState:
        try:
            return cls.model_validate(raw)
        except ValidationError:
            return cls()

    def schedule(
        self, versions: ClientVersions, installed: str, now: int, managed: bool
    ) -> bool:
        self.recommended, self.min = versions.recommended, versions.min
        target = self.recommended
        if self.last_result == "success":
            if installed != self.last_target:
                logger.warning(
                    "client restart missed applied version %s, backing off",
                    self.last_target,
                )
                self.last_failure = "restarted with a different version"
                self.finish(False, now)
            else:
                self.last_result = self.last_target = self.due_at = None
                self.retry_at = None
                self.failures = 0

        current = version_key(installed) if client_version(installed) else None
        previous = self.pending
        self.pending = None
        if (
            managed
            and current
            and target
            and version_key(target) > current
            and version_key(target)[0] == current[0]
        ):
            self.pending = target

        # Only an idle interval resets jitter. Retry backoff follows the device.
        if not self.pending:
            self.due_at = None
            if previous:
                logger.info("client update cancelled by recommendation or local policy")
            return False
        if self.due_at is None:
            self.due_at = max(now + random.randint(0, 1800), self.retry_at or 0)
        if previous != self.pending:
            logger.info(
                "scheduled client update to %s at %s", self.pending, self.due_at
            )
        return now >= self.due_at

    def begin(self, now: int) -> None:
        # Persist a retry deadline before launching, even if the installer or
        # service is interrupted before it can record the outcome.
        self.last_target = self.pending
        self.last_result = "started"
        self.last_failure = None
        self.failures = min(self.failures + 1, 6)
        self.due_at = self.retry_at = now + self.retry_delay()

    def retry_delay(self) -> int:
        return min(24, 2 ** (self.failures - 1)) * 3600

    def record_failure(self, reason: str) -> None:
        """Store only short, sanitized updater diagnostics."""
        self.last_failure = reason[:160]

    def finish(self, success: bool, now: int) -> None:
        if success:
            self.last_result = "success"
            self.pending = self.due_at = None  # Confirm success after restart.
        else:
            self.last_result = "failed"
            self.due_at = self.retry_at = now + self.retry_delay()
