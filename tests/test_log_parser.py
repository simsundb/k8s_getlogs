"""DBCall 日志解析（原 parse_log2excel.py 融合到 src/log_parser.py）的单元测试。"""
from datetime import datetime
from threading import Event

import pytest
from openpyxl import load_workbook

from src.log_parser import (DEFAULT_MAX_ROWS, DETAIL_COLUMNS,
                            EXCEL_MAX_DATA_ROWS, SUMMARY_COLUMNS,
                            NoLogFilesError, NoRecordsError, ParseCancelled,
                            build_summary, convert_param_value,
                            default_output_base, extract_execution_time,
                            extract_fields, make_output_paths, parse_log_file,
                            parse_logs_to_excel, replace_sql_params)


def _line(ts="2026-10-23 13:39:22.123", sql="select * from t where id = ?",
          cost=12, params="42", data=3, func="com.demo.Svc.query()",
          url="/api/demo/query"):
    return (f"{ts} [http-nio-1-exec-1] WARN  hy.common - #M:DBCall# sql:{sql},"
            f"耗时:{cost},参数:{params},数据量:{data},调用函数:{func},"
            f"接口traceId:null,接口URL:{url} #M:END#")


# ---------------- 字段提取 ----------------

@pytest.mark.parametrize("text, expected", [
    ("2026-10-23 13:39:22.123", datetime(2026, 10, 23, 13, 39, 22, 123000)),
    ("2026-10-23 13:39:22,5", datetime(2026, 10, 23, 13, 39, 22, 500000)),
    ("2026/10/23 13:39:22", datetime(2026, 10, 23, 13, 39, 22)),
    ("2026-10-23T13:39:22.123456789", datetime(2026, 10, 23, 13, 39, 22, 123456)),
    ("prefix 2026-10-23 13:39:22 no fraction", datetime(2026, 10, 23, 13, 39, 22)),
])
def test_extract_execution_time_formats(text, expected):
    assert extract_execution_time(text) == expected


def test_extract_execution_time_returns_none_when_missing_or_invalid():
    assert extract_execution_time("no timestamp here") is None
    assert extract_execution_time("2026-13-45 99:99:99") is None


def test_convert_param_value():
    assert convert_param_value(" 123 ") == "123"
    assert convert_param_value("-4.5") == "-4.5"
    assert convert_param_value(" abc ") == "'abc'"
    assert convert_param_value("O'Neil") == "'O''Neil'"
    assert convert_param_value("") == "''"


def test_replace_sql_params():
    sql = "select * from t where a = ? and b = ? and c = ?"
    assert replace_sql_params(sql, "42,hello,O'Neil") == (
        "select * from t where a = 42 and b = 'hello' and c = 'O''Neil'")
    assert replace_sql_params(sql, "42") == (
        "select * from t where a = 42 and b = ? and c = ?")
    assert replace_sql_params(sql, "") == sql


def test_extract_fields_full_line():
    rec = extract_fields(_line())
    assert rec["SQL语句"] == "select * from t where id = ?"
    assert rec["执行时间"] == datetime(2026, 10, 23, 13, 39, 22, 123000)
    assert rec["耗时(ms)"] == 12
    assert rec["参数"] == "42"
    assert rec["数据量"] == 3
    assert rec["调用函数"] == "com.demo.Svc.query()"
    assert rec["接口URL"] == "/api/demo/query"
    assert rec["SQL文本(替换参数)"] == "select * from t where id = 42"


def test_extract_fields_without_optional_parts():
    line = ("2026-10-23 10:00:00 WARN - #M:DBCall# sql:select 1,耗时:5,"
            "数据量:1 #M:END#")
    rec = extract_fields(line)
    assert rec["SQL语句"] == "select 1"
    assert rec["耗时(ms)"] == 5
    assert rec["参数"] == ""
    assert rec["数据量"] == 1
    assert rec["调用函数"] == ""
    assert rec["接口URL"] == ""
    assert rec["SQL文本(替换参数)"] == "select 1"


def test_extract_fields_rejects_non_dbcall_and_empty_sql():
    assert extract_fields("2026-10-23 10:00:00 INFO normal line") is None
    assert extract_fields("2026-10-23 10:00:00 #M:DBCall# sql: ,耗时:5 #M:END#") is None


def test_parse_log_file_ignores_other_lines_and_reads_bad_bytes(tmp_path):
    f = tmp_path / "app.log"
    f.write_bytes(b"\xff\xfe bad bytes\n" + _line().encode("utf-8") + b"\n"
                  + b"2026-10-23 10:00:00 #M:DBCall# broken\n")
    records, unmatched = parse_log_file(f)
    assert len(records) == 1
    assert len(unmatched) == 1
    assert unmatched[0][0] == 3


# ---------------- 汇总 ----------------

def test_build_summary_aggregates_by_sql_sorted():
    r1 = extract_fields(_line(ts="2026-10-23 10:00:00.100", cost=10, data=2,
                              func="b.B.m()", url="/b"))
    r2 = extract_fields(_line(ts="2026-10-23 11:00:00.500", cost=30, data=6,
                              func="a.A.m()", url="/a"))
    r3 = extract_fields(_line(ts="2026-10-23 09:00:00", cost=20, data=4,
                              func="a.A.m()", url="/a"))
    other = extract_fields(_line(sql="select 2", ts="2026-10-23 08:00:00",
                                 cost=1, data=0, func="c.C.m()", url="/c"))
    summary = build_summary([r1, r2, r3, other])

    assert [s["SQL语句"] for s in summary] == ["select * from t where id = ?", "select 2"]
    s = summary[0]
    assert s["执行次数"] == 3
    assert s["最后执行时间"] == datetime(2026, 10, 23, 11, 0, 0, 500000)
    assert s["平均耗时_ms"] == pytest.approx(20.0)
    assert s["最大耗时_ms"] == 30
    assert s["最小耗时_ms"] == 10
    assert s["平均数据量"] == pytest.approx(4.0)
    assert s["最大数据量"] == 6
    assert s["最小数据量"] == 2
    assert s["涉及调用函数"] == "a.A.m()\nb.B.m()"
    assert s["涉及接口URL"] == "/a\n/b"


def test_build_summary_handles_missing_time_and_cost():
    rec = extract_fields("WARN - #M:DBCall# sql:select 1,耗时:unknown,数据量:1 #M:END#")
    (s,) = build_summary([rec])
    assert s["执行次数"] == 1
    assert s["最后执行时间"] is None
    assert s["平均耗时_ms"] is None
    assert s["最大耗时_ms"] is None
    assert s["最小耗时_ms"] is None


# ---------------- 输出路径 ----------------

def test_make_output_paths_naming():
    assert make_output_paths("/tmp/out.xlsx") == (
        pytest.importorskip("pathlib").Path("/tmp/out_明细.xlsx"),
        pytest.importorskip("pathlib").Path("/tmp/out_汇总.xlsx"))
    d, s = make_output_paths("/tmp/out")
    assert d.name == "out_明细.xlsx" and s.name == "out_汇总.xlsx"
    d, s = make_output_paths(None)
    assert d.name == "merged_sql_logs_明细.xlsx"
    assert s.name == "merged_sql_logs_汇总.xlsx"


def test_default_output_base_directory_and_file(tmp_path):
    folder = tmp_path / "logs" / "2026-08-10"
    folder.mkdir(parents=True)
    base = default_output_base(folder)
    assert base == tmp_path / "logs" / "2026-08-10.xlsx"   # 同级目录
    assert make_output_paths(base)[0] == tmp_path / "logs" / "2026-08-10_明细.xlsx"

    f = folder / "app.log"
    f.write_text(_line() + "\n", encoding="utf-8")
    base = default_output_base(f)
    assert base == folder / "app.xlsx"
    custom = tmp_path / "out"
    base = default_output_base(f, custom)
    assert base == custom / "app.xlsx"


# ---------------- 端到端写 Excel ----------------

def _write_logs(folder, lines_per_file):
    folder.mkdir(parents=True, exist_ok=True)
    for idx, lines in enumerate(lines_per_file, 1):
        (folder / f"p{idx}.log").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_parse_directory_default_output_in_sibling_directory(tmp_path):
    logs_root = tmp_path / "logs_collected"
    src = logs_root / "2026-08-10"
    _write_logs(src, [
        [_line(ts="2026-10-23 10:00:00.100", cost=10), "plain line"],
        [_line(ts="2026-10-23 11:00:00.250", cost=30)],
    ])
    (src / "ignore.txt").write_text(_line() + "\n", encoding="utf-8")

    messages = []
    result = parse_logs_to_excel(src, progress=messages.append)

    assert result.file_count == 2                        # 只解析目录下 *.log
    assert result.record_count == 2
    assert result.summary_count == 1
    # 默认输出在待解析文件夹的同级目录（logs_collected/），不在文件夹内部
    assert result.detail_path == logs_root / "2026-08-10_明细.xlsx"
    assert result.summary_path == logs_root / "2026-08-10_汇总.xlsx"
    assert not list(src.glob("*.xlsx"))
    assert any("处理完成" in m for m in messages)

    wb_d = load_workbook(result.detail_path, read_only=True)
    assert wb_d.sheetnames == ["SQL明细"]
    rows = list(wb_d["SQL明细"].iter_rows(values_only=True))
    assert list(rows[0]) == DETAIL_COLUMNS
    assert rows[1] == ("select * from t where id = ?", 10, "42", 3,
                       "com.demo.Svc.query()", "select * from t where id = 42")
    assert len(rows) == 3

    wb_s = load_workbook(result.summary_path)
    ws = wb_s["SQL汇总统计"]
    srows = list(ws.iter_rows(values_only=True))
    assert list(srows[0]) == SUMMARY_COLUMNS
    assert srows[1][0] == "select * from t where id = ?"
    assert srows[1][1] == 2
    assert srows[1][2] == datetime(2026, 10, 23, 11, 0, 0, 250000)
    assert srows[1][3] == pytest.approx(20.0)
    assert srows[1][4] == 30 and srows[1][5] == 10
    assert ws["C2"].number_format == "yyyy-mm-dd hh:mm:ss.000"
    assert ws.freeze_panes == "A2"


def test_parse_single_file_default_output_next_to_file(tmp_path):
    f = tmp_path / "app.log"
    f.write_text(_line() + "\n", encoding="utf-8")
    result = parse_logs_to_excel(f)
    assert result.detail_path == tmp_path / "app_明细.xlsx"
    assert result.summary_path == tmp_path / "app_汇总.xlsx"
    assert result.file_count == 1


def test_parse_supports_custom_output_dir_and_base(tmp_path):
    f = tmp_path / "app.log"
    f.write_text(_line() + "\n", encoding="utf-8")
    custom = tmp_path / "excel_out"

    r = parse_logs_to_excel(f, output_dir=custom)
    assert r.detail_path.parent == custom and r.summary_path.parent == custom
    assert r.detail_path.name == "app_明细.xlsx"

    r2 = parse_logs_to_excel(f, output_base=tmp_path / "named" / "my.y.xlsx")
    assert r2.detail_path.name == "my.y_明细.xlsx"
    assert r2.summary_path.name == "my.y_汇总.xlsx"


def test_max_rows_splits_detail_and_summary_sheets(tmp_path):
    f = tmp_path / "app.log"
    lines = [_line(cost=i) for i in range(1, 6)]
    lines.append(_line(sql="select 2", cost=9))
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = parse_logs_to_excel(f, max_rows=2)
    wb_d = load_workbook(result.detail_path, read_only=True)
    assert wb_d.sheetnames == ["SQL明细_1", "SQL明细_2", "SQL明细_3"]
    counts = [sum(1 for _ in wb_d[name].iter_rows(min_row=2)) for name in wb_d.sheetnames]
    assert counts == [2, 2, 2]

    wb_s = load_workbook(result.summary_path)
    assert wb_s.sheetnames == ["SQL汇总统计"]
    assert wb_s["SQL汇总统计"].max_row == 3


def test_no_dbcall_records_raises_and_writes_nothing(tmp_path):
    src = tmp_path / "logs"
    _write_logs(src, [["2026-10-23 10:00:00 INFO nothing here"]])
    with pytest.raises(NoRecordsError) as exc:
        parse_logs_to_excel(src)
    assert "没有找到 DBCall 记录" in str(exc.value)
    assert not list(tmp_path.rglob("*.xlsx"))


def test_directory_without_log_files_raises(tmp_path):
    src = tmp_path / "empty"
    src.mkdir()
    (src / "readme.txt").write_text("x", encoding="utf-8")
    with pytest.raises(NoLogFilesError):
        parse_logs_to_excel(src)


def test_missing_input_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        parse_logs_to_excel(tmp_path / "nope")


@pytest.mark.parametrize("max_rows", [0, -1, EXCEL_MAX_DATA_ROWS + 1])
def test_invalid_max_rows_raises(tmp_path, max_rows):
    f = tmp_path / "app.log"
    f.write_text(_line() + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        parse_logs_to_excel(f, max_rows=max_rows)


def test_default_max_rows_constant():
    assert DEFAULT_MAX_ROWS == 1_000_000


def test_cancelled_parse_leaves_no_partial_files(tmp_path):
    src = tmp_path / "logs"
    _write_logs(src, [[_line()]])
    cancel = Event()
    cancel.set()
    with pytest.raises(ParseCancelled):
        parse_logs_to_excel(src, cancel=cancel)
    assert not list(tmp_path.rglob("*.xlsx"))
    assert not list(tmp_path.rglob("*.tmp"))


def test_illegal_control_characters_are_stripped(tmp_path):
    f = tmp_path / "app.log"
    sql = "select 'a\x00b\x07c' from t"
    f.write_text(_line(sql=sql) + "\n", encoding="utf-8")
    result = parse_logs_to_excel(f)
    rows = list(load_workbook(result.detail_path, read_only=True)["SQL明细"].iter_rows(values_only=True))
    assert rows[1][0] == "select 'abc' from t"


# ---------------- 快速路径 / 取消 / 特殊字符 ----------------

def test_fast_extractor_matches_regex_fallback():
    """快速路径（字符串定位）必须与原正则路径提取结果完全一致。"""
    from src.log_parser import _extract_fields_regex
    samples = [
        _line(),
        _line(sql="SELECT  a , b FROM t WHERE id = ? and c = ?", params="42,abc"),
        _line(params="O'Neil,3.5"),
        _line(params=""),
        _line(sql="select '?' from t where id=?", params="7"),
        "2026/10/23 13:39:22 [x] WARN - #M:DBCall# sql:select 1,耗时:5,数据量:1,"
        "调用函数:f(),接口traceId:null,接口URL:/u #M:END#",
        "2026-10-23T13:39:22,45 [x] #M:DBCall# sql:SELECT 1,耗时:5,参数:9,数据量:2,"
        "调用函数:a.B.c(),接口traceId:t,接口URL:/v #M:END#",
        "no timestamp WARN - #M:DBCall# sql:select 1,耗时:abc,数据量:1,"
        "调用函数:f(),接口traceId:null,接口URL:/u #M:END#",
        "WARN - #M:DBCall# sql:select 1,数据量:1 #M:END#",
    ]
    for line in samples:
        assert extract_fields(line) == _extract_fields_regex(line), line


def test_param_value_with_question_mark_is_not_replaced_again():
    sql = "select * from t where a = ? and b = ?"
    assert replace_sql_params(sql, "x?y,7") == "select * from t where a = 'x?y' and b = 7"


def test_special_xml_chars_and_multiline_summary_roundtrip(tmp_path):
    f = tmp_path / "app.log"
    lines = [
        _line(sql="select * from t where a < 5 and b > 2 and c = 'x&y'", params="1",
              func="a.A.m()", url="/u?x=1&y=2"),
        _line(sql="select * from t where a < 5 and b > 2 and c = 'x&y'", params="2",
              func="b.B.m()", url="/u?x=1&y=2"),
    ]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    r = parse_logs_to_excel(f)

    wb_d = load_workbook(r.detail_path, read_only=True)
    rows = list(wb_d["SQL明细"].iter_rows(values_only=True))
    assert rows[1][0] == "select * from t where a < 5 and b > 2 and c = 'x&y'"
    assert rows[1][5] == "select * from t where a < 5 and b > 2 and c = 'x&y'"

    ws = load_workbook(r.summary_path)["SQL汇总统计"]
    assert ws["A2"].value == "select * from t where a < 5 and b > 2 and c = 'x&y'"
    assert ws["J2"].value == "a.A.m()\nb.B.m()"
    assert ws["K2"].value == "/u?x=1&y=2"


def test_cancel_checked_inside_large_single_file(tmp_path):
    from src.log_parser import _parse_file_records

    class _CancelAfterFirstCheck(Event):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls >= 1

    f = tmp_path / "huge.log"
    f.write_text("\n".join(_line() for _ in range(70_000)) + "\n", encoding="utf-8")
    with pytest.raises(ParseCancelled):
        _parse_file_records(f, cancel=_CancelAfterFirstCheck())


def test_cancel_while_writing_removes_temp_files(tmp_path):
    src = tmp_path / "logs"
    _write_logs(src, [[_line(), _line(), _line()]])
    cancel = Event()

    def progress(msg):
        if msg.startswith("[明细 SQL明细_1]"):
            cancel.set()

    with pytest.raises(ParseCancelled):
        parse_logs_to_excel(src, max_rows=1, cancel=cancel, progress=progress)
    assert not list(src.parent.rglob("*.xlsx"))
    assert not list(src.parent.rglob("*.tmp"))
