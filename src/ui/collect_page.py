# src/ui/collect_page.py
import datetime
import logging
from pathlib import Path
from threading import Event

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import (QBrush, QColor, QStandardItem,
                           QStandardItemModel)
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QGroupBox,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox,
                               QProgressBar, QPushButton, QVBoxLayout, QWidget)

from ..collector import Collector, finish_collection
from ..config import load_config, save_config, software_dir
from ..k8s_client import PATTERN_MAP, build_log_pattern, get_pods_meta
from ..log_parser import (ParseCancelled, default_output_base,
                          make_output_paths, parse_logs_to_excel)
from ..models import DEFAULT_LOG_DIR, CollectSummary, CollectTask, human_size
from ..ssh_client import SSHClient
from .host_ns_selector import HostNamespaceSelector
from .icons import set_icon
from .log_panel import LogPanel
from .style import SELECT_BG

log = logging.getLogger("collect_page")


class CheckableCombo(QComboBox):
    """支持勾选多值的下拉框：点击项切换勾选，弹层保持打开方便连续多选。

    勾选结果通过 itemsToggled 通知；勾选某个部署名即选中该部署名下全部 Pod。
    """

    itemsToggled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._model = QStandardItemModel(self)
        self.setModel(self._model)
        self._model.itemChanged.connect(lambda _i: self.itemsToggled.emit())
        self.view().pressed.connect(self._on_pressed)
        self._keep_open = False
        # 项是运行时动态加载的：用 AdjustToContents 让下拉宽度随选中文本自适应，
        # 避免长部署名/长命名空间被截断（默认 AdjustToContentsOnFirstShow 只算首显）
        self.setSizeAdjustPolicy(QComboBox.AdjustToContents)

    def add_checkable_item(self, text, user_data=None):
        self.addItem(text)
        item = self._model.item(self.count() - 1)
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        item.setCheckState(Qt.Unchecked)          # 默认全部不勾选
        if user_data is not None:
            item.setData(user_data, Qt.UserRole)

    def checked_items(self) -> list[str]:
        return [self._model.item(r).text()
                for r in range(self._model.rowCount())
                if self._model.item(r).checkState() == Qt.Checked]

    def _on_pressed(self, index):
        item = self._model.itemFromIndex(index)
        if item is None or not (item.flags() & Qt.ItemIsUserCheckable):
            return
        item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked
                           else Qt.Checked)
        self._keep_open = True                    # 本次点击不收起弹层

    def hidePopup(self):
        if self._keep_open:
            self._keep_open = False
            return
        super().hidePopup()


class _CollectWorker(QThread):
    progress = Signal(object)                  # CollectResult
    finished_ok = Signal(object, object, object)  # (results, metas, summary)
    error = Signal(str)

    def __init__(self, tasks, metas, output_base, namespace, ssh_provider,
                 dest_dir=None, parent=None):
        super().__init__(parent)
        self.tasks = tasks
        self.metas = metas
        self.output_base = output_base
        self.namespace = namespace
        self.ssh_provider = ssh_provider
        self.dest_dir = dest_dir    # logs_collected/<日期>，采集收尾的最终落点
        self.aggregate = None       # finish_collection 结果 dict，成功时不为空
        self.aggregate_error = ""   # 收尾失败原因
        self.cancel = Event()

    def cancel_request(self):
        self.cancel.set()

    def run(self):
        try:
            collector = Collector(self.ssh_provider, self.output_base, max_workers=4)
            results = collector.run(self.tasks, on_progress=self.progress.emit, cancel=self.cancel)
            summary = CollectSummary.build(results)
            if self.dest_dir is not None:
                try:
                    self.aggregate = finish_collection(
                        self.output_base, self.dest_dir, self.namespace,
                        self.metas, results)
                except Exception as e:
                    log.exception("汇总日志失败")
                    self.aggregate_error = str(e)
            self.finished_ok.emit(results, self.metas, summary)
        except Exception as e:
            self.error.emit(str(e))


class _ParseWorker(QThread):
    """后台解析 DBCall 日志并生成明细/汇总 Excel（避免阻塞界面）。"""

    message = Signal(str)          # 进度/结果文本
    finished_ok = Signal(object)   # ParseResult
    cancelled = Signal()
    error = Signal(str)

    def __init__(self, input_path, output_base, parent=None):
        super().__init__(parent)
        self.input_path = Path(input_path)
        self.output_base = Path(output_base)
        self.cancel = Event()

    def cancel_request(self):
        self.cancel.set()

    def run(self):
        try:
            result = parse_logs_to_excel(
                self.input_path,
                output_base=self.output_base,
                progress=self.message.emit,
                cancel=self.cancel,
            )
            self.finished_ok.emit(result)
        except ParseCancelled:
            self.cancelled.emit()
        except Exception as e:
            log.exception("解析日志失败")
            self.error.emit(str(e))


class CollectPage(QWidget):
    def __init__(self, hosts_provider, parent=None):
        super().__init__(parent)
        self._worker = None
        self._parse_worker = None
        self.metas = []
        cfg = load_config()
        # 默认存储目录 = 软件所在目录；用户指定 output_dir 时跟随指定目录
        self.out_dir = Path(cfg.get("output_dir") or str(software_dir()))
        # 解析结果另存目录（可选）；未设置时默认写到待解析路径的同级目录
        raw_parse_dir = (cfg.get("parse_output_dir") or "").strip()
        self.parse_custom_dir = Path(raw_parse_dir) if raw_parse_dir else None
        self._parse_use_custom = bool(cfg.get("parse_use_custom") and self.parse_custom_dir)

        root = QVBoxLayout(self)
        self.selector = HostNamespaceSelector(hosts_provider, self)
        root.addWidget(self.selector)

        out_row = QHBoxLayout()
        out_row.addWidget(QLabel("存储目录:"))
        self.out_label = QLabel()
        out_row.addWidget(self.out_label, 1)
        self.choose_btn = QPushButton("选择存储目录")
        set_icon(self.choose_btn, "folder")
        self.choose_btn.setToolTip("采集结果的本地存储位置")
        out_row.addWidget(self.choose_btn)
        root.addLayout(out_row)

        src_row = QHBoxLayout()
        src_row.addWidget(QLabel("日志目录:"))
        self.log_dir_edit = QLineEdit()
        self.log_dir_edit.setText(cfg.get("log_dir") or DEFAULT_LOG_DIR)
        self.log_dir_edit.setPlaceholderText("Pod 内日志目录，留空默认 /opt/logs")
        self.log_dir_edit.setMinimumWidth(220)
        self.log_dir_edit.setToolTip("远端 Pod 内的日志目录，采集时 cd 到该目录取日志")
        src_row.addWidget(self.log_dir_edit)
        src_row.addSpacing(16)
        src_row.addWidget(QLabel("日志名:"))
        self.log_name_edit = QLineEdit()
        self.log_name_edit.setPlaceholderText("非空时匹配包含该名的 .log")
        self.log_name_edit.setMinimumWidth(180)
        self.log_name_edit.setToolTip("输入非空时，只匹配文件名包含该字的 .log（如 err → *err*.log）")
        src_row.addWidget(self.log_name_edit)
        src_row.addStretch(1)
        root.addLayout(src_row)

        agg_row = QHBoxLayout()
        agg_label = QLabel("采集结果直接落到存储目录下的 logs_collected/<日期>/（不打压缩包）")
        agg_label.setToolTip(
            "采集完成后所有 .log 汇总复制到 logs_collected/<日期>/，并附 "
            "pods_manifest.json 与 _copy_log.txt；中间的日期目录树随后清理\n"
            f"当前存储目录: {self.out_dir}")
        agg_row.addWidget(agg_label)
        agg_row.addStretch(1)
        root.addLayout(agg_row)

        parse_row = QHBoxLayout()
        parse_row.addWidget(QLabel("日志解析:"))
        self.parse_btn = QPushButton("采集后解析")
        set_icon(self.parse_btn, "file-text")
        self.parse_btn.setToolTip(
            "解析日志中的 #M:DBCall# SQL 记录，生成 *_明细.xlsx 与 *_汇总.xlsx\n"
            "点击后选择要解析的日志文件夹或单个日志文件")
        self.parse_cancel_btn = QPushButton("取消解析")
        set_icon(self.parse_cancel_btn, "x")
        self.parse_cancel_btn.setEnabled(False)
        self.parse_cancel_btn.setToolTip("停止正在进行的日志解析")
        parse_row.addWidget(self.parse_btn)
        parse_row.addWidget(self.parse_cancel_btn)
        parse_row.addSpacing(16)
        self.parse_custom_cb = QCheckBox("结果另存到")
        self.parse_custom_cb.setToolTip(
            "勾选后解析结果写到指定目录；不勾选默认写到待解析路径的同级目录")
        self.parse_custom_cb.setChecked(self._parse_use_custom)
        parse_row.addWidget(self.parse_custom_cb)
        self.parse_out_label = QLabel()
        self.parse_out_label.setMinimumWidth(200)
        parse_row.addWidget(self.parse_out_label, 1)
        self.choose_parse_out_btn = QPushButton("选择输出目录")
        set_icon(self.choose_parse_out_btn, "folder")
        self.choose_parse_out_btn.setToolTip("选择解析结果 Excel 的另存目录（会记住）")
        parse_row.addWidget(self.choose_parse_out_btn)
        root.addLayout(parse_row)

        pod_group = QGroupBox("Pod 选择")
        pod_layout = QVBoxLayout(pod_group)
        mode_row = QHBoxLayout()
        self.select_all_btn = QPushButton("全选")        # 选择全部 Pod
        set_icon(self.select_all_btn, "check-square")
        self.select_all_btn.setToolTip("勾选全部 Pod（可再配合右侧过滤收窄）")
        self.deselect_all_btn = QPushButton("取消全选")
        set_icon(self.deselect_all_btn, "square")
        self.deselect_all_btn.setToolTip("取消全部勾选")
        mode_row.addWidget(self.select_all_btn)
        mode_row.addWidget(self.deselect_all_btn)
        mode_row.addSpacing(16)
        mode_row.addWidget(QLabel("部署名(可多选):"))
        self.deploy_combo = CheckableCombo()             # 勾选部署名=选中其全部 Pod
        self.deploy_combo.setMinimumWidth(240)
        self.deploy_combo.setMaximumWidth(420)
        self.deploy_combo.setToolTip("勾选部署名 = 选中该部署下全部 Pod；支持多选")
        mode_row.addWidget(self.deploy_combo)
        mode_row.addStretch(1)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("在已选基础上过滤：搜索 Pod 名 / 部署名...")
        self.search_edit.setMinimumWidth(220)
        self.search_edit.setToolTip("只缩窄可见范围：采集 = 已勾选 ∩ 可见")
        mode_row.addWidget(self.search_edit)
        pod_layout.addLayout(mode_row)
        self.pod_list = QListWidget()
        self.pod_list.setSelectionMode(QListWidget.NoSelection)
        self.pod_list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.pod_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        pod_layout.addWidget(self.pod_list, 1)
        root.addWidget(pod_group, 1)

        cat_row = QHBoxLayout()
        cat_row.addWidget(QLabel("日志类别:"))
        self.cat_combo = QComboBox()
        self.cat_combo.addItems(list(PATTERN_MAP.keys()))
        self.cat_combo.setMinimumWidth(150)
        self.cat_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        cat_row.addWidget(self.cat_combo)
        cat_row.addStretch(1)
        self.start_btn = QPushButton("开始采集")
        self.start_btn.setProperty("primary", True)
        set_icon(self.start_btn, "download", color="white")
        self.start_btn.setToolTip("并发拉取所选 Pod 的日志并汇总到 logs_collected/<日期>/")
        self.cancel_btn = QPushButton("取消")
        set_icon(self.cancel_btn, "x")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setToolTip("停止正在进行的采集")
        cat_row.addWidget(self.start_btn)
        cat_row.addWidget(self.cancel_btn)
        root.addLayout(cat_row)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        root.addWidget(self.progress)

        self.log_panel = LogPanel()
        root.addWidget(self.log_panel, 1)

        self.selector.connectionFailed.connect(self._on_error)
        # 命名空间下拉切换时重载 Pod 列表（选中即加载）
        self.selector.ns_combo.currentIndexChanged.connect(lambda _i: self._load_pods())
        self.choose_btn.clicked.connect(self._choose_dir)
        self.parse_btn.clicked.connect(self._on_parse_clicked)
        self.parse_cancel_btn.clicked.connect(self._cancel_parse)
        self.parse_custom_cb.toggled.connect(self._on_parse_custom_toggled)
        self.choose_parse_out_btn.clicked.connect(self._choose_parse_out_dir)
        self.start_btn.clicked.connect(self.start_collect)
        self.cancel_btn.clicked.connect(self._cancel)
        self.deploy_combo.itemsToggled.connect(self._on_deploy_toggled)
        self.search_edit.textChanged.connect(lambda _t: self._update_visibility())
        self.select_all_btn.clicked.connect(self._on_select_all)
        self.deselect_all_btn.clicked.connect(self._on_deselect_all)
        self.pod_list.itemChanged.connect(self._on_pod_item_changed)

        self._update_out_label()
        self._update_parse_out_label()

    def _update_out_label(self):
        self.out_label.setText(str(self.out_dir))

    # ---------------- 采集后解析（DBCall → 明细/汇总 Excel） ----------------

    def _update_parse_out_label(self):
        if self.parse_custom_cb.isChecked() and self.parse_custom_dir:
            self.parse_out_label.setText(str(self.parse_custom_dir))
            tip = f"解析结果输出目录: {self.parse_custom_dir}"
        elif self.parse_custom_cb.isChecked():
            self.parse_out_label.setText("（未选择目录）")
            tip = "尚未选择解析结果输出目录"
        else:
            self.parse_out_label.setText("默认：待解析路径的同级目录")
            tip = "解析结果默认写到待解析文件夹（或文件）的同级目录"
        self.parse_out_label.setToolTip(tip)

    def _parse_output_dir(self):
        """当前生效的自定义解析输出目录；未启用另存时返回 None（用同级目录）。"""
        if self.parse_custom_cb.isChecked() and self.parse_custom_dir:
            return self.parse_custom_dir
        return None

    def _save_parse_settings(self):
        data = load_config()
        data["parse_output_dir"] = str(self.parse_custom_dir) if self.parse_custom_dir else ""
        data["parse_use_custom"] = bool(self._parse_use_custom)
        save_config(data)

    def _choose_parse_out_dir(self) -> bool:
        start = str(self.parse_custom_dir or self.out_dir)
        d = QFileDialog.getExistingDirectory(self, "选择解析结果输出目录", start)
        if not d:
            return False
        self.parse_custom_dir = Path(d)
        self._parse_use_custom = True
        self.parse_custom_cb.blockSignals(True)
        self.parse_custom_cb.setChecked(True)
        self.parse_custom_cb.blockSignals(False)
        self._save_parse_settings()
        self._update_parse_out_label()
        return True

    def _on_parse_custom_toggled(self, checked):
        if checked and not self.parse_custom_dir:
            if not self._choose_parse_out_dir():
                # 没选目录就取消勾选，回到默认（同级目录）
                self.parse_custom_cb.blockSignals(True)
                self.parse_custom_cb.setChecked(False)
                self.parse_custom_cb.blockSignals(False)
                self._parse_use_custom = False
                self._save_parse_settings()
                self._update_parse_out_label()
                return
        self._parse_use_custom = checked
        self._save_parse_settings()
        self._update_parse_out_label()

    def _parse_start_dir(self) -> str:
        cfg = load_config()
        last = (cfg.get("parse_last_dir") or "").strip()
        if last and Path(last).exists():
            return last
        dest = getattr(self, "_dest_dir", None)
        if dest is not None and Path(dest).exists():
            return str(dest)
        return str(self.out_dir)

    def _on_parse_clicked(self):
        """「采集后解析」按钮：弹出菜单选择解析文件夹或单个文件。"""
        menu = QMenu(self)
        act_dir = menu.addAction("选择日志文件夹...")
        act_file = menu.addAction("选择日志文件...")
        chosen = menu.exec(self.parse_btn.mapToGlobal(
            self.parse_btn.rect().bottomLeft()))
        if chosen is act_dir:
            self._parse_dir_dialog()
        elif chosen is act_file:
            self._parse_file_dialog()

    def _parse_dir_dialog(self):
        d = QFileDialog.getExistingDirectory(
            self, "选择要解析的日志文件夹", self._parse_start_dir())
        if d:
            self._start_parse(Path(d))

    def _parse_file_dialog(self):
        start = self._parse_start_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, "选择要解析的日志文件", start,
            "日志文件 (*.log *.txt);;所有文件 (*)")
        if path:
            self._start_parse(Path(path))

    def _confirm_overwrite(self, paths) -> bool:
        names = "\n".join(str(p) for p in paths)
        return QMessageBox.question(
            self, "覆盖已有结果",
            f"以下解析结果文件已存在，是否覆盖？\n{names}") == QMessageBox.Yes

    def _start_parse(self, input_path):
        """启动后台解析：结果默认落在输入路径的同级目录，或自定义输出目录。"""
        input_path = Path(input_path)
        if self._parse_worker is not None and self._parse_worker.isRunning():
            self._on_error("正在解析中，请等待完成或取消后再试")
            return
        if not input_path.exists():
            self._on_error(f"要解析的路径不存在: {input_path}")
            return

        out_dir = self._parse_output_dir()
        output_base = default_output_base(input_path, out_dir)
        detail_path, summary_path = make_output_paths(output_base)
        existing = [p for p in (detail_path, summary_path) if p.exists()]
        if existing and not self._confirm_overwrite(existing):
            self.log_panel.append_log("[解析] 已取消（未覆盖已有结果文件）")
            return

        # 记住上次解析位置，下次对话框直接定位
        data = load_config()
        last = str(input_path if input_path.is_dir() else input_path.parent)
        if data.get("parse_last_dir") != last:
            data["parse_last_dir"] = last
            save_config(data)

        self.parse_btn.setEnabled(False)
        self.parse_cancel_btn.setEnabled(True)
        self.log_panel.append_log(f"[解析] 开始解析：{input_path}")
        self.log_panel.append_log(f"[解析] 输出目录：{output_base.parent}")

        worker = _ParseWorker(input_path, output_base, parent=self)
        worker.message.connect(self._on_parse_message)
        # 带上 worker 身份：旧线程迟到的信号不会误清新任务的按钮状态
        worker.finished_ok.connect(lambda res, w=worker: self._on_parse_finished(w, res))
        worker.cancelled.connect(lambda w=worker: self._on_parse_cancelled(w))
        worker.error.connect(lambda msg, w=worker: self._on_parse_error(w, msg))
        self._parse_worker = worker
        worker.start()

    def _reset_parse_buttons(self, worker=None):
        if worker is not None and worker is not self._parse_worker:
            return
        self.parse_btn.setEnabled(True)
        self.parse_cancel_btn.setEnabled(False)
        self._parse_worker = None

    def _on_parse_message(self, msg):
        self.log_panel.append_log(f"[解析] {msg}")

    def _on_parse_finished(self, worker, result):
        self._reset_parse_buttons(worker)

    def _on_parse_cancelled(self, worker):
        if worker is not self._parse_worker:
            return
        self._reset_parse_buttons(worker)
        self.log_panel.append_log("[解析] 已取消，未生成结果文件")

    def _on_parse_error(self, worker, msg):
        if worker is not self._parse_worker:
            return
        self._reset_parse_buttons(worker)
        self.log_panel.append_log(f"[错误] 解析失败: {msg}")

    def _cancel_parse(self):
        if self._parse_worker:
            self._parse_worker.cancel_request()
            self.log_panel.append_log("[解析] 取消请求已发送，正在停止...")

    def _choose_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择存储目录", str(self.out_dir))
        if d:
            self.out_dir = Path(d)
            data = load_config()
            data["output_dir"] = str(self.out_dir)
            save_config(data)
            self._update_out_label()

    def _load_pods(self):
        ns = self.selector.ns_combo.currentText()
        if not ns:
            return
        try:
            self.metas = get_pods_meta(self.selector.client(), ns)
        except Exception as e:
            self._on_error(f"加载 Pod 失败: {e}")
            return
        self.pod_list.clear()
        # 重建部署名多选下拉（全部默认不勾选）；blockSignals 避免重建过程触发勾选逻辑
        self.deploy_combo.blockSignals(True)
        self.deploy_combo.clear()
        for deploy in sorted({pm.deploy_name for pm in self.metas}):
            self.deploy_combo.add_checkable_item(deploy)
        self.deploy_combo.blockSignals(False)
        for pm in self.metas:
            item = QListWidgetItem(f"[{pm.deploy_name}]  {pm.name}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)   # 默认全部不勾选
            item.setData(Qt.UserRole, pm.name)
            item.setData(Qt.UserRole + 1, pm.deploy_name)   # 部署名，供按部署名勾选
            self.pod_list.addItem(item)
        self._update_visibility()
        self.log_panel.append_log(f"命名空间 {ns} 共加载 {len(self.metas)} 个 Pod")

    def _update_visibility(self):
        """搜索框只缩窄可见范围（隐藏不匹配行）；采集 = 已勾选 ∩ 可见。"""
        text = self.search_edit.text().strip().lower()
        for i in range(self.pod_list.count()):
            item = self.pod_list.item(i)
            item.setHidden(bool(text and text not in item.text().lower()))

    def _on_deploy_toggled(self):
        """部署名多选变化：勾选=选中该部署全部 Pod，取消=取消该部署全部 Pod。"""
        model = self.deploy_combo.model()
        for r in range(model.rowCount()):
            d_item = model.item(r)
            if not (d_item.flags() & Qt.ItemIsUserCheckable):
                continue
            target = d_item.checkState() == Qt.Checked
            for i in range(self.pod_list.count()):
                item = self.pod_list.item(i)
                if item.data(Qt.UserRole + 1) == d_item.text():
                    item.setCheckState(Qt.Checked if target else Qt.Unchecked)
        self._update_visibility()

    def _sync_deploy_combo(self):
        """让部署名勾选状态与 Pod 实际勾选同步：某部署全部勾选才显示勾选。"""
        by_deploy: dict[str, list[bool]] = {}
        for i in range(self.pod_list.count()):
            item = self.pod_list.item(i)
            by_deploy.setdefault(item.data(Qt.UserRole + 1), []).append(
                item.checkState() == Qt.Checked)
        self.deploy_combo.blockSignals(True)
        model = self.deploy_combo.model()
        for r in range(model.rowCount()):
            item = model.item(r)
            states = by_deploy.get(item.text())
            if states:
                item.setCheckState(Qt.Checked if all(states) else Qt.Unchecked)
        self.deploy_combo.blockSignals(False)

    def _on_select_all(self):
        """全选 = 选择全部 Pod（含被搜索过滤隐藏的；采集时仍按可见范围收窄）。"""
        for i in range(self.pod_list.count()):
            item = self.pod_list.item(i)
            if item.flags() & Qt.ItemIsUserCheckable:
                item.setCheckState(Qt.Checked)
        self._sync_deploy_combo()

    def _on_deselect_all(self):
        for i in range(self.pod_list.count()):
            item = self.pod_list.item(i)
            if item.flags() & Qt.ItemIsUserCheckable:
                item.setCheckState(Qt.Unchecked)
        self._sync_deploy_combo()

    def _on_pod_item_changed(self, item):
        """勾选/取消时切换条目背景色并同步部署名勾选状态。"""
        if item.checkState() == Qt.Checked:
            item.setBackground(QBrush(QColor(SELECT_BG)))
        else:
            item.setBackground(QBrush())
        self._sync_deploy_combo()

    def _selected_pods(self):
        """采集集 = 已勾选且当前可见的 Pod（过滤在已选基础上缩窄）。"""
        return [self.pod_list.item(i).data(Qt.UserRole)
                for i in range(self.pod_list.count())
                if not self.pod_list.item(i).isHidden()
                and self.pod_list.item(i).checkState() == Qt.Checked]

    def _source_settings(self) -> tuple[str, str]:
        """采集来源：日志目录（留空默认 /opt/logs）+ 远端 tar 通配符。"""
        log_dir = self.log_dir_edit.text().strip() or DEFAULT_LOG_DIR
        pattern = build_log_pattern(self.cat_combo.currentText(),
                                    self.log_name_edit.text().strip())
        return log_dir, pattern

    def _build_tasks(self, ns: str, pod_names: list[str]) -> list[CollectTask]:
        """按当前页面设置构建采集任务（类别/日志目录/日志名）。"""
        log_dir, pattern = self._source_settings()
        by_name = {pm.name: pm for pm in self.metas}
        return [CollectTask(pod_name=n, deploy_name=by_name[n].deploy_name,
                            namespace=ns, pattern=pattern, log_dir=log_dir)
                for n in pod_names]

    def start_collect(self):
        ns = self.selector.ns_combo.currentText()
        if not ns or not self.metas:
            self._on_error("请先选择命名空间并加载 Pod")
            return
        pod_names = self._selected_pods()
        if not pod_names:
            self._on_error("没有选中的 Pod")
            return
        host = self.selector.current_host()
        if host is None:
            self._on_error("未选择主机")
            return
        category = self.cat_combo.currentText()
        tasks = self._build_tasks(ns, pod_names)
        log_dir, _pattern = self._source_settings()
        # 记住日志目录设置，下次打开沿用（日志名属临时过滤，不持久化）
        data = load_config()
        if data.get("log_dir") != log_dir:
            data["log_dir"] = log_dir
            save_config(data)
        # 快照采集开始时刻的日期，应用跨午夜时避免落到昨天的目录
        self._date = datetime.datetime.now().strftime("%Y-%m-%d")
        date_dir = self.out_dir / self._date
        date_dir.mkdir(parents=True, exist_ok=True)
        self.progress.setRange(0, len(tasks))
        self.progress.setValue(0)
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.log_panel.clear_log()
        name = self.log_name_edit.text().strip() or "全部"
        self.log_panel.append_log(
            f"开始采集：{len(tasks)} 个 Pod，类别={category}，"
            f"日志目录={log_dir}，日志名={name}，存储={self.out_dir}")

        # 快照采集收尾的最终落点：存储目录/logs_collected/<日期>/（不再打 zip）。
        # 命名空间/任务在 start 时刻就作为构造参数交给工作线程，采集期间用户切换
        # 界面选择不影响本批任务（工厂由线程池调用，绝不能跨线程访问 Qt 控件）。
        self._dest_dir = self.out_dir / "logs_collected" / self._date

        def _factory():
            return SSHClient(host.ip, host.port, host.username, host.password).connect()

        self._worker = _CollectWorker(
            tasks, self.metas, self.out_dir / self._date, ns, _factory,
            dest_dir=self._dest_dir, parent=self)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(self._on_finished)
        self._worker.error.connect(self._on_worker_error)
        self._worker.start()

    def _on_progress(self, result):
        if result.ok:
            self.log_panel.append_log(
                f"  ✓ {result.pod_name}：{result.file_count} 个文件，"
                f"{human_size(result.total_bytes)}")
        else:
            self.log_panel.append_log(f"  - {result.pod_name}：{result.error}")
        self.progress.setValue(self.progress.value() + 1)

    def _on_finished(self, results, metas, summary):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        # manifest 写进汇总目录、中间日期目录树清理，都在工作线程的收尾里完成（见 finish_collection）
        self.log_panel.append_log(
            f"汇总：共 {summary.total} 个 Pod，成功 {summary.ok}，"
            f"失败 {summary.failed}，跳过 {summary.skipped}，"
            f"日志总大小 {human_size(summary.total_bytes)}")
        # 汇总结果就是最终产物（工作线程已汇总 + 写 manifest + 清理中间目录，这里只读结果 + 记日志）
        worker = self._worker
        if worker is not None and worker.aggregate:
            agg = worker.aggregate
            self.log_panel.append_log(
                f"采集结果：{agg['files']} 个 .log 已汇总到 {agg['dest_dir']}"
                + (f"（{agg['errors']} 个失败）" if agg["errors"] else ""))
            self.log_panel.append_log(
                "目录内附 pods_manifest.json（Pod 摘要）与 _copy_log.txt（来源清单）")
        elif worker is not None and worker.aggregate_error:
            self.log_panel.append_log(
                f"[错误] 汇总失败：{worker.aggregate_error}（中间目录已保留，未清理）")
        self._worker = None

    def _cancel(self):
        if self._worker:
            self._worker.cancel_request()
            self.log_panel.append_log("取消请求已发送，正在停止...")

    def closeEvent(self, event):
        # 关闭窗口时停止仍在运行的采集/解析线程，避免 "QThread: Destroyed while thread is still running"
        if self._worker and self._worker.isRunning():
            self._worker.cancel_request()
            self._worker.wait(3000)
        self._worker = None
        if self._parse_worker and self._parse_worker.isRunning():
            self._parse_worker.cancel_request()
            self._parse_worker.wait(5000)
        self._parse_worker = None
        super().closeEvent(event)

    def _on_error(self, msg):
        self.log_panel.append_log(f"[错误] {msg}")

    def _on_worker_error(self, msg):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.log_panel.append_log(f"[错误] {msg}")
        self._worker = None
