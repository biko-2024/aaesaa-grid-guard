"""Optional webhook / Telegram notification hook for critical grid incidents.

Disabled by default so local runs never make outbound network calls unless
explicitly configured by an operator. Uses only the Python standard library.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional


def format_incident_message(incident: Dict[str, object], event: str = "OPENED") -> str:
    """Format a concise dispatch message for field technicians."""
    return (
        f"[AAESAA Grid Guard | {event}] {incident['incident_id']} "
        f"{incident['severity']} — {incident['anomaly_type']} on "
        f"{incident['pole_id']} ({incident['corridor']}). "
        f"Latest: {incident['latest_metric']} (z={incident['latest_z_score']}). "
        f"{incident['message']}"
    )


@dataclass
class AlertNotifier:
    """Safe, disabled-by-default notifier for generic webhooks or Telegram."""

    enabled: bool = False
    webhook_url: Optional[str] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    min_severity: str = "CRITICAL"
    timeout_sec: float = 4.0
    history: List[str] = field(default_factory=list)

    _severity_rank = {"MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}

    @classmethod
    def from_env(cls) -> "AlertNotifier":
        """Create a notifier from optional environment variables (off by default)."""
        enabled = os.getenv("GRID_GUARD_NOTIFY_ENABLED", "").strip().lower() in {"1", "true", "yes"}
        return cls(
            enabled=enabled,
            webhook_url=os.getenv("GRID_GUARD_WEBHOOK_URL") or None,
            telegram_bot_token=os.getenv("GRID_GUARD_TELEGRAM_BOT_TOKEN") or None,
            telegram_chat_id=os.getenv("GRID_GUARD_TELEGRAM_CHAT_ID") or None,
            min_severity=os.getenv("GRID_GUARD_NOTIFY_MIN_SEVERITY", "CRITICAL").upper(),
        )

    def _should_send(self, severity: str) -> bool:
        return self._severity_rank.get(severity.upper(), 0) >= self._severity_rank.get(
            self.min_severity.upper(), 3
        )

    def notify(self, incident: Dict[str, object], event: str = "OPENED") -> bool:
        """Record notification and optionally POST to configured endpoint.

        Returns True if an outbound HTTP request succeeded, False otherwise.
        """
        if not self._should_send(str(incident.get("severity", ""))):
            return False

        text = format_incident_message(incident, event=event)
        self.history.append(text)
        if not self.enabled:
            return False

        sent = False
        if self.webhook_url:
            payload = json.dumps({"text": text, "event": event, "incident": incident}).encode("utf-8")
            req = urllib.request.Request(
                self.webhook_url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            sent = self._post(req) or sent

        if self.telegram_bot_token and self.telegram_chat_id:
            url = f"https://api.telegram.org/bot{self.telegram_bot_token}/sendMessage"
            payload = json.dumps({"chat_id": self.telegram_chat_id, "text": text}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            sent = self._post(req) or sent

        return sent

    def send_direct_message(self, chat_id: str, text: str) -> bool:
        """Send a Telegram update back to a citizen reporter when enabled."""
        if not self.enabled or not self.telegram_bot_token or not chat_id:
            return False
        url = f"https://api.telegram.org/bot{self.telegram_bot_token}/sendMessage"
        payload = json.dumps({"chat_id": str(chat_id), "text": text}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return self._post(req)

    def _post(self, request: urllib.request.Request) -> bool:
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_sec) as resp:
                return 200 <= getattr(resp, "status", 0) < 300
        except (urllib.error.URLError, TimeoutError, OSError):
            return False
