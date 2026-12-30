r"""
Compatibility Shim (`dora_notifications.py` -> consolidated into `dora_watcher.py`)
-----------------------------------------------------------------------------------
All Dora Read-Before-Clear notification parsing, active-account detection, and
9:00 PM IST Mon–Sat scheduling are consolidated inside `dora_watcher.py` to prevent
duplicate execution paths.
"""

from typing import Any, Optional

import config
import dora_watcher


async def clear_all_dora_notifications_on_page(
    page,
    *,
    dora_url: Optional[str] = None,
    max_items: int = 3000,
    max_duration_sec: float = 420.0,
    rep_name: str = "",
    **_: Any,
) -> dict[str, Any]:
    """Delegates directly to the single consolidated `dora_watcher.run_dora_sweep_on_page` engine."""
    metrics = await dora_watcher.run_dora_sweep_on_page(
        page,
        rep_name=rep_name or config.REP_NAME,
        dora_url=dora_url or config.DORA_NOTIFICATIONS_URL,
        dry_run=config.DORA_DRY_RUN,
        max_items=max_items,
        max_duration_sec=max_duration_sec,
    )
    return {
        "ok": metrics.get("status") in ("OK", "DRY_RUN"),
        "before_unread": metrics.get("unread_before", 0),
        "after_unread": metrics.get("unread_after", 0),
        "marked_count": metrics.get("marked_read_count", 0),
        "rep_name": metrics.get("rep_name", ""),
        **metrics,
    }
