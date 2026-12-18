"""DBCall 日志解析：从采集到的日志里提取 #M:DBCall# SQL 记录并导出 Excel。

由独立脚本 parse_log2excel.py 融合进本项目（输出列、统计口径与原脚本一致）：
- 输出两个 Excel：<基准>_明细.xlsx、<基准>_汇总.xlsx
- 明细列：SQL语句 / 耗时(ms) / 参数 / 数据量 / 调用函数 / SQL文本(替换参数)
- 汇总按 SQL 语句聚合：执行次数、最后执行时间、耗时/数据量的平均/最大/最小、
  涉及调用函数、涉及接口URL
- 单个 Sheet 超过 max_rows（默认 1_000_000）时自动拆成 _1/_2... 多个 Sheet

实现要点：
- 不依赖 pandas：原脚本用 DataFrame 汇总，这里用纯 Python 聚合。
- 不依赖 openpyxl 写文件：直接用标准库 zipfile 流式生成 SpreadsheetML（inlineStr），
  比 openpyxl write_only 快数倍且内存占用恒定；产物仍可被 Excel / openpyxl 正常读取。
- 解析走「定位标记字符串」快速路径（绝大多数日志行），非标准行回退到原正则路径，
  保证与原脚本提取结果一致。
- 解析与写文件都在后台线程执行，支持取消；先写临时文件，两个都成功后再原子替换。

时间提取支持：
  2026-10-23 13:39:22.123 / 2026-10-23 13:39:22,123
  2026/10/23 13:39:22 / 2026-10-23T13:39:22.123
"""
from __future__ import annotations

import os
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import Callable

# Excel 单 Sheet 最大数据行数（1,048,576 行减去 1 行表头）
EXCEL_MAX_DATA_ROWS = 1_048_575
DEFAULT_MAX_ROWS = 1_000_000

DETAIL_COLUMNS = ["SQL语句", "耗时(ms)", "参数", "数据量", "调用函数", "SQL文本(替换参数)"]
SUMMARY_COLUMNS = [
    "SQL语句", "执行次数", "最后执行时间",
    "平均耗时_ms", "最大耗时_ms", "最小耗时_ms",
    "平均数据量", "最大数据量", "最小数据量",
    "涉及调用函数", "涉及接口URL",
]

# 常见日志时间格式，提取时间本体；若有时区后缀，保留日志里显示的本地时间文本。
TIMESTAMP_RE = re.compile(
    r"(?<!\d)(\d{4}[-/]\d{2}[-/]\d{2}[ T]"
    r"\d{2}:\d{2}:\d{2})(?:[.,](\d{1,9}))?"
)

# Excel 不允许的控制字符（日志偶发 \x00 等，不清掉 Excel 会判定文件损坏）
_ILLEGAL_XLSX_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# XML 需要处理的所有字符：非法控制符 + & < > \r；无命中时直接原样返回（绝大多数字符串）
_XML_SPECIAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f&<>\r]")

# 写文件时每隔多少行检查一次取消请求
_CANCEL_CHECK_MASK = 4095

# 快速路径用到的固定标记及其长度
_DBCALL_MARK = "#M:DBCall#"
_COST_MARK = ",耗时:"
_PARAM_MARK = ",参数:"
_DATA_MARK = ",数据量:"
_FUNC_MARK = ",调用函数:"
_TRACE_MARK = ",接口traceId:"
_URL_MARK = "接口URL:"
_END_MARK = "#M:END#"
_LEN_DBCALL = len(_DBCALL_MARK)
_LEN_COST = len(_COST_MARK)
_LEN_PARAM = len(_PARAM_MARK)
_LEN_DATA = len(_DATA_MARK)
_LEN_FUNC = len(_FUNC_MARK)
_LEN_URL = len(_URL_MARK)

_FALLBACK = object()   # 快速路径无法确定结果 → 回退正则路径


class LogParseError(Exception):
    """日志解析失败的基类（消息可直接展示给用户）。"""


class NoLogFilesError(LogParseError):
    """所选目录下没有 .log 文件。"""


class NoRecordsError(LogParseError):
    """日志里没有 #M:DBCall# 记录。"""


class ParseCancelled(Exception):
    """用户取消了正在进行的解析。"""


@dataclass
class ParseResult:
    detail_path: Path
    summary_path: Path
    record_count: int          # 明细条数
    summary_count: int         # 汇总（去重 SQL）条数
    file_count: int            # 解析的日志文件数
    unmatched_count: int = 0   # 含 #M:DBCall# 但字段未匹配的行数


# ---------------- 时间提取 ----------------

def _datetime_from_match(match) -> datetime | None:
    """把 TIMESTAMP_RE 的匹配结果转成 datetime；非法日期返回 None。"""
    g = match.group(1)
    frac = match.group(2)
    micro = int(frac[:6].ljust(6, "0")) if frac else 0
    try:
        return datetime(
            int(g[0:4]), int(g[5:7]), int(g[8:10]),
            int(g[11:13]), int(g[14:16]), int(g[17:19]), micro,
        )
    except ValueError:
        return None


def _extract_time_fast(line: str) -> datetime | None:
    """快速提取时间：行首 ISO 格式直接解析（常见情况），其余退回正则搜索。"""
    n = len(line)
    if (n >= 19 and line[4] == "-" and line[7] == "-"
            and line[10] in " T" and line[13] == ":" and line[16] == ":"):
        end = 19
        if n > 19 and line[19] in ".,":
            limit = 29 if n > 29 else n     # 最多 9 位小数
            j = 20
            while j < limit and line[j].isdigit():
                j += 1
            if j > 20:
                end = j
        try:
            return datetime.fromisoformat(line[:end])
        except ValueError:
            pass    # 字段非法/日期越界：退回正则路径（与原来保持一致）
    match = TIMESTAMP_RE.search(line)
    return _datetime_from_match(match) if match else None


def extract_execution_time(line: str) -> datetime | None:
    """从日志行提取执行时间；未识别到（或不是合法日期）时返回 None。"""
    return _extract_time_fast(line)


# ---------------- 字段提取 ----------------

def _is_number_text(value: str) -> bool:
    r"""等价于正则 ^-?\d+(\.\d+)?$（isdecimal 与 \d 同属十进制数字类）。"""
    body = value[1:] if value[:1] == "-" else value
    dot = body.find(".")
    if dot >= 0:
        return body[:dot].isdecimal() and body[dot + 1:].isdecimal()
    return body.isdecimal()


def convert_param_value(value: str) -> str:
    """转换参数显示格式：数字原样，其余加单引号并转义内部的单引号。"""
    if value is None:
        return "NULL"

    value = value.strip()

    if _is_number_text(value):
        return value

    return "'" + value.replace("'", "''") + "'"


def _format_param(value: str) -> str:
    """按原脚本规则格式化一个参数：数字原样，其余加单引号并转义内部单引号。"""
    value = value.strip()
    if not value:
        return "''"
    body = value[1:] if value[0] == "-" else value
    dot = body.find(".")
    if (body[:dot].isdecimal() and body[dot + 1:].isdecimal()) if dot >= 0 else body.isdecimal():
        return value
    return "'" + value.replace("'", "''") + "'"


def _replace_sql_params_split(sql: str, params: str) -> str:
    """按 ? 切分的替换实现；用于参数值本身含 ? 的情况（避免二次替换）。"""
    parts = sql.split("?")
    q_count = len(parts) - 1
    if q_count <= 0:
        return sql
    param_list = params.split(",")
    out = [parts[0]]
    replace_count = min(q_count, len(param_list))
    for i in range(replace_count):
        out.append(_format_param(param_list[i]))
        out.append(parts[i + 1])
    for i in range(replace_count, q_count):
        out.append("?")
        out.append(parts[i + 1])
    return "".join(out)


def replace_sql_params(sql: str, params: str) -> str:
    """按照 ? 出现顺序替换参数。"""
    if not sql or not params or "?" not in sql:
        return sql

    result = sql
    for param in params.split(","):
        if "?" not in result:
            break
        value = param.strip()
        if value:
            body = value[1:] if value[0] == "-" else value
            dot = body.find(".")
            if not ((body[:dot].isdecimal() and body[dot + 1:].isdecimal()) if dot >= 0 else body.isdecimal()):
                value = "'" + value.replace("'", "''") + "'"
        else:
            value = "''"
        if "?" in value:
            # 参数内容本身含 ?：交给切分实现，保证只替换 SQL 原有的占位符
            return _replace_sql_params_split(sql, params)
        result = result.replace("?", value, 1)
    return result


# 内部记录元组顺序（比 dict 更省内存/更快，对外仍用 extract_fields 的 dict API）
_T_SQL, _T_TIME, _T_COST, _T_PARAMS, _T_DATA, _T_FUNC, _T_URL, _T_SQL_TEXT = range(8)


def _extract_record_fast(line: str, marker_idx: int):
    """按固定标记定位字段（日志格式规范时的快速路径）。

    返回 8 元组（顺序见 _T_*）、None（确定为非记录）或 _FALLBACK（交回正则路径）。
    """
    find = line.find
    pos = marker_idx + _LEN_DBCALL
    while pos < len(line) and line[pos] in " \t":
        pos += 1
    if not line.startswith("sql:", pos):
        return _FALLBACK
    sql_start = pos + 4

    cost_marker = find(_COST_MARK, sql_start)
    if cost_marker < 0:
        return _FALLBACK
    sql = line[sql_start:cost_marker].strip()
    if not sql:
        return _FALLBACK

    cost_start = cost_marker + _LEN_COST
    cost_end = find(",", cost_start)
    if cost_end < 0:
        return _FALLBACK
    if cost_end > cost_start:
        cost_text = line[cost_start:cost_end]
        if not cost_text.isdigit():
            return _FALLBACK
        cost = int(cost_text)
    else:
        cost = None
    pos = cost_end

    params = ""
    if line.startswith(_PARAM_MARK, pos):
        p_start = pos + _LEN_PARAM
        data_marker = find(_DATA_MARK, p_start)
        if data_marker < 0:
            return _FALLBACK
        params = line[p_start:data_marker].strip()
        pos = data_marker

    if not line.startswith(_DATA_MARK, pos):
        return _FALLBACK
    d_start = pos + _LEN_DATA
    d_end = find(",", d_start)
    if d_end <= d_start:
        return _FALLBACK
    data_text = line[d_start:d_end]
    if not data_text.isdigit():
        return _FALLBACK
    data = int(data_text)
    pos = d_end

    if not line.startswith(_FUNC_MARK, pos):
        return _FALLBACK
    f_start = pos + _LEN_FUNC
    trace_idx = find(_TRACE_MARK, f_start)
    if trace_idx < 0:
        return _FALLBACK
    func = line[f_start:trace_idx].strip()

    url_idx = find(_URL_MARK, trace_idx)
    if url_idx < 0:
        # 原正则全行搜索；仅当更早位置也出现 接口URL: 时才回退，保证结果一致
        if _URL_MARK in line[:sql_start]:
            return _FALLBACK
        url = ""
    else:
        u_start = url_idx + _LEN_URL
        end_idx = find(_END_MARK, u_start)
        url = line[u_start:end_idx].strip() if end_idx >= 0 else ""

    return (
        sql,
        _extract_time_fast(line),
        cost,
        params,
        data,
        func,
        url,
        replace_sql_params(sql, params),
    )


def _extract_fields_regex(line: str) -> dict | None:
    """原脚本的正则提取逻辑（兼容非标准行，也是快速路径的对照基准）。"""
    fields = {}

    sql_match = re.search(r"sql:\s*(.*?)\s*,\s*耗时:", line, re.DOTALL)
    if not sql_match:
        return None

    fields["SQL语句"] = sql_match.group(1).strip()
    fields["执行时间"] = extract_execution_time(line)

    cost_match = re.search(r"耗时:(\d+)", line)
    fields["耗时(ms)"] = int(cost_match.group(1)) if cost_match else None

    params_match = re.search(r"参数:\s*(.*?)\s*,\s*数据量:", line, re.DOTALL)
    fields["参数"] = params_match.group(1).strip() if params_match else ""

    count_match = re.search(r"数据量:(\d+)", line)
    fields["数据量"] = int(count_match.group(1)) if count_match else 0

    func_match = re.search(
        r"调用函数:\s*(.*?)(?:,\s*接口traceId:|$)",
        line,
        re.DOTALL,
    )
    fields["调用函数"] = func_match.group(1).strip() if func_match else ""

    url_match = re.search(r"接口URL:(.*?)\s*#M:END#", line)
    fields["接口URL"] = url_match.group(1).strip() if url_match else ""

    fields["SQL文本(替换参数)"] = replace_sql_params(
        fields["SQL语句"],
        fields["参数"],
    )

    if not fields["SQL语句"]:
        return None

    return fields


def _dict_from_record(rec: tuple) -> dict:
    return {
        "SQL语句": rec[_T_SQL],
        "执行时间": rec[_T_TIME],
        "耗时(ms)": rec[_T_COST],
        "参数": rec[_T_PARAMS],
        "数据量": rec[_T_DATA],
        "调用函数": rec[_T_FUNC],
        "接口URL": rec[_T_URL],
        "SQL文本(替换参数)": rec[_T_SQL_TEXT],
    }


def _record_from_regex(line: str):
    fields = _extract_fields_regex(line)
    if fields is None:
        return None
    return (
        fields["SQL语句"],
        fields["执行时间"],
        fields["耗时(ms)"],
        fields["参数"],
        fields["数据量"],
        fields["调用函数"],
        fields["接口URL"],
        fields["SQL文本(替换参数)"],
    )


def _extract_record(line: str):
    """快速路径优先，非标准行回退正则；返回 8 元组或 None。"""
    marker_idx = line.find(_DBCALL_MARK)
    if marker_idx >= 0:
        record = _extract_record_fast(line, marker_idx)
        if record is not _FALLBACK:
            return record
    return _record_from_regex(line)


def extract_fields(line: str) -> dict | None:
    """从一行 #M:DBCall# 日志中提取字段；非 DBCall 记录或 SQL 为空返回 None。"""
    record = _extract_record(line)
    return _dict_from_record(record) if record is not None else None


def _parse_file_records(file_path, debug: bool = False, cancel: Event | None = None):
    """解析单个日志文件，返回 (tuple 记录列表, 未匹配行列表)。"""
    records = []
    unmatched = []
    append_record = records.append
    append_unmatched = unmatched.append
    marker = _DBCALL_MARK
    fast = _extract_record_fast
    fallback = _record_from_regex
    basename = os.path.basename(str(file_path))

    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        for line_num, line in enumerate(f, 1):
            # 单个超大日志也要能及时响应取消（每 65536 行检查一次）
            if cancel is not None and (line_num & 0xFFFF) == 0 and cancel.is_set():
                raise ParseCancelled()
            marker_idx = line.find(marker)
            if marker_idx < 0:
                continue

            record = fast(line, marker_idx)
            if record is _FALLBACK:
                record = fallback(line)
            if record:
                append_record(record)
            else:
                append_unmatched((line_num, line.strip()))
                if debug:
                    print(f"[未匹配] {basename} 行:{line_num}")

    return records, unmatched


def parse_log_file(file_path, debug: bool = False, cancel: Event | None = None):
    """解析单个日志文件，返回 (dict 记录列表, unmatched)。

    errors="replace" 可避免个别非 UTF-8 字节导致整份日志解析中断。
    """
    records, unmatched = _parse_file_records(file_path, debug=debug, cancel=cancel)
    return [_dict_from_record(r) for r in records], unmatched


# ---------------- 汇总 ----------------

def _new_group() -> dict:
    return {
        "count": 0,
        "max_time": None,
        "cost_sum": 0, "cost_n": 0, "cost_max": None, "cost_min": None,
        "data_sum": 0, "data_n": 0, "data_max": None, "data_min": None,
        "funcs": set(), "urls": set(),
    }


def _format_summary(groups: dict[str, dict]) -> list[dict]:
    summary = []
    for sql in sorted(groups):
        g = groups[sql]
        summary.append({
            "SQL语句": sql,
            "执行次数": g["count"],
            "最后执行时间": g["max_time"],
            "平均耗时_ms": g["cost_sum"] / g["cost_n"] if g["cost_n"] else None,
            "最大耗时_ms": g["cost_max"],
            "最小耗时_ms": g["cost_min"],
            "平均数据量": g["data_sum"] / g["data_n"] if g["data_n"] else None,
            "最大数据量": g["data_max"],
            "最小数据量": g["data_min"],
            "涉及调用函数": "\n".join(sorted(g["funcs"])),
            "涉及接口URL": "\n".join(sorted(g["urls"])),
        })
    return summary


def build_summary(records: list[dict]) -> list[dict]:
    """按 SQL 语句汇总：与原 pandas groupby 口径一致，结果按 SQL 文本升序。"""
    groups: dict[str, dict] = {}
    for rec in records:
        sql = rec.get("SQL语句")
        g = groups.get(sql)
        if g is None:
            g = groups[sql] = _new_group()
        g["count"] += 1
        t = rec.get("执行时间")
        if t is not None and (g["max_time"] is None or t > g["max_time"]):
            g["max_time"] = t
        cost = rec.get("耗时(ms)")
        if cost is not None:
            g["cost_sum"] += cost
            g["cost_n"] += 1
            g["cost_max"] = cost if g["cost_max"] is None else max(g["cost_max"], cost)
            g["cost_min"] = cost if g["cost_min"] is None else min(g["cost_min"], cost)
        data = rec.get("数据量")
        if data is not None:
            g["data_sum"] += data
            g["data_n"] += 1
            g["data_max"] = data if g["data_max"] is None else max(g["data_max"], data)
            g["data_min"] = data if g["data_min"] is None else min(g["data_min"], data)
        func = rec.get("调用函数")
        if func:
            g["funcs"].add(func)
        url = rec.get("接口URL")
        if url:
            g["urls"].add(url)
    return _format_summary(groups)


def _build_summary_records(records: list[tuple]) -> list[dict]:
    """build_summary 的元组版内部实现（解析主流程使用）。

    聚合状态用列表下标访问（比 dict 字符串键快），结果与 build_summary 完全一致。
    """
    # 组状态: [count, max_time, cost_sum, cost_n, cost_max, cost_min,
    #          data_sum, data_n, data_max, data_min, funcs, urls]
    groups: dict[str, list] = {}
    for rec in records:
        sql = rec[_T_SQL]
        g = groups.get(sql)
        if g is None:
            g = groups[sql] = [0, None, 0, 0, None, None, 0, 0, None, None, set(), set()]
        g[0] += 1
        t = rec[_T_TIME]
        if t is not None and (g[1] is None or t > g[1]):
            g[1] = t
        cost = rec[_T_COST]
        if cost is not None:
            g[2] += cost
            g[3] += 1
            if g[4] is None or cost > g[4]:
                g[4] = cost
            if g[5] is None or cost < g[5]:
                g[5] = cost
        data = rec[_T_DATA]
        if data is not None:
            g[6] += data
            g[7] += 1
            if g[8] is None or data > g[8]:
                g[8] = data
            if g[9] is None or data < g[9]:
                g[9] = data
        func = rec[_T_FUNC]
        if func:
            g[10].add(func)
        url = rec[_T_URL]
        if url:
            g[11].add(url)

    summary = []
    for sql in sorted(groups):
        g = groups[sql]
        summary.append({
            "SQL语句": sql,
            "执行次数": g[0],
            "最后执行时间": g[1],
            "平均耗时_ms": g[2] / g[3] if g[3] else None,
            "最大耗时_ms": g[4],
            "最小耗时_ms": g[5],
            "平均数据量": g[6] / g[7] if g[7] else None,
            "最大数据量": g[8],
            "最小数据量": g[9],
            "涉及调用函数": "\n".join(sorted(g[10])),
            "涉及接口URL": "\n".join(sorted(g[11])),
        })
    return summary


# ---------------- 流式 XLSX 写出（纯标准库） ----------------

_COL_LETTERS = tuple(chr(ord("A") + i) for i in range(26))
_DETAIL_WIDTHS = (60, 10, 40, 10, 45, 90)
_SUMMARY_WIDTHS = (60, 10, 24, 13, 13, 13, 12, 12, 12, 45, 45)
_EXCEL_EPOCH = datetime(1899, 12, 30)
_TIME_STYLE = 2          # styles.xml 中带时间格式的 cellXfs 下标
_HEADER_STYLE = 1        # styles.xml 中蓝底白字加粗的 cellXfs 下标

_ROOT_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/></Relationships>'
)

_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd hh:mm:ss.000"/></numFmts>'
    '<fonts count="2">'
    '<font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
    '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/><family val="2"/></font>'
    '</fonts>'
    '<fills count="3">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FF3B6FC4"/>'
    '<bgColor indexed="64"/></patternFill></fill>'
    '</fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="3">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '</cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)

_SHEET_SUFFIX_XML = "</sheetData></worksheet>"
_ROW_BATCH_BYTES = 1 << 20


def _xml_escape(text: str) -> str:
    """XML 文本转义，并清掉 Excel 不允许的控制字符（无特殊字符时零拷贝返回）。"""
    if _XML_SPECIAL_RE.search(text) is None:
        return text
    if _ILLEGAL_XLSX_RE.search(text):
        text = _ILLEGAL_XLSX_RE.sub("", text)
    if "&" in text:
        text = text.replace("&", "&amp;")
    if "<" in text:
        text = text.replace("<", "&lt;")
    if ">" in text:
        text = text.replace(">", "&gt;")
    if "\r" in text:
        text = text.replace("\r", "&#13;")
    return text


def _to_excel_serial(dt: datetime) -> float:
    """datetime → Excel 1900 日期序列号。"""
    delta = dt - _EXCEL_EPOCH
    return delta.days + (delta.seconds + delta.microseconds / 1_000_000) / 86400


def _split_sheet_names(base: str, total: int, max_rows: int) -> list[str]:
    """按 max_rows 数据行切分后的 Sheet 名列表（表头不计入 max_rows）。

    规则同原脚本：总行数不超过 max_rows 用 base；超过则拆成 base_1..base_n。
    总行数为 0 时也写一个带表头的 base Sheet。
    """
    if total <= max_rows:
        return [base]
    num_sheets = (total + max_rows - 1) // max_rows
    return [f"{base}_{i + 1}" for i in range(num_sheets)]


def _write_xlsx_scaffold(zf: zipfile.ZipFile, sheet_names: list[str]) -> None:
    """写出 xlsx 包内除工作表数据外的骨架文件。"""
    n = len(sheet_names)
    overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, n + 1)
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f'{overrides}</Types>'
    )
    sheets_xml = "".join(
        f'<sheet name="{_xml_escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, name in enumerate(sheet_names, 1)
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{sheets_xml}</sheets></workbook>'
    )
    rels = "".join(
        f'<Relationship Id="rId{i}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, n + 1)
    )
    rels += (
        f'<Relationship Id="rId{n + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{rels}</Relationships>'
    )
    zf.writestr("[Content_Types].xml", content_types)
    zf.writestr("_rels/.rels", _ROOT_RELS_XML)
    zf.writestr("xl/workbook.xml", workbook)
    zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
    zf.writestr("xl/styles.xml", _STYLES_XML)


def _sheet_prefix_xml(headers: list[str], widths) -> str:
    cols = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
        for i, w in enumerate(widths, 1)
    )
    header_cells = "".join(
        f'<c r="{_COL_LETTERS[i]}1" s="{_HEADER_STYLE}" t="inlineStr">'
        f'<is><t>{_xml_escape(title)}</t></is></c>'
        for i, title in enumerate(headers)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView></sheetViews>'
        f'<cols>{cols}</cols><sheetData><row r="1">{header_cells}</row>'
    )


def _write_sheet(zf: zipfile.ZipFile, sheet_idx: int, headers: list[str],
                 widths, row_iter) -> None:
    """把一行一个 XML 字符串的迭代器流式写入某个工作表。"""
    with zf.open(f"xl/worksheets/sheet{sheet_idx}.xml", "w") as raw:
        raw.write(_sheet_prefix_xml(headers, widths).encode("utf-8"))
        batch = []
        size = 0
        for row_xml in row_iter:
            batch.append(row_xml)
            size += len(row_xml)
            if size >= _ROW_BATCH_BYTES:
                raw.write("".join(batch).encode("utf-8"))
                batch.clear()
                size = 0
        if batch:
            raw.write("".join(batch).encode("utf-8"))
        raw.write(_SHEET_SUFFIX_XML.encode("utf-8"))


_ESCAPE_CACHE_MAX = 65536


def _detail_row_xml(r: int, rec: tuple, cache: dict | None = None) -> str:
    sql, _time, cost, params, data, func, _url, sql_text = rec
    if cache is not None:
        # 同一 SQL / 参数 / 函数 / URL 反复出现：缓存转义结果，避免每行重复扫描
        limit = _ESCAPE_CACHE_MAX
        esc_sql = cache.get(sql)
        if esc_sql is None and sql:
            esc_sql = _xml_escape(sql)
            if len(cache) < limit:
                cache[sql] = esc_sql
        esc_params = cache.get(params)
        if esc_params is None and params:
            esc_params = _xml_escape(params)
            if len(cache) < limit:
                cache[params] = esc_params
        esc_func = cache.get(func)
        if esc_func is None and func:
            esc_func = _xml_escape(func)
            if len(cache) < limit:
                cache[func] = esc_func
        esc_sql_text = cache.get(sql_text)
        if esc_sql_text is None and sql_text:
            esc_sql_text = _xml_escape(sql_text)
            if len(cache) < limit:
                cache[sql_text] = esc_sql_text
    else:
        esc_sql = _xml_escape(sql) if sql else ""
        esc_params = _xml_escape(params) if params else ""
        esc_func = _xml_escape(func) if func else ""
        esc_sql_text = _xml_escape(sql_text) if sql_text else ""

    if sql and cost is not None and params and data is not None and func and sql_text:
        # 常见情况：6 列齐全，一次拼接
        return (
            f'<row r="{r}">'
            f'<c r="A{r}" t="inlineStr"><is><t>{esc_sql}</t></is></c>'
            f'<c r="B{r}"><v>{cost}</v></c>'
            f'<c r="C{r}" t="inlineStr"><is><t>{esc_params}</t></is></c>'
            f'<c r="D{r}"><v>{data}</v></c>'
            f'<c r="E{r}" t="inlineStr"><is><t>{esc_func}</t></is></c>'
            f'<c r="F{r}" t="inlineStr"><is><t>{esc_sql_text}</t></is></c>'
            f'</row>'
        )
    out = [f'<row r="{r}">']
    if sql:
        out.append(f'<c r="A{r}" t="inlineStr"><is><t>{esc_sql}</t></is></c>')
    if cost is not None:
        out.append(f'<c r="B{r}"><v>{cost}</v></c>')
    if params:
        out.append(f'<c r="C{r}" t="inlineStr"><is><t>{esc_params}</t></is></c>')
    if data is not None:
        out.append(f'<c r="D{r}"><v>{data}</v></c>')
    if func:
        out.append(f'<c r="E{r}" t="inlineStr"><is><t>{esc_func}</t></is></c>')
    if sql_text:
        out.append(f'<c r="F{r}" t="inlineStr"><is><t>{esc_sql_text}</t></is></c>')
    out.append("</row>")
    return "".join(out)


def _write_detail_sheet(zf: zipfile.ZipFile, sheet_idx: int,
                        chunk: list[tuple], cancel: Event | None) -> None:
    """流式写入一个明细 Sheet（循环内联，省去生成器逐行 yield 的开销）。"""
    cache: dict = {}
    row_xml = _detail_row_xml
    with zf.open(f"xl/worksheets/sheet{sheet_idx}.xml", "w") as raw:
        raw.write(_sheet_prefix_xml(DETAIL_COLUMNS, _DETAIL_WIDTHS).encode("utf-8"))
        batch = []
        size = 0
        for offset, rec in enumerate(chunk):
            r = offset + 2
            if cancel is not None and (r & _CANCEL_CHECK_MASK) == 0 and cancel.is_set():
                raise ParseCancelled()
            row = row_xml(r, rec, cache)
            batch.append(row)
            size += len(row)
            if size >= _ROW_BATCH_BYTES:
                raw.write("".join(batch).encode("utf-8"))
                batch.clear()
                size = 0
        if batch:
            raw.write("".join(batch).encode("utf-8"))
        raw.write(_SHEET_SUFFIX_XML.encode("utf-8"))


_SUMMARY_NUMBER_KEYS = (
    "平均耗时_ms", "最大耗时_ms", "最小耗时_ms",
    "平均数据量", "最大数据量", "最小数据量",
)


def _summary_row_xml(r: int, rec: dict) -> str:
    out = [f'<row r="{r}">']
    value = rec.get("SQL语句")
    if value:
        out.append(f'<c r="A{r}" t="inlineStr"><is><t>{_xml_escape(value)}</t></is></c>')
    value = rec.get("执行次数")
    if value is not None:
        out.append(f'<c r="B{r}"><v>{value}</v></c>')
    value = rec.get("最后执行时间")
    if isinstance(value, datetime):
        out.append(f'<c r="C{r}" s="{_TIME_STYLE}"><v>{_to_excel_serial(value)!r}</v></c>')
    for col_i, key in enumerate(_SUMMARY_NUMBER_KEYS, 3):   # D..I
        value = rec.get(key)
        if value is not None:
            out.append(f'<c r="{_COL_LETTERS[col_i]}{r}"><v>{value}</v></c>')
    value = rec.get("涉及调用函数")
    if value:
        out.append(f'<c r="J{r}" t="inlineStr"><is><t>{_xml_escape(value)}</t></is></c>')
    value = rec.get("涉及接口URL")
    if value:
        out.append(f'<c r="K{r}" t="inlineStr"><is><t>{_xml_escape(value)}</t></is></c>')
    out.append("</row>")
    return "".join(out)


def _iter_summary_rows(chunk: list[dict], cancel: Event | None):
    for offset, rec in enumerate(chunk):
        r = offset + 2
        if cancel is not None and (r & _CANCEL_CHECK_MASK) == 0 and cancel.is_set():
            raise ParseCancelled()
        yield _summary_row_xml(r, rec)


def _write_detail_workbook(path: Path, records: list[tuple], max_rows: int,
                           on_progress: Callable[[str], None] | None,
                           cancel: Event | None) -> None:
    total = len(records)
    titles = _split_sheet_names("SQL明细", total, max_rows)
    with zipfile.ZipFile(str(path), "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        _write_xlsx_scaffold(zf, titles)
        for idx, name in enumerate(titles, 1):
            if cancel is not None and cancel.is_set():
                raise ParseCancelled()
            start = (idx - 1) * max_rows
            chunk = records[start:start + max_rows]
            _write_detail_sheet(zf, idx, chunk, cancel)
            if on_progress:
                if chunk:
                    on_progress(f"[明细 {name}] 写入 {len(chunk)} 行")
                else:
                    on_progress(f"[明细 {name}] 无数据，仅写入表头")


def _write_summary_workbook(path: Path, summary: list[dict], max_rows: int,
                            on_progress: Callable[[str], None] | None,
                            cancel: Event | None) -> None:
    total = len(summary)
    titles = _split_sheet_names("SQL汇总统计", total, max_rows)
    with zipfile.ZipFile(str(path), "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        _write_xlsx_scaffold(zf, titles)
        for idx, name in enumerate(titles, 1):
            if cancel is not None and cancel.is_set():
                raise ParseCancelled()
            start = (idx - 1) * max_rows
            chunk = summary[start:start + max_rows]
            _write_sheet(zf, idx, SUMMARY_COLUMNS, _SUMMARY_WIDTHS,
                         _iter_summary_rows(chunk, cancel))
            if on_progress:
                if chunk:
                    on_progress(f"[汇总 {name}] 写入 {len(chunk)} 行")
                else:
                    on_progress(f"[汇总 {name}] 无数据，仅写入表头")


# ---------------- 路径与入口 ----------------

def make_output_paths(output_arg) -> tuple[Path, Path]:
    """基于 -o 参数生成明细和汇总两个文件名（原脚本命名规则）。"""
    output = str(output_arg) if output_arg else "merged_sql_logs.xlsx"
    base, ext = os.path.splitext(output)
    if not ext:
        ext = ".xlsx"
    return Path(f"{base}_明细{ext}"), Path(f"{base}_汇总{ext}")


def default_output_base(input_path, output_dir=None) -> Path:
    """默认输出基准路径：结果落在 output_dir（默认为待解析路径的同级目录）。

    - 文件夹 logs/2026-08-10 → logs/2026-08-10.xlsx（即生成 logs/2026-08-10_明细.xlsx）
    - 文件 logs/app.log      → logs/app.xlsx      （即生成 logs/app_明细.xlsx）
    """
    p = Path(input_path)
    name = p.name if p.is_dir() else p.stem
    name = name or "merged_sql_logs"
    out_dir = Path(output_dir) if output_dir else p.parent
    return out_dir / f"{name}.xlsx"


def collect_log_files(input_path) -> list[Path]:
    """列出要解析的日志文件：单文件直接用；目录取其下（不递归）*.log 按名排序。"""
    p = Path(input_path)
    if not p.exists():
        raise FileNotFoundError(f"路径不存在: {p}")
    if p.is_dir():
        files = sorted(
            (c for c in p.iterdir()
             if c.is_file() and c.name.lower().endswith(".log")),
            key=lambda c: c.name,
        )
        if not files:
            raise NoLogFilesError(f"目录下没有 .log 文件: {p}")
        return files
    return [p]


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def parse_logs_to_excel(
    input_path,
    output_base=None,
    output_dir=None,
    max_rows: int = DEFAULT_MAX_ROWS,
    progress: Callable[[str], None] | None = None,
    cancel: Event | None = None,
    debug: bool = False,
) -> ParseResult:
    """解析日志文件（或目录）里的 DBCall 记录并写出明细/汇总两个 Excel。

    - input_path : 日志文件或日志目录
    - output_base: 输出文件名基准（如 out.xlsx → out_明细.xlsx / out_汇总.xlsx）；
                   不指定时用 default_output_base(input_path, output_dir)
    - output_dir : 未指定 output_base 时的输出目录；两者都不指定 = 输入路径的同级目录
    - max_rows   : 单个 Sheet 最大数据行数（不含表头）
    - progress   : 进度/结果消息回调（在工作线程里调用，UI 需自行跨线程投递）
    - cancel     : 置位后尽快停止，抛出 ParseCancelled，不留下半成品文件
    """
    def emit(msg: str) -> None:
        if progress:
            progress(msg)

    if max_rows <= 0 or max_rows > EXCEL_MAX_DATA_ROWS:
        raise ValueError(
            f"max_rows 必须在 1 ~ {EXCEL_MAX_DATA_ROWS} 之间（数据行数不含表头）")

    input_path = Path(input_path)
    files = collect_log_files(input_path)

    if cancel is not None and cancel.is_set():
        raise ParseCancelled()

    emit(f"解析输入：{input_path}")
    all_records: list[dict] = []
    unmatched_count = 0
    for i, fp in enumerate(files, 1):
        if cancel is not None and cancel.is_set():
            raise ParseCancelled()
        records, unmatched = _parse_file_records(fp, debug=debug, cancel=cancel)
        all_records.extend(records)
        unmatched_count += len(unmatched)
        note = f"，未匹配 {len(unmatched)} 行" if unmatched else ""
        emit(f"解析文件 ({i}/{len(files)})：{fp.name} → {len(records)} 条记录{note}")

    if not all_records:
        raise NoRecordsError("没有找到 DBCall 记录")

    summary = _build_summary_records(all_records)
    emit(f"共解析 {len(all_records)} 条明细记录，{len(summary)} 条汇总记录")

    if output_base is not None:
        detail_path, summary_path = make_output_paths(output_base)
    else:
        detail_path, summary_path = make_output_paths(
            default_output_base(input_path, output_dir))

    detail_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件，两个都写成功后再替换，避免失败/取消时留下半成品或破坏旧结果
    detail_tmp = detail_path.with_name(f".{detail_path.name}.tmp")
    summary_tmp = summary_path.with_name(f".{summary_path.name}.tmp")
    try:
        _write_detail_workbook(detail_tmp, all_records, max_rows, emit, cancel)
        _write_summary_workbook(summary_tmp, summary, max_rows, emit, cancel)
        os.replace(detail_tmp, detail_path)
        os.replace(summary_tmp, summary_path)
    except BaseException:
        _unlink_quietly(detail_tmp)
        _unlink_quietly(summary_tmp)
        raise

    emit(f"明细文件：{detail_path}（{len(all_records)} 条记录）")
    emit(f"汇总文件：{summary_path}（{len(summary)} 条记录）")
    emit("处理完成。")
    return ParseResult(
        detail_path=detail_path,
        summary_path=summary_path,
        record_count=len(all_records),
        summary_count=len(summary),
        file_count=len(files),
        unmatched_count=unmatched_count,
    )
