"""亚马逊搜索词 CSV 适配层：编码回退、表头别名、数值清洗与新鲜度体检。

失败一律返回 {"ok": False, "error", "fix_hint"}，绝不抛原始异常；非法数值保守按 0 并记 warning。
百分比字段（ctr/cvr/acos）按百分点存（15% → 15.0），roas 是倍数，消费方需自行换算。
最新数据日期距今 >7 天才算 stale（恰好 7 天不算），stale 拒绝实时调价；始终提醒 48h 归因延迟。
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from charset_normalizer import from_bytes

STALE_AFTER_DAYS, ATTRIBUTION_DELAY_HOURS, ZERO_GAP_MIN_DAYS = 7, 48, 2
REMINDER = "近 48h 亚马逊广告归因尚未稳定，勿据此做激进否词；请等归因窗口稳定后再看近两日数据。"
CORE_FIELDS = ("date", "search_term", "clicks", "spend")
NUMERIC_FIELDS = ("impressions", "clicks", "ctr", "cpc", "spend", "orders", "sales", "cvr", "acos", "roas")
TEXT_FIELDS = ("campaign_id", "campaign_name", "ad_group_name", "match_type", "asin", "brand", "targeting")
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("日期", "date", "start date", "report date"),
    "search_term": ("客户搜索词", "搜索词", "customer search term", "search term", "query"),
    "campaign_id": ("广告活动 id", "广告活动id", "campaign id", "campaign_id"),
    "campaign_name": ("广告活动名称", "campaign name"),
    "ad_group_name": ("广告组名称", "ad group name"),
    "match_type": ("匹配类型", "match type"),
    "impressions": ("展示量", "曝光量", "impressions"),
    "clicks": ("点击量", "点击次数", "clicks"),
    "spend": ("花费", "广告花费", "spend", "cost"),
    "orders": ("7天总订单数(#)", "orders", "7 day total orders (#)", "7 day total orders"),
    "sales": ("7天总销售额", "sales", "7 day total sales"),
    "ctr": ("点击率 (ctr)", "点击率(ctr)", "ctr", "click-through rate"),
    "cpc": ("单次点击成本 (cpc)", "单次点击成本(cpc)", "cpc", "cost per click"),
    "cvr": ("7天的转化率", "cvr", "conversion rate", "7 day conversion rate"),
    "acos": ("广告投入产出比 (acos)", "广告投入产出比(acos)", "acos"),
    "roas": ("总广告投资回报率 (roas)", "总广告投资回报率(roas)", "roas"),
    "asin": ("asin", "advertised asin"),
    "brand": ("品牌", "brand"),
    "targeting": ("投放", "targeting", "keyword", "target"),
}
DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%Y%m%d", "%d.%m.%Y")
_EMPTY_NUMBERS = {"", "--", "-", "n/a", "na", "nan", "none", "null"}


def _clean(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\ufeff", "").replace("\u3000", " ").replace("\xa0", " ")
    for ch in "\u200b\u200c\u200d\u200e\u200f\u2060":
        text = text.replace(ch, "")
    return " ".join(text.split()).strip()


def _fail(error: str, fix_hint: str) -> dict:
    return {"ok": False, "error": error, "fix_hint": fix_hint}


def _read_text(path: Path) -> dict:
    try:
        data = path.read_bytes()
    except OSError as exc:
        return _fail(f"无法读取 CSV：{exc}", "确认文件存在、是 .csv 且有读取权限后重试。")
    try:
        return {"ok": True, "text": data.decode("utf-8-sig"), "encoding": "utf-8-sig"}
    except UnicodeDecodeError:
        pass
    try:
        match = from_bytes(data).best()
    except Exception as exc:  # 检测器内部异常也不能穿出
        return _fail(f"编码检测失败：{exc}", "把报表另存为 UTF-8 CSV 后重试。")
    if match is None:
        return _fail("无法识别 CSV 编码", "把报表另存为 UTF-8 CSV 后重试。")
    try:
        return {"ok": True, "text": data.decode(match.encoding), "encoding": match.encoding}
    except (LookupError, UnicodeDecodeError) as exc:
        return _fail(f"按检测编码 {match.encoding} 解码失败：{exc}", "把报表另存为 UTF-8 CSV 后重试。")


def map_headers(raw_headers: list[str]) -> dict[str, str]:
    """canonical 字段 -> 原始表头；同一原始列只映射一次。"""
    lookup: dict[str, str] = {}
    for raw in raw_headers:
        if _clean(raw):
            lookup.setdefault(_clean(raw).lower(), raw)
    mapping, used = {}, set()
    for canonical, aliases in FIELD_ALIASES.items():
        raw = next((lookup[a.lower()] for a in aliases if a.lower() in lookup and lookup[a.lower()] not in used), None)
        if raw is not None:
            mapping[canonical] = raw
            used.add(raw)
    return mapping


def _to_number(raw: Any, field: str, row_no: int, warnings: list[str]) -> float:
    """去千分位/货币/百分号；-- 与空串按 0；非法数字记 warning 后保守按 0。"""
    text = _clean(raw)
    if text.lower() in _EMPTY_NUMBERS:
        return 0.0
    negative = text.startswith("(") and text.endswith(")")
    text = text[1:-1] if negative else text
    for token in (",", "$", "€", "£", "¥", "%"):
        text = text.replace(token, "")
    try:
        value = float(text.replace("\u2212", "-").strip())
    except ValueError:
        warnings.append(f"第 {row_no} 行字段 {field} 不是合法数字（{raw!r}），已保守按 0 处理")
        return 0.0
    return -value if negative else value


def _parse_date(raw: Any) -> Optional[date]:
    text = _clean(raw).split(" ")[0].split("T")[0]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _normalize_row(raw: dict, header_to_field: dict[str, str], row_no: int,
                   mapping: dict[str, str], warnings: list[str]) -> Optional[dict]:
    cells = {field: raw.get(header) for header, field in header_to_field.items()}
    term, day = _clean(cells.get("search_term")), _parse_date(cells.get("date"))
    if not term:
        warnings.append(f"第 {row_no} 行搜索词为空，已跳过")
        return None
    if day is None:
        warnings.append(f"第 {row_no} 行日期无法解析（{cells.get('date')!r}），已跳过")
        return None
    row: dict[str, Any] = {"report_date": day.isoformat(), "date": day.isoformat(), "search_term": term}
    row.update({field: _clean(cells.get(field)) for field in TEXT_FIELDS})
    row["match_type"] = row["match_type"] or "unknown"
    row["campaign_id"] = row["campaign_id"] or row["campaign_name"] or "UNKNOWN"
    row.update({field: _to_number(cells.get(field), field, row_no, warnings)
                for field in NUMERIC_FIELDS if field in mapping})
    row.update({field: int(round(row.get(field, 0))) for field in ("impressions", "clicks", "orders")})
    row["spend"], row["sales"] = float(row.get("spend", 0.0)), float(row.get("sales", 0.0))
    return row


def _zero_gap_runs(by_day: dict[date, dict]) -> list[list[date]]:
    zero_days = sorted(day for day, stats in by_day.items()
                       if stats["clicks"] == stats["spend"] == stats["orders"] == 0)
    runs: list[list[date]] = []
    for day in zero_days:
        if runs and (day - runs[-1][-1]).days == 1:
            runs[-1].append(day)
        else:
            runs.append([day])
    return [run for run in runs if len(run) >= ZERO_GAP_MIN_DAYS]


def _freshness(rows: list[dict], today: date) -> dict:
    by_day: dict[date, dict] = {}
    for row in rows:
        stats = by_day.setdefault(date.fromisoformat(row["report_date"]),
                                 {"clicks": 0, "spend": 0.0, "orders": 0})
        for key in ("clicks", "spend", "orders"):
            stats[key] += row[key]

    days_old = (today - (latest := max(by_day))).days
    stale = days_old > STALE_AFTER_DAYS
    alerts: list[dict] = []
    if days_old < 0:  # 未来日期不判过期，但绝不静默当新鲜数据
        alerts.append({"code": "future_date", "severity": "warning", "latest_date": latest.isoformat(), "days_old": days_old,
                       "message": f"最新数据日期 {latest.isoformat()} 晚于基准日 {today.isoformat()}，请核对时区或报表日期。",
                       "fix_hint": "确认报表日期列与系统时区；未来日期不能作为新鲜度依据。"})
    if stale:
        alerts.append({
            "code": "stale_report", "severity": "error", "latest_date": latest.isoformat(),
            "days_old": days_old,
            "message": f"最新数据日期 {latest.isoformat()} 距今 {days_old} 天，超过 {STALE_AFTER_DAYS} 天新鲜度红线。",
            "fix_hint": "重新导出最新搜索词报表；过期数据只能离线观察，禁止实时调价。",
        })
    for run in _zero_gap_runs(by_day):
        alerts.append({
            "code": "zero_traffic_gap", "severity": "warning", "days": len(run),
            "start": run[0].isoformat(), "end": run[-1].isoformat(),
            "dates": [day.isoformat() for day in run],
            "message": f"连续 {len(run)} 天全 0 断流（{run[0].isoformat()} ~ {run[-1].isoformat()}），请核对称量与报表完整性。",
            "fix_hint": "确认真实断流还是导出缺失；断流期间不要据此做否词或放量。",
        })
    reminder = REMINDER if not stale else f"{REMINDER} 当前报表已过期（{days_old} 天），已拒绝实时调价。"
    return {"latest_date": latest.isoformat(), "stale": stale, "days_old": days_old,
            "allow_realtime_bid_adjust": not stale, "alerts": alerts, "reminder": reminder}


def load_search_term_csv(path: str | Path, *, today: Optional[date] = None) -> dict:
    """加载并体检亚马逊搜索词报表；today 可注入便于测试新鲜度边界。"""
    try:
        source = Path(path).expanduser()
    except TypeError:
        return _fail(f"CSV 路径不合法：{path!r}", "传入字符串或 Path 指向 .csv 文件。")
    reference_day = today or date.today()
    if not source.exists():
        return _fail(f"CSV 文件不存在：{source}", "核对路径；支持绝对路径或相对当前目录的路径。")
    read = _read_text(source)
    if not read["ok"]:
        return read
    reader = csv.DictReader(io.StringIO(read["text"], newline=""))
    raw_headers = [header for header in (reader.fieldnames or []) if header is not None]
    if not raw_headers:
        return _fail("CSV 为空或缺少表头", "确认导出的是带表头的亚马逊搜索词报表。")
    mapping = map_headers(raw_headers)
    if missing := [field for field in CORE_FIELDS if field not in mapping]:
        return _fail(f"缺少核心字段：{', '.join(missing)}",
                     f"报表至少需要 date/search_term/clicks/spend 对应列；当前表头：{raw_headers}")
    header_to_field = {header: field for field, header in mapping.items()}
    warnings: list[str] = []
    rows: list[dict] = [row for row_no, raw in enumerate(reader, start=2)
                        if (row := _normalize_row(raw, header_to_field, row_no, mapping, warnings)) is not None]
    if not rows:
        return _fail("报表无有效数据行", "检查日期列格式与搜索词是否为空；至少保留 1 行有效数据。")
    return {"ok": True, "rows": rows, "row_count": len(rows), "mapped_columns": mapping,
            "encoding": read["encoding"], "warnings": warnings,
            "attribution_delay_hours": ATTRIBUTION_DELAY_HOURS, **_freshness(rows, reference_day)}
