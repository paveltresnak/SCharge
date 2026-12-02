"""Nastavení chování displeje u wallboxu (zámek, podsvícení, noční vypnutí).

Hodnoty drží config entity SCharge; koordinátor je jako jeden retained JSON
publikuje na `<prefix>/cfg`. Displej pole mimo rozsah nahradí výchozí
hodnotou, takže rozsahy entit a firmwaru musí sedět (viz docs/mqtt.md displeje).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields

CFG_VERSION = 1

# (min, max, krok) number entit — shodné s validací ve firmwaru (wb_uicfg.c)
LIMITS: dict[str, tuple[float, float, float]] = {
    "lock_min": (1, 60, 1),
    "hold_s": (0.5, 5, 0.5),
    "bl_on": (10, 100, 1),
    "dim_s": (10, 600, 1),
    "bl_dim": (5, 100, 1),
}


@dataclass
class DisplayConfig:
    lock: bool = True
    lock_min: int = 1
    hold_s: float = 2.0
    bl_on: int = 100
    dim_s: int = 30
    bl_dim: int = 30
    night: bool = True
    off_from: str = "22:00"
    off_to: str = "06:00"

    @classmethod
    def keys(cls) -> set[str]:
        return {f.name for f in fields(cls)}

    def payload(self) -> str:
        data = {"v": CFG_VERSION, **asdict(self)}
        data["hold_s"] = float(data["hold_s"])
        for k in ("lock_min", "bl_on", "dim_s", "bl_dim"):
            data[k] = int(data[k])
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False)
