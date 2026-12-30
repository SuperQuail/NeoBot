"""为 NeoBot 应用代码提供统一的时间辅助函数。

应用代码应使用本模块获取墙钟时间，使提示词、定时任务、
调试记录和运行期过期检查共享相同的时区与格式假设。
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, time as dtime, timedelta, timezone

from lunarcalendar import Converter, Lunar, Solar
from neobot_contracts.time_context import now_utc as _contract_now_utc


LOCAL_TIMEZONE = timezone(timedelta(hours=8), "Asia/Hong_Kong")
WEEKDAY_NAMES = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

# lunarcalendar 0.0.9 将这两个大月的初一推迟了一天，次月初一正确。
# 香港天文台公历与农历对照表 https://www.hko.gov.hk/tc/gts/time/calendar/text/files/T2089c.txt
# https://www.hko.gov.hk/tc/gts/time/calendar/text/files/T2097c.txt
_LUNAR_MONTH_CORRECTIONS = {
    2089: (date(2089, 9, 4), 8),
    2097: (date(2097, 8, 7), 7),
}

#: 规范 IANA 时区名（``Area/Location``）形状；``UTC`` 单独放行。与 DSH
#: ``time-context/request-zone`` 的校验同形：非此形状的 tzname 视为「拿不到时区名」。
_IANA_TIME_ZONE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+.-]*(?:/[A-Za-z0-9_+.-]+)+$")

#: 经过时长的基线措辞（与 DSH time-context 的两种 step 语义一一对应）。
ELAPSED_BASELINE_MESSAGE = "model-visible message"
ELAPSED_BASELINE_STEP = "step context"


class LunarStr:
    months = ["正月", "二月", "三月", "四月", "五月", "六月", "七月", "八月", "九月", "十月", "十一月", "十二月"]
    days = [
        "初一", "初二", "初三", "初四", "初五", "初六", "初七", "初八", "初九", "初十",
        "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九", "二十",
        "廿一", "廿二", "廿三", "廿四", "廿五", "廿六", "廿七", "廿八", "廿九", "三十",
    ]

    @classmethod
    def from_year_month_day(cls, year: int, month: int, day: int) -> "LunarStr":
        solar = Solar(year, month, day)
        if correction := _LUNAR_MONTH_CORRECTIONS.get(year):
            start, lunar_month = correction
            offset = (solar.to_date() - start).days
            if 0 <= offset < 30:
                # 库的反向校验使用同一份错误月表，会拒绝这两个月的三十。
                return cls(Lunar(year, lunar_month, offset + 1, check=False))
        return cls(Converter.Solar2Lunar(solar))

    def __repr__(self) -> str:
        return f"LunarStr(year={self.year}, month={self.month}, day={self.day})"

    def __init__(self, lunar) -> None:
        self.year = lunar.year
        self.month = lunar.month
        self.day = lunar.day
        try:
            self.month_str = self.months[lunar.month - 1]
            self.day_str = self.days[lunar.day - 1]
        except IndexError as exc:
            raise ValueError("月份或日期超出有效范围！") from exc
        if lunar.isleap:
            self.month_str = "闰" + self.month_str

    def get_calendar_date_str(self) -> str:
        if self.day == 1:
            return self.month_str
        return self.day_str

    def get_date_str(self) -> str:
        return self.month_str + self.day_str


def now_utc() -> datetime:
    return _contract_now_utc()


def now_local() -> datetime:
    return datetime.now(LOCAL_TIMEZONE)


def today_local() -> date:
    return now_local().date()


def epoch_seconds() -> float:
    return time.time()


def epoch_seconds_int() -> int:
    return int(epoch_seconds())


def from_epoch_seconds(timestamp: int | float) -> datetime:
    return datetime.fromtimestamp(timestamp, LOCAL_TIMEZONE)


def monotonic_seconds() -> float:
    return time.monotonic()


def filename_timestamp() -> str:
    return now_local().strftime("%Y%m%d_%H%M%S")


def to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=LOCAL_TIMEZONE).astimezone(timezone.utc)
    return value.astimezone(timezone.utc)


def to_local(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=LOCAL_TIMEZONE)
    return value.astimezone(LOCAL_TIMEZONE)


def combine_local(day: date, clock: dtime) -> datetime:
    return datetime.combine(day, clock).replace(tzinfo=LOCAL_TIMEZONE)


def lunar_date_text(day: date | None = None) -> str:
    target = day or today_local()
    return LunarStr.from_year_month_day(target.year, target.month, target.day).get_date_str()


# ── 模型可见时间上下文（参考 DSH time-context 的设计） ────────────────────────
#
# DSH 把「时间读数」做成**持久化进历史**的 user 上下文，而不是每轮重算的临时取值：
#   Time sampled while preparing turn 1, step 1: 2026-12-14T21:30:05+08:00[Asia/Hong_Kong]
#   Local time zone for this conversation: Asia/Hong_Kong. Interpret otherwise-...
#   Elapsed since the preceding model-visible message: 12m 3s.
# 三段信息缺一不可：绝对时刻（带偏移 + IANA 名）决定「现在几点」、时区说明决定
# 「别人说的 9 点按哪个时区理解」、经过时长决定「距上一条消息过了多久」。
# 只给日期/时间（旧实现）模型看不出时间在推进，长工具循环后尤其明显。


def time_zone_name(moment: datetime | None = None) -> str | None:
    """返回该时刻的 IANA 时区名（如 ``Asia/Hong_Kong``）；拿不到时返回 None。

    依次尝试 tzinfo.key（zoneinfo）/ tzinfo.zone（pytz）/ tzname()，只接受形如
    ``Area/Location`` 的规范名或 ``UTC``；其它（如 ``CST``、``UTC+08:00``）一律视为
    「拿不到 IANA 名」，由调用方退回 UTC 偏移名。
    """
    current = to_local(moment) if moment is not None else now_local()
    tzinfo = current.tzinfo
    if tzinfo is None:
        return None
    for candidate in (
        getattr(tzinfo, "key", None),
        getattr(tzinfo, "zone", None),
        tzinfo.tzname(current),
    ):
        if isinstance(candidate, str) and (
            candidate == "UTC" or _IANA_TIME_ZONE_RE.match(candidate)
        ):
            return candidate
    return None


def utc_offset_label(moment: datetime | None = None) -> str:
    """UTC 偏移名（没有 IANA 名时的兜底标签）：``UTC+08:00`` / ``UTC-05:30``。"""
    current = to_local(moment) if moment is not None else now_local()
    total = int((current.utcoffset() or timedelta(0)).total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"UTC{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def _offset_suffix(moment: datetime) -> str:
    """ISO 时间戳里的偏移后缀：``+08:00``。"""
    total = int((moment.utcoffset() or timedelta(0)).total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def format_iso_timestamp(moment: datetime | None = None) -> str:
    """DSH 风格 ISO 时间戳：``2026-12-14T21:30:05+08:00[Asia/Hong_Kong]``。

    拿不到 IANA 时区名时方括号里放 UTC 偏移名（``[UTC+08:00]``），绝不留空：
    模型需要知道读到的时刻属于哪个时区。
    """
    current = to_local(moment) if moment is not None else now_local()
    zone = time_zone_name(current) or utc_offset_label(current)
    stamp = current.strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}{_offset_suffix(current)}[{zone}]"


def format_elapsed(seconds: float | int | None) -> str:
    """把秒数格式化为紧凑的 ``Xd Xh Xm Xs``（如 ``12m 3s``、``1d 2h``）。

    负值、None 一律钳到 0（时钟回拨时不能写出负数时长）；秒数总是出现，
    其余单位只在非零时出现。
    """
    if seconds is None:
        seconds = 0
    remaining = int(max(0.0, float(seconds)))
    days, remaining = divmod(remaining, 86_400)
    hours, remaining = divmod(remaining, 3_600)
    minutes, secs = divmod(remaining, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def elapsed_since(baseline: float | None, now: float | None = None) -> float | None:
    """距离基线时刻的经过秒数；没有基线返回 None（表示 ``unavailable``）。

    时钟回拨（``now < baseline``）钳到 0，不写负数时长。
    """
    if baseline is None:
        return None
    current = epoch_seconds() if now is None else float(now)
    return max(0.0, current - float(baseline))


def time_zone_policy_line(moment: datetime | None = None) -> str:
    """时区说明行（DSH ``renderBrowserTimeZoneContext`` 的会话版）。

    有时区名时告诉模型「没写时区的日期时间都按这个时区理解」；拿不到时区名时
    明确写 unavailable 并要求模型向用户澄清，不能默认猜一个时区。
    """
    zone = time_zone_name(moment)
    if zone:
        return (
            f"Local time zone for this conversation: {zone}. "
            "Interpret otherwise-unqualified dates and times in this zone."
        )
    return (
        "Local time zone for this conversation: unavailable. "
        "Ask the user to clarify otherwise-unqualified dates and times."
    )


def get_current_time_values(moment: datetime | None = None) -> dict[str, str]:
    """返回当前时间的各字段值,供提示词模板按需拼装(与整句版本同源)。

    键与提示词模板占位符一一对应:
        current_time     完整句子(与 get_current_time_and_lunar_date 同源,兼容旧模板)
        current_datetime 原始时间戳 YYYY-MM-DD HH:MM:SS
        current_date     日期 YYYY-MM-DD
        current_weekday  星期X
        lunar_date       农历日期
        timezone         时区名
        time_iso         DSH 风格 ISO 时间戳(带偏移 + IANA 时区名)
        time_zone        时区名,拿不到时退化为 UTC 偏移名
        time_zone_policy 时区说明行(拿不到时区时写 unavailable)
        time_turn/step   回合/步序号;这里的默认值只在「没有管线状态」的静态渲染
                         路径(面板预览 / builder 兼容 API)下生效
        time_elapsed     经过时长;静态路径下为 unavailable
        time_elapsed_baseline 经过时长的基线措辞
    """
    current = to_local(moment or now_local())
    values = {
        "current_datetime": current.strftime("%Y-%m-%d %H:%M:%S"),
        "current_date": current.strftime("%Y-%m-%d"),
        "current_weekday": WEEKDAY_NAMES[current.weekday()],
        "lunar_date": lunar_date_text(current.date()),
        "timezone": current.tzname() or str(LOCAL_TIMEZONE),
        "time_iso": format_iso_timestamp(current),
        "time_zone": time_zone_name(current) or utc_offset_label(current),
        "time_zone_policy": time_zone_policy_line(current),
        "time_turn": "1",
        "time_step": "1",
        "time_elapsed": "unavailable",
        "time_elapsed_baseline": ELAPSED_BASELINE_MESSAGE,
    }
    values["current_time"] = (
        f"现在的时间是{values['current_datetime']},{values['current_weekday']}."
        f"农历日期是{values['lunar_date']}"
    )
    return values


def time_context_values(
    *,
    turn: int,
    step: int,
    elapsed_seconds: float | None,
    elapsed_baseline: str = ELAPSED_BASELINE_MESSAGE,
    moment: datetime | None = None,
) -> dict[str, str]:
    """一份 durable 时间上下文的占位符取值（DSH time-context 语义）。

    ``elapsed_seconds`` 为 None 表示没有基线，渲染成 ``unavailable``。
    返回值覆盖 :func:`get_current_time_values` 的全部键，因此模板里既可以写
    DSH 的三行，也可以继续用旧的中文占位符（农历 / 星期）。
    """
    current = to_local(moment) if moment is not None else now_local()
    values = dict(get_current_time_values(current))
    values.update(
        {
            "time_turn": str(turn),
            "time_step": str(step),
            "time_elapsed": (
                "unavailable" if elapsed_seconds is None else format_elapsed(elapsed_seconds)
            ),
            "time_elapsed_baseline": elapsed_baseline,
        }
    )
    return values


def get_current_time_and_lunar_date() -> str:
    values = get_current_time_values()
    return (
        f"现在的时间是{values['current_time']},{values['current_weekday']}."
        f"农历日期是{values['lunar_date']}"
    )
