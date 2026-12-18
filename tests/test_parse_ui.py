"""②页「采集后解析」按钮与解析输出目录设置的 UI 测试。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog

from src.config import load_config

DB_LINE = (
    "2026-10-23 13:39:22.123 [exec-1] WARN hy.common - #M:DBCall# "
    "sql:select * from t where id = ?,耗时:12,参数:42,数据量:3,"
    "调用函数:com.demo.Svc.query(),接口traceId:null,接口URL:/api/q #M:END#\n"
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def page(app, monkeypatch, tmp_path):
    monkeypatch.setattr("src.config.CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr("src.config.APP_DIR", tmp_path)
    from src.ui.collect_page import CollectPage
    p = CollectPage(lambda: [])
    yield p
    p.close()
    p.deleteLater()


def _make_log_dir(base, name="2026-10-23"):
    d = base / name
    d.mkdir(parents=True)
    (d / "app_hycommon.log").write_text(DB_LINE * 2, encoding="utf-8")
    return d


def test_parse_controls_exist_with_default_sibling_output(page):
    assert page.parse_btn.text() == "采集后解析"
    assert page.parse_btn.isEnabled()
    assert page.parse_cancel_btn.isEnabled() is False
    assert page.parse_custom_cb.isChecked() is False
    assert "同级目录" in page.parse_out_label.text()
    assert page._parse_output_dir() is None


def test_custom_output_dir_choice_is_persisted_and_can_be_unchecked(
        app, page, monkeypatch, tmp_path):
    custom = tmp_path / "excel_out"
    custom.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        lambda *a, **k: str(custom))

    assert page._choose_parse_out_dir() is True
    assert page.parse_custom_cb.isChecked()
    assert page.parse_out_label.text() == str(custom)
    assert page._parse_output_dir() == custom
    cfg = load_config()
    assert cfg["parse_output_dir"] == str(custom)
    assert cfg["parse_use_custom"] is True

    # 再次构造页面时恢复勾选与目录
    from src.ui.collect_page import CollectPage
    p2 = CollectPage(lambda: [])
    try:
        assert p2.parse_custom_cb.isChecked()
        assert p2._parse_output_dir() == custom
        # 取消勾选 → 回到默认同级目录
        p2.parse_custom_cb.setChecked(False)
        assert p2._parse_output_dir() is None
        assert "同级目录" in p2.parse_out_label.text()
        assert load_config()["parse_use_custom"] is False
    finally:
        p2.close()
        p2.deleteLater()


def test_checking_custom_without_dir_cancel_keeps_default(page, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    page.parse_custom_cb.setChecked(True)
    assert page.parse_custom_cb.isChecked() is False
    assert page._parse_output_dir() is None


def test_start_parse_writes_excel_to_sibling_dir_and_logs(app, page, tmp_path):
    logs_root = tmp_path / "logs_collected"
    src = _make_log_dir(logs_root)

    page._start_parse(src)
    worker = page._parse_worker
    assert worker is not None
    assert worker.wait(15000)
    app.processEvents()

    detail = logs_root / "2026-10-23_明细.xlsx"
    summary = logs_root / "2026-10-23_汇总.xlsx"
    assert detail.exists() and summary.exists()
    assert not list(src.glob("*.xlsx"))
    assert page.parse_btn.isEnabled()
    assert page.parse_cancel_btn.isEnabled() is False
    assert page._parse_worker is None
    text = page.log_panel.toPlainText()
    assert "明细文件" in text and "汇总文件" in text
    assert "共解析 2 条明细记录，1 条汇总记录" in text


def test_start_parse_uses_custom_output_dir(app, page, monkeypatch, tmp_path):
    src = _make_log_dir(tmp_path / "logs_collected")
    custom = tmp_path / "excel_out"
    custom.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        lambda *a, **k: str(custom))
    page._choose_parse_out_dir()

    page._start_parse(src)
    worker = page._parse_worker
    assert worker.wait(15000)
    app.processEvents()

    assert (custom / "2026-10-23_明细.xlsx").exists()
    assert (custom / "2026-10-23_汇总.xlsx").exists()
    assert not (tmp_path / "logs_collected" / "2026-10-23_明细.xlsx").exists()


def test_start_parse_rejects_missing_path(app, page, tmp_path):
    page._start_parse(tmp_path / "missing")
    assert page._parse_worker is None
    assert "要解析的路径不存在" in page.log_panel.toPlainText()


def test_start_parse_existing_result_asks_before_overwrite(app, page, tmp_path):
    logs_root = tmp_path / "logs_collected"
    src = _make_log_dir(logs_root)
    (logs_root / "2026-10-23_明细.xlsx").write_bytes(b"old")
    page._confirm_overwrite = lambda paths: False

    page._start_parse(src)
    assert page._parse_worker is None
    assert (logs_root / "2026-10-23_明细.xlsx").read_bytes() == b"old"
    assert "未覆盖已有结果文件" in page.log_panel.toPlainText()


def test_start_parse_worker_error_reports_to_log(app, page, tmp_path):
    src = tmp_path / "logs"
    src.mkdir()
    (src / "empty.log").write_text("nothing\n", encoding="utf-8")
    page._start_parse(src)
    worker = page._parse_worker
    assert worker.wait(15000)
    app.processEvents()
    assert "没有找到 DBCall 记录" in page.log_panel.toPlainText()
    assert page.parse_btn.isEnabled()
