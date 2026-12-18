# 资源管控中心-k8s日志采集工具

作者：SunZH

PySide6 + paramiko 实现的 K8S 工具（Windows / macOS）。

## 四页面

1. **① 主机配置**：SSH 主机增删改、测试连接；密码 base64 存储
2. **② 日志抓取**：选主机→自动连→命名空间→默认全不选，全选/取消全选，部署名可多选（勾选即选中该部署全部 Pod），支持单 Pod 勾选，搜索框在已选基础上过滤 → 日志类别（ALL/hycommon/hyframework）＋日志目录（默认 `/opt/logs`，可改，去该目录取日志）＋日志名（非空时匹配包含该名的 `.log`）→ 并发采集。采集完自动收尾：所有 `.log` 按 `<部署名>_<文件名>` 打平汇总到 `<存储目录>/logs_collected/<日期>/`，并附 `pods_manifest.json` 与 `_copy_log.txt`；中间的 `<日期>/<命名空间>/<部署名>/<Pod>/` 目录树随后清理，**不打压缩包**（收件方不必装解压软件）。输出框逐 Pod 显示文件数与总大小，结束时汇总；另提供「采集后解析」按钮：选择要解析的日志文件夹或单个 `.log` 文件，解析 `#M:DBCall#` SQL 记录生成 `<名称>_明细.xlsx` 与 `<名称>_汇总.xlsx`，默认输出到待解析路径的同级目录，也可勾选「结果另存到」指定目录
3. **③ 查询分析**：2 条条件过滤（等于/包含）/ 分组统计（文本结果）/ 关键字全字段模糊搜索 / 双击明细查看（含中文字段说明）/ 结果导出 HTML
4. **④ SSH 运维**：顶部选主机→自动连→命名空间后，任选预置日常运维命令（集群/节点/应用/存储四大类）或输入自定义命令，一键 SSH 到 MASTER 执行并回显结果；「管理运维项」支持新增/编辑/删除/停用（停用不下拉显示）/恢复默认，持久化到 config.json；结果支持导出 Excel（每命令一个工作表 + 汇总表）或导出 HTML；含停止按钮中断长命令

## 运行

```bash
python -m pip install -r requirements.txt
python main.py
```

## 界面图标

- 按钮/导航/下拉箭头图标使用 [Feather Icons](https://feathericons.com/)（MIT 协议，可商用），已随 `assets/icons/` 打包
- 源码：`scripts/fetch_icons.py` 从 jsdelivr CDN 下载 SVG 并用 QtSvg 渲染成双色 PNG（`accent` 主色蓝 / `white` 白底用）
- 运行时图标缺失会自动降级为空图标（界面不报错）；需要增加/更换图标见 [`assets/icons/README.md`](assets/icons/README.md)

## 测试

```bash
python -m pytest -v
```

## 说明

- 采集结果最终只落一个文件夹：`<存储目录>/logs_collected/<日期>/`（存储目录默认 = 软件所在目录，可在页面②指定；跨 Windows / macOS）。采集过程中的 `<日期>/<命名空间>/<部署名>/<Pod>/` 目录树在汇总完成后自动清理，**不打压缩包**
- 汇总目录内容：所有 `.log` 打平成 `<部署名>_<文件名>`（同部署重名自动加 `_1`/`_2`）＋ `pods_manifest.json`（完整 Pod JSON + 摘要 + 采集状态）＋ `_copy_log.txt`（每个文件的来源清单）
- 采集优先用 `tar czf -` 流式下载 + 4 线程并发（先探测容器内有无 `tar`）；容器里没有 `tar`（精简镜像/busybox）时自动降级为逐文件读取、本地重新打包，采集结果与目录布局完全一致
- 配置存 `~/.k8s_log_getter/config.json`，软件自身日志存 `~/.k8s_log_getter/logs/app.log`
- 采集后解析（独立脚本 `parse_log2excel.py` 已融合进 `src/log_parser.py`，纯标准库流式写 xlsx，不依赖 pandas / openpyxl）：生成两个 Excel —— `*_明细.xlsx`（SQL语句/耗时/参数/数据量/调用函数/SQL文本(替换参数)）与 `*_汇总.xlsx`（按 SQL 汇总执行次数、最后执行时间、耗时与数据量的平均/最大/最小、涉及调用函数、涉及接口URL）；单 Sheet 超过 1,000,000 行自动拆分成 `_1`/`_2`…；后台线程执行、可取消，解析输出默认落在待解析文件夹的同级目录，勾选「结果另存到」可选自定义输出目录（持久化到 config.json 的 `parse_output_dir` / `parse_use_custom`）

## 打包

- 打包说明见 [`docs/PACKAGING.md`](docs/PACKAGING.md)
- Windows：运行 `build.bat`；macOS：运行 `./build.sh`
- 打包产物在 `build/`、`dist/`（不入 git）
