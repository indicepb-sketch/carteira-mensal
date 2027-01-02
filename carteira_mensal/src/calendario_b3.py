"""Ultimo pregao do mes, descontando os feriados da B3 listados em config/feriados_b3.json."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

HOLIDAYS_PATH = Path(__file__).resolve().parents[1] / "config" / "feriados_b3.json"


def last_trading_day(year: int, month: int) -> pd.Timestamp:
    """Ultimo dia de semana do mes que nao e feriado da B3; ano sem feriados cadastrados usa so os dias de semana."""
    first = pd.Timestamp(year=year, month=month, day=1)
    days = pd.bdate_range(first, first + pd.offsets.MonthEnd(0))
    try:
        holidays = pd.to_datetime(json.loads(HOLIDAYS_PATH.read_text(encoding="utf-8"))["datas"])
    except (OSError, ValueError, KeyError):
        holidays = pd.DatetimeIndex([])
    return days[~days.isin(holidays)][-1].normalize()
