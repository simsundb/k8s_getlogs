#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
upload_offline.py —— 统一离线包上传脚本（仅维护者/Claude 内部使用，不面向新手）

作者：SunZH | 部门：资源管控中心

==============================================================
它是什么
--------------------------------------------------------------
统一离线部署方案共 3 个脚本（每个项目目录与 02.ai_project 根目录各有一份）：
  1) pack_offline.py  ：本机打包，生成离线包 + SHA256SUMS.txt
  2) upload_offline.py：本脚本，内部辅助上传，把已打好的离线包传到 86 / 50
  3) appctl.sh        ：服务器端统一启动/状态/停止/重启/指定端口

本脚本**不是给新手用户用的**：它需要读取本机已有的服务器登录配置
（默认读取 workspace/db_diff/data/deploy.json 与 deploy_50.json，均为本地
gitignore 文件，脚本内不保存任何密码），或通过环境变量传入密码。
正式交付/文档仍推荐人工 scp 拷贝；本脚本只是维护者自用的自动化工具。

==============================================================
环境变量（可选，优先级高于本地配置文件）
--------------------------------------------------------------
  UPLOAD_PASSWORD_86   86 服务器 root 密码
  UPLOAD_PASSWORD_50   50 服务器 root 密码
  SSH 免密可用时不设置密码也可以（脚本会自动使用密钥登录）

本地配置文件（任一存在即可，字段：host/user/password/ssh_port）：
  <workspace>/db_diff/data/deploy.json       → 86 配置
  <workspace>/db_diff/data/deploy_50.json    → 50 配置

==============================================================
用法示例
--------------------------------------------------------------
  # 先打包（默认输出到 offline_packages/）
  python3 pack_offline.py

  # 预览将上传哪些文件（不连接服务器）
  python3 upload_offline.py --dry-run

  # 默认：全部项目 → 86(x86_64) + 50(aarch64)，上传到远端 /opt/offline_packages 并校验 sha256
  python3 upload_offline.py

  # 只传某个项目 / 某台服务器
  python3 upload_offline.py --project db_diff --target 50

  # 上传后同时解压到 /opt/<项目>（不启动服务；启动仍用 appctl.sh）
  python3 upload_offline.py --target 50 --deploy

  # ★ 快速发布（推荐日常改代码后使用）：rsync 增量同步源码 + 重启服务
  #   只传输改动的文件（不看 40MB 离线包、不重传 Python 运行时/wheels），远端 vendor/、
  #   .venv/、data/、logs/、run/、.env、config/ 等运行期目录完全不受影响
  python3 upload_offline.py --project gk_tools --target 86 --fast

  # 源码同步并删除远端多余旧文件（谨慎使用；运行期目录/敏感文件受 exclude 保护）
  python3 upload_offline.py --project gk_tools --target 86 --sync --prune --restart

  # 只同步源码不重启 / 只重启不同步
  python3 upload_offline.py --project gk_tools --target 86 --sync
  python3 upload_offline.py --project gk_tools --target 86 --restart

  # 指定远端暂存目录 / 测试安装根目录（仅用于测试，不改正式 /opt）
  python3 upload_offline.py --project db_diff --target 50 \
      --stage-dir /tmp/offline_packages --deploy --install-root /tmp/test_opt

  # 查看目标配置来源（不显示密码）
  python3 upload_offline.py --list-targets

==============================================================
安全说明
--------------------------------------------------------------
  - 密码只通过环境变量传给 sshpass，不写入命令行参数、不打印到屏幕。
  - 不上传任何密码/密钥文件；只上传 offline_packages/ 下的 tar.gz。
  - 离线包本身仍按 pack_offline.py 的规则排除配置/密钥（db_monitor_dsh 沿用原规则）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
# 受管项目清单（必须与下方 PROJECTS 的 key 完全一致；新增项目时两处一起改）
PROJECT_NAMES = ("db_diff", "analyze_scheduler", "db_monitor_dsh", "gk_url",
                 "gk_git_check", "gk_files", "gk_tools", "release_console", "gauss_check")


def _detect_workspace() -> Tuple[Path, Optional[str]]:
    """脚本既可放在 02.ai_project 根目录，也可拷贝到各受管项目目录同步使用。
    先按「当前目录名是否受管项目」判断（支持任意一个项目目录，含 release_console），
    再按「根目录下是否同时存在多个受管项目目录」兜底。"""
    if ROOT.name in PROJECT_NAMES and not all((ROOT / name).is_dir() for name in PROJECT_NAMES):
        return ROOT.parent, ROOT.name
    if all((ROOT / name).is_dir() for name in PROJECT_NAMES):
        return ROOT, None
    if any((ROOT / name).is_dir() for name in PROJECT_NAMES):
        return ROOT, None
    return ROOT, None


WORKSPACE, CURRENT_PROJECT = _detect_workspace()

PROJECTS: Dict[str, Dict[str, object]] = {
    "db_diff": {
        "label": "db_diff 对象变更管理平台",
        "prefix": "",
        "ports": {"86": 8001, "50": 8013},
    },
    "analyze_scheduler": {
        "label": "analyze_scheduler 表分析调度平台",
        "prefix": "analyze_scheduler/",
        "ports": {"86": 8002, "50": 8003},
    },
    "db_monitor_dsh": {
        "label": "db_monitor_dsh GaussDB 监控大屏",
        "prefix": "",
        "ports": {"86": 8004, "50": 8004},
    },
    "gk_url": {
        "label": "gk_url 内网地址导航中心",
        "prefix": "",
        "ports": {"86": 8011, "50": 8011},
    },
    "gk_git_check": {
        "label": "gk_git_check GIT仓库巡检与治理平台",
        "prefix": "",
        "ports": {"86": 8006, "50": 8006},
    },
    "gk_files": {
        "label": "gk_files 文件页面管理（全文检索）",
        "prefix": "",
        "ports": {"86": 8013, "50": 8013},
    },
    "gk_tools": {
        "label": "gk_tools 工具平台（Excel/CSV 导入 GaussDB）",
        "prefix": "",
        "ports": {"86": 8012, "50": 8012},
    },
    "release_console": {
        "label": "release_console 86 服务统一管理台",
        "prefix": "",
        "ports": {"86": 8899, "50": 8899},
    },
    "gauss_check": {
        "label": "gauss_check 数据库巡检 Web（原 04.巡检，仓库 simsundb/checksql）",
        "prefix": "",
        "ports": {"86": 8003, "50": 8005},
    },
}
ARCHES = ("x86_64", "aarch64")

# ---------------------------------------------------------------------------
# rsync 增量同步（--sync / --fast）配置
# 只同步「源码/配置文件」，运行期目录（vendor 运行时、wheels、.venv、data、logs、run、
# .env、config 等）永远不会被远端覆盖或删除；不带 --delete，远端多余文件保持不动。
# ---------------------------------------------------------------------------
SYNC_PATHS: Dict[str, List[str]] = {
    "db_diff": ["app.py", "start.py", "db_diff_ctl.sh", "dbdiff", "static", "templates",
                "scripts", "docs", "init.sql", "requirements.txt", "README.md", "appctl.sh"],
    "analyze_scheduler": ["analyzer.py", "apply_sampling.py", "auth.py", "db.py", "ds_conn.py",
                          "envfile.py", "freq.py", "jdbc_bridge.py", "scheduler.py", "settings.py",
                          "web.py", "templates", "jdbc", "init.sql", "requirements.txt", "README.md",
                          "appctl.sh", "platformctl.sh",
                          # deploy/ 只同步运行期脚本与迁移目录，绝不同步 deploy/offline（数 GB 构建产物）
                          "deploy/analyze_bgctl.sh", "deploy/install_offline.sh",
                          "deploy/restart_service.sh", "deploy/migrations"],
    "db_monitor_dsh": ["app.py", "dbmon.py", "dbmon.sh", "monitorctl.sh", "install_linux.sh",
                       "start_monitor.sh", "lib", "monitor", "web", "INIT.SQL", "README.md", "appctl.sh"],
    "gk_url": ["gk_url.py", "tickets.py", "auth.py", "README.md", "web", "vendor/pymysql", "appctl.sh"],
    "gk_git_check": ["app", "scripts", "docs/REQUIREMENTS.md", "requirements.txt", "README.md", "appctl.sh"],
    "gk_files": ["app", "scripts", "docs", "INIT.SQL", "requirements.txt", "README.md", ".env.example", "appctl.sh"],
    "gk_tools": ["app", "scripts", "INIT.SQL", "requirements.txt", "README.md", ".env.example", "appctl.sh"],
    # release_console：不同步 console.json（86 现场配置/自动登记的服务保留不动），只同步代码
    "release_console": ["server.py", "start.sh", "static", "README.md", "console.server.json", "appctl.sh",
                        "pack_offline.py", "upload_offline.py"],
    # gauss_check（原 04.巡检）：不同步 db-config.json / db.properties（含明文密码）
    "gauss_check": ["GaussCheckWeb.java", "GaussCheck.java", "start_web.sh", "config.yaml",
                    "README.md", "partkey_check.sql", "lib", "query", "web", "tools", "appctl.sh"],
}

# 这些路径在本地存在也不传输到远端（运行期/敏感/本地产物）
SYNC_EXCLUDES: List[str] = [
    "__pycache__/", "*.pyc", "*.pyo", "*.log", "*.pid", "*.swp",
    ".DS_Store", "._*", ".git/", ".venv/", "venv/", "node_modules/",
    "data/", "logs/", "run/", "config/", "dist/", "offline_packages/", "backups/",
    ".env", ".env.bak*", ".env.local", ".session_secret",
    "*.bak", "*.bak.*", "*.sqlite3", "*.sqlite3-*", "deploy_secrets*", "sso.json",
    "db-config.json", "db.properties", ".db-config-*", ".build/", "*.xlsx",
]

TARGETS: Dict[str, Dict[str, object]] = {
    "86": {
        "label": "86（172.19.134.86，CentOS 7 x86_64）",
        "host": "172.19.134.86",
        "user": "root",
        "ssh_port": 22,
        "arch": "x86_64",
        "password_env": "UPLOAD_PASSWORD_86",
        "config_file": WORKSPACE / "db_diff" / "data" / "deploy.json",
    },
    "50": {
        "label": "50（172.19.141.50，麒麟 V10 aarch64）",
        "host": "172.19.141.50",
        "user": "root",
        "ssh_port": 22,
        "arch": "aarch64",
        "password_env": "UPLOAD_PASSWORD_50",
        "config_file": WORKSPACE / "db_diff" / "data" / "deploy_50.json",
    },
}


class UploadError(RuntimeError):
    pass


def say(msg: str = "") -> None:
    print(msg, flush=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def selected_items(spec: str, allowed: Tuple[str, ...], what: str) -> List[str]:
    raw = (spec or "all").strip()
    if raw in ("all", "全部"):
        return list(allowed)
    out: List[str] = []
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        if name not in allowed:
            raise UploadError(f"未知{what}：{name}（可选：{', '.join(allowed)} 或 all）")
        if name not in out:
            out.append(name)
    if not out:
        raise UploadError(f"没有选择{what}")
    return out


def load_target(name: str) -> Dict[str, object]:
    base = TARGETS[name]
    info: Dict[str, object] = dict(base)
    password = ""
    source = "未配置"
    env_name = str(info["password_env"])
    env_val = os.environ.get(env_name, "")
    if env_val:
        password = env_val
        source = f"环境变量 {env_name}"

    cfg = Path(str(info["config_file"]))
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except Exception as exc:
            raise UploadError(f"读取配置失败：{cfg}（{exc}）") from exc
        if isinstance(data, dict):
            if data.get("host"):
                info["host"] = str(data["host"])
            if data.get("user"):
                info["user"] = str(data["user"])
            if data.get("ssh_port") is not None:
                try:
                    info["ssh_port"] = int(data["ssh_port"])
                except Exception:
                    pass
            if not password and data.get("password"):
                password = str(data["password"])
                source = f"本地配置 {cfg}"
    info["password"] = password
    info["password_source"] = source
    return info


def resolve_package_dir(explicit: Optional[str], required_names: List[str]) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    candidates = [ROOT / "offline_packages", WORKSPACE / "offline_packages"]
    seen = set()
    existing_dirs: List[Path] = []
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        if not cand.is_dir():
            continue
        existing_dirs.append(cand)
        if all((cand / n).is_file() for n in required_names):
            return cand
    if existing_dirs:
        return existing_dirs[0]
    return ROOT / "offline_packages"


def ssh_options(info: Dict[str, object]) -> List[str]:
    return [
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-p", str(info["ssh_port"]),
    ]


def _auth_wrapper(info: Dict[str, object], cmd: List[str]) -> Tuple[List[str], Dict[str, str]]:
    env = dict(os.environ)
    password = str(info.get("password") or "")
    if password:
        if not shutil.which("sshpass"):
            raise UploadError(
                "本机未安装 sshpass，无法使用密码登录。请先安装 sshpass（macOS: brew install sshpass），"
                "或配置 SSH 免密登录后重试。"
            )
        # 用 -e 通过环境变量传密码，避免密码出现在进程命令行中
        env["SSHPASS"] = password
        return ["sshpass", "-e", *cmd], env
    for key in ("SSHPASS", "SSH_ASKPASS"):
        env.pop(key, None)
    return cmd, env


def run_local(cmd: List[str], info: Dict[str, object], what: str, timeout: int = 300) -> str:
    full, env = _auth_wrapper(info, cmd)
    last_err = ""
    for attempt in range(2):
        try:
            proc = subprocess.run(
                full,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            last_err = f"{what}超时（{timeout} 秒）"
            if attempt == 0:
                time.sleep(2)
                continue
            raise UploadError(last_err) from exc
        except Exception as exc:
            last_err = f"{what}执行失败：{exc}"
            if attempt == 0:
                time.sleep(2)
                continue
            raise UploadError(last_err) from exc
        if proc.returncode == 0:
            return proc.stdout.strip()
        err = (proc.stderr or proc.stdout or "").strip()
        if len(err) > 1200:
            err = err[-1200:]
        last_err = f"{what}失败（退出码 {proc.returncode}）：{err}"
        # 网络抖动/sshd 偶发拒绝时自动重试一次
        if attempt == 0:
            time.sleep(2)
            continue
    raise UploadError(last_err)


def run_remote(info: Dict[str, object], remote_cmd: str, what: str, timeout: int = 300,
               check: bool = True) -> str:
    target = f"{info['user']}@{info['host']}"
    cmd = ["ssh", *ssh_options(info), target, remote_cmd]
    if check:
        return run_local(cmd, info, what, timeout=timeout)
    try:
        return run_local(cmd, info, what, timeout=timeout)
    except UploadError as exc:
        return f"[状态检查失败] {exc}"


def upload_one(info: Dict[str, object], local_file: Path, stage_dir: str) -> str:
    if not local_file.is_file():
        raise UploadError(f"离线包不存在：{local_file}")
    remote_path = posixpath.join(stage_dir, local_file.name)
    local_hash = sha256_file(local_file)
    size_mb = local_file.stat().st_size / 1024 / 1024
    target = f"{info['user']}@{info['host']}"
    say(f"[上传] {local_file.name}（{size_mb:.2f} MB） → {target}:{remote_path}")
    mkdir_cmd = f"mkdir -p {shlex.quote(stage_dir)}"
    run_remote(info, mkdir_cmd, "创建远端目录")
    scp_cmd = [
        "scp", "-q",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=15",
        "-P", str(info["ssh_port"]),
        str(local_file),
        f"{target}:{remote_path}",
    ]
    # scp 选项是 -P，SSH 选项是 -p；复用代理包装但需要独立的 scp 参数列表
    full, env = _auth_wrapper(info, scp_cmd)
    last_err = ""
    for attempt in range(2):
        try:
            proc = subprocess.run(
                full, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900,
            )
        except Exception as exc:
            last_err = f"scp 上传失败：{exc}"
            if attempt == 0:
                time.sleep(2)
                continue
            raise UploadError(last_err) from exc
        if proc.returncode == 0:
            break
        err = (proc.stderr or proc.stdout or "").strip()[-1000:]
        last_err = f"scp 上传失败（退出码 {proc.returncode}）：{err}"
        if attempt == 0:
            time.sleep(2)
            continue
        raise UploadError(last_err)
    remote_hash = run_remote(
        info,
        f"sha256sum {shlex.quote(remote_path)} 2>/dev/null | awk '{{print $1}}'",
        "校验远端 sha256",
    )
    if not remote_hash:
        raise UploadError(f"无法读取远端文件校验值：{remote_path}")
    if remote_hash.lower() != local_hash.lower():
        raise UploadError(
            f"sha256 校验不一致：本地 {local_hash}，远端 {remote_hash}（文件可能损坏，请重试）"
        )
    say(f"[校验] OK  {local_file.name}  sha256={local_hash[:16]}...")
    return remote_path


def deploy_one(
    info: Dict[str, object],
    project: str,
    remote_pkg: str,
    install_root: str,
    target_name: str,
    port_override: Optional[int] = None,
) -> str:
    project_dir = posixpath.join(install_root, project)
    prefix = str(PROJECTS[project]["prefix"])
    extract_dir = install_root if prefix else project_dir
    now = time.strftime("%Y%m%d-%H%M%S")

    parts: List[str] = ["set -e"]
    if project == "db_monitor_dsh":
        parts.append(
            f"if [ -d {shlex.quote(posixpath.join(project_dir, 'config'))} ]; then "
            f"mkdir -p \"$HOME/offline_upload_backups\"; "
            f"tar czf \"$HOME/offline_upload_backups/db_monitor_dsh_config_{now}.tar.gz\" "
            f"-C {shlex.quote(project_dir)} config; "
            f"echo \"[备份] 远端 config 已备份到 $HOME/offline_upload_backups/\"; fi"
        )
    if project == "gk_url":
        parts.append(
            f"if [ -d {shlex.quote(posixpath.join(project_dir, 'data'))} ]; then "
            f"mkdir -p \"$HOME/offline_upload_backups\"; "
            f"tar czf \"$HOME/offline_upload_backups/gk_url_data_{now}.tar.gz\" "
            f"-C {shlex.quote(project_dir)} data; "
            f"echo \"[备份] 远端 data 已备份到 $HOME/offline_upload_backups/\"; fi"
        )
    if project == "gk_git_check":
        # data/work 是同步下来的仓库工作区（可能数 GB），不纳入部署备份，避免每次部署都打包全量仓库；
        # 运行中的 SQLite 会持续改写 -wal/-shm，直接 tar 会因文件变化退出码 1，改为用 sqlite3 .backup 单独备份数据库。
        db_backup = f"$HOME/offline_upload_backups/gk_git_check_db_{now}.sqlite3"
        parts.append(
            f"if [ -d {shlex.quote(posixpath.join(project_dir, 'data'))} ]; then "
            f"mkdir -p \"$HOME/offline_upload_backups\"; "
            f"if command -v sqlite3 >/dev/null 2>&1 && [ -f {shlex.quote(posixpath.join(project_dir, 'data', 'gk_git_check.sqlite3'))} ]; then "
            f"sqlite3 {shlex.quote(posixpath.join(project_dir, 'data', 'gk_git_check.sqlite3'))} "
            f"\".timeout 5000\" \".backup '{db_backup}'\" || true; fi; "
            f"tar --exclude='data/work' --exclude='data/__pycache__' --exclude='data/logs' "
            f"--exclude='data/gk_git_check.sqlite3' --exclude='data/gk_git_check.sqlite3-wal' "
            f"--exclude='data/gk_git_check.sqlite3-shm' "
            f"-czf \"$HOME/offline_upload_backups/gk_git_check_data_{now}.tar.gz\" "
            f"-C {shlex.quote(project_dir)} data; "
            f"echo \"[备份] 远端 data 已备份到 $HOME/offline_upload_backups/（已排除 data/work 与在线数据库文件）\"; fi"
        )
    parts.append(f"mkdir -p {shlex.quote(extract_dir)}")
    parts.append(f"tar xzf {shlex.quote(remote_pkg)} -C {shlex.quote(extract_dir)}")
    parts.append(f"test -f {shlex.quote(posixpath.join(project_dir, 'appctl.sh'))}")
    parts.append(f"chmod 755 {shlex.quote(posixpath.join(project_dir, 'appctl.sh'))} 2>/dev/null || true")
    parts.append(f"bash -n {shlex.quote(posixpath.join(project_dir, 'appctl.sh'))}")
    parts.append(f"echo DEPLOY_OK {shlex.quote(project_dir)}")
    out = run_remote(info, "\n".join(parts), f"远端解压 {project}", timeout=300)
    if "DEPLOY_OK" not in out:
        raise UploadError(f"远端解压结果异常：{out}")
    port = port_override or project_port(project, target_name)
    say(f"[部署] 已解压到 {project_dir}（尚未启动）")
    say(f"       下一步启动：ssh {info['user']}@{info['host']} "
        f"'cd {shlex.quote(project_dir)} && bash appctl.sh --start --port {port}'")
    return project_dir


# ---------------------------------------------------------------- rsync 快速发布（--sync / --restart / --fast）
def _rsync_ssh_e(info: Dict[str, object]) -> str:
    return "ssh " + " ".join(shlex.quote(x) for x in [
        "-p", str(info["ssh_port"]),
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-o", "LogLevel=ERROR",
    ])


def _parse_rsync_changes(text: str) -> List[str]:
    """从 rsync --itemize-changes 输出（如 '>f+++++++++ app/main.py'）中提取变更路径。"""
    changed: List[str] = []
    for line in text.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        flag = parts[0]
        if flag[:2] in ("<f", ">f", "<L", ">L") or flag.startswith("c") or flag.startswith("*deleting"):
            changed.append(parts[1].strip())
    return changed


def sync_one(info: Dict[str, object], project: str, install_root: str,
             dry_run: bool = False, prune: bool = False) -> int:
    """用 rsync 增量同步项目源码到远端安装目录，返回本次变更文件数。

    实现要点：
      - 以项目目录为 cwd，使用相对路径 + rsync -R(--relative)：
        这样 `docs/REQUIREMENTS.md`、`deploy/analyze_bgctl.sh` 等嵌套路径文件
        在远端仍保持原目录层级（不加 -R 会被 rsync 平铺到项目根目录，是历史 BUG）。
      - 不带 --delete；仅当显式传 prune=True(--prune) 时才删除远端多余文件，
        且 SYNC_EXCLUDES 里的运行期目录/敏感文件（data/、logs/、.env、vendor/、.venv 等）
        在接收端受 exclude 保护，不会被删除。
      - 远端运行期目录（vendor/、.venv/、data/、logs/、run/、.env、config/ 等）不参与同步，
        但 SYNC_PATHS 中明确列出的源码/脚本文件会同步。
    """
    if not shutil.which("rsync"):
        raise UploadError("本机未安装 rsync，请先安装（macOS 自带 / brew install rsync）")
    local_dir = str(PROJECTS.get(project, {}).get("local_dir") or project)
    pdir = WORKSPACE / local_dir
    if not pdir.is_dir():
        raise UploadError(f"本地项目目录不存在：{pdir}")
    rels = SYNC_PATHS.get(project) or []
    sources: List[str] = []
    missing: List[str] = []
    for rel in rels:
        p = pdir / rel
        if p.exists():
            sources.append(rel)
        else:
            missing.append(rel)
    if not sources:
        raise UploadError(f"项目 {project} 没有可同步的源码路径（请检查 SYNC_PATHS）")
    project_dir = posixpath.join(install_root.rstrip("/") or "/", project)
    target = f"{info['user']}@{info['host']}:{project_dir.rstrip('/')}/"
    say(f"[同步] {project} → {target}（rsync 增量，仅传输有变动的源码文件）")
    if missing:
        say(f"       [跳过] 本地不存在的同步项：{', '.join(missing)}")
    if dry_run:
        say(f"  [预览] rsync -rltpzR{' --delete' if prune else ''}（增量） {len(sources)} 个源码路径 → {target}")
        for rel in rels:
            if rel not in missing:
                say(f"          + {rel}")
        return 0

    run_remote(info, f"mkdir -p {shlex.quote(project_dir)}", "创建远端目录")

    flags = "-rltpzR"
    cmd: List[str] = ["rsync", flags, "--omit-dir-times", "--itemize-changes"]
    if prune:
        cmd.append("--delete")
    for pat in SYNC_EXCLUDES:
        cmd.append(f"--exclude={pat}")
    cmd.append(f"-e{_rsync_ssh_e(info)}")
    cmd.extend(sources)
    cmd.append(target)
    full, env = _auth_wrapper(info, cmd)
    last_err = ""
    out = ""
    for attempt in range(2):
        try:
            proc = subprocess.run(
                full, env=env, cwd=str(pdir), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900,
            )
        except subprocess.TimeoutExpired as exc:
            last_err = "rsync 同步超时（900 秒）"
            if attempt == 0:
                time.sleep(2)
                continue
            raise UploadError(last_err) from exc
        except Exception as exc:
            last_err = f"rsync 同步失败：{exc}"
            if attempt == 0:
                time.sleep(2)
                continue
            raise UploadError(last_err) from exc
        if proc.returncode == 0:
            out = proc.stdout or ""
            break
        err = (proc.stderr or proc.stdout or "").strip()[-1000:]
        last_err = f"rsync 同步失败（退出码 {proc.returncode}）：{err}"
        if attempt == 0:
            time.sleep(2)
            continue
        raise UploadError(last_err)

    changed = _parse_rsync_changes(out)
    if changed:
        show = 60
        for name in changed[:show]:
            say(f"       ✎ {name}")
        if len(changed) > show:
            say(f"       … 其余 {len(changed) - show} 个文件已同步")
        say(f"[同步] 完成：{project} 共传输/更新 {len(changed)} 个文件")
    else:
        say(f"[同步] 完成：{project} 无文件变更（远端已是最新源码）")

    # 远端校验：appctl.sh 语法正确并恢复可执行权限
    check = run_remote(
        info,
        f"cd {shlex.quote(project_dir)} && chmod 755 appctl.sh 2>/dev/null; "
        f"[ -f platformctl.sh ] && chmod 755 platformctl.sh 2>/dev/null; "
        f"bash -n appctl.sh && echo SYNC_OK",
        "远端校验 appctl.sh",
    )
    if "SYNC_OK" not in check:
        raise UploadError(f"远端源码校验失败：{check}")
    return len(changed)


def restart_one(info: Dict[str, object], project: str, install_root: str, port: int,
                timeout: int = 240, dry_run: bool = False) -> None:
    """在远端调用 appctl.sh --restart --port N 重启服务并输出状态。"""
    project_dir = posixpath.join(install_root.rstrip("/") or "/", project)
    if dry_run:
        say(f"  [预览] 重启 {project_dir}：bash appctl.sh --restart --port {port}")
        return
    say(f"[重启] {project}（{project_dir}，端口 {port}）")
    out = run_remote(
        info,
        f"cd {shlex.quote(project_dir)} && bash appctl.sh --restart --port {int(port)}",
        f"重启 {project}", timeout=timeout,
    )
    for line in (out or "").splitlines()[-25:]:
        say(f"       {line}")
    st = run_remote(
        info,
        f"cd {shlex.quote(project_dir)} && bash appctl.sh --status",
        f"检查 {project} 状态", timeout=60, check=False,
    )
    for line in (st or "").splitlines()[-12:]:
        say(f"       {line}")
    say(f"[重启] {project} 完成（端口 {port}）")


def project_port(project: str, target: str) -> int:
    ports = PROJECTS[project]["ports"]
    if isinstance(ports, dict):
        return int(ports[target])
    raise UploadError(f"项目 {project} 缺少 {target} 端口配置")


def print_help_targets(selected: List[str]) -> None:
    for name in selected:
        info = load_target(name)
        pwd_note = "已配置" if info.get("password") else "未配置（将尝试 SSH 密钥登录）"
        port_text = ", ".join(f"{p}={project_port(p, name)}" for p in PROJECTS)
        say(f"[{name}] {info['label']}")
        say(f"     host={info['host']} user={info['user']} ssh_port={info['ssh_port']} arch={info['arch']}")
        say(f"     默认安装目录=/opt；项目端口：{port_text}")
        say(f"     密码来源：{info['password_source']}（{pwd_note}）")
        say(f"     配置文件：{info['config_file']}")


def build_parser() -> argparse.ArgumentParser:
    default_project = CURRENT_PROJECT or "all"
    epilog = """\
常用示例（内部维护者使用；密码来自本地 deploy.json/deploy_50.json 或环境变量）:
  # ★ 日常改代码后推荐：rsync 增量同步源码 + 重启服务（秒级，只传改动文件）
  python3 upload_offline.py --project gk_tools --target 86 --fast

  # 只同步源码 / 只重启 / 源码预览
  python3 upload_offline.py --project gk_tools --target 86 --sync
  python3 upload_offline.py --project gk_tools --target 86 --restart
  python3 upload_offline.py --project gk_tools --target 86 --sync --dry-run

  # 完整离线包流程（首次部署、有依赖/运行时变化时使用）
  python3 upload_offline.py --dry-run                 # 预览，不联网
  python3 upload_offline.py                           # 全部项目上传到 86+50（按架构自动选择）
  python3 upload_offline.py --project db_diff --target 50
  python3 upload_offline.py --project all --target all --deploy
  UPLOAD_PASSWORD_50='xxx' python3 upload_offline.py --target 50 --deploy

说明：
  - --sync：rsync 增量同步源码到远端 /opt/<项目>，只传有变化的文件；不碰远端 vendor/、.venv/、
    data/、logs/、run/、config/、.env、PACKAGE_INFO.txt 等运行期文件，也不需要先打包离线包。
  - --restart：远端执行 bash appctl.sh --restart --port N 并输出状态；可单独用。
  - --fast：等价于 --sync --restart。
  - --prune：配合 --sync/--fast 启用 rsync --delete，清理远端已删除的源码文件（exclude 保护的运行期目录不受影响）。
  - 完整离线包模式：86 使用 x86_64 离线包，50（麒麟）使用 aarch64 离线包，自动匹配；
    默认上传到远端 /opt/offline_packages 并做 sha256 校验；--deploy 仅解压到 /opt/<项目>，不启动。
  - --port N 可覆盖启动端口（默认用项目默认端口：gk_tools=8012 等）。
  - 本脚本不会上传任何密码/密钥文件，也不在脚本内保存服务器密码。
"""
    ap = argparse.ArgumentParser(
        prog="upload_offline.py",
        description="db_diff / analyze_scheduler / db_monitor_dsh / gk_url / gk_git_check / gk_files / gk_tools / release_console / gauss_check 统一离线包上传与 rsync 快速发布（内部维护用）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    ap.add_argument("--project", default=default_project,
                    help=f"项目：默认 {default_project}；all / {', '.join(PROJECTS)}，支持逗号分隔")
    ap.add_argument("--target", default="all",
                    help="目标服务器：all（默认 86+50）/ 86 / 50，支持逗号分隔")
    ap.add_argument("--arch", default="auto", choices=("auto", "x86_64", "aarch64"),
                    help="目标架构：auto（默认按服务器自动选择）/ x86_64 / aarch64")
    ap.add_argument("--package-dir", default=None,
                    help="离线包目录（默认脚本目录 offline_packages/，不存在时回退 workspace/offline_packages/）")
    ap.add_argument("--stage-dir", default="/opt/offline_packages",
                    help="远端离线包暂存目录（默认 /opt/offline_packages）")
    ap.add_argument("--port", type=int, default=None,
                    help="覆盖部署后提示的启动端口（默认用项目默认端口，如 gk_files=8013；范围 1~65535）")
    ap.add_argument("--deploy", action="store_true",
                    help="上传并校验后解压到远端项目目录（不启动服务）")
    ap.add_argument("--install-root", default="/opt",
                    help="远端安装根目录，配合 --deploy / --sync / --restart 使用（默认 /opt）")
    ap.add_argument("--sync", action="store_true",
                    help="用 rsync 增量同步源码到远端 /opt/<项目>（替代离线包上传/解压，只传改动的文件）")
    ap.add_argument("--restart", action="store_true",
                    help="部署/同步后在远端执行 bash appctl.sh --restart --port N 并输出状态；可单独使用")
    ap.add_argument("--prune", action="store_true",
                    help="配合 --sync/--fast 使用：启用 rsync --delete 删除远端多余源码文件（运行期目录/敏感文件受 exclude 保护，不会被删）")
    ap.add_argument("--fast", action="store_true",
                    help="快速发布：等价于 --sync --restart（推荐日常改代码后使用）")
    ap.add_argument("--dry-run", action="store_true", help="只显示将执行的操作，不连接服务器")
    ap.add_argument("--list-targets", action="store_true", help="查看目标配置与密码来源（不显示密码）")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.fast:
        args.sync = True
        args.restart = True
    if args.port is not None and not (1 <= args.port <= 65535):
        say(f"[x] 端口范围必须是 1~65535：{args.port}")
        return 2
    try:
        if args.sync and args.deploy:
            raise UploadError("--sync 与 --deploy 不能同时使用：--sync 是 rsync 增量源码同步，--deploy 是离线包解压部署")
        targets = selected_items(args.target, ("86", "50"), "目标服务器")
        projects = selected_items(args.project, tuple(PROJECTS), "项目")
        if args.list_targets:
            print_help_targets(targets)
            return 0

        target_infos = {t: load_target(t) for t in targets}
        for t, info in target_infos.items():
            expected_arch = str(info["arch"])
            if args.arch != "auto" and args.arch != expected_arch:
                raise UploadError(
                    f"架构不匹配：{t} 是 {expected_arch} 环境，但指定了 --arch {args.arch}；"
                    f"请去掉 --arch 使用自动匹配"
                )

        # 是否需要走离线包上传（--sync 纯 rsync；--restart 单独使用时只重启）
        need_pkg = (not args.sync) and (args.deploy or not args.restart)
        pkg_dir = ROOT / "offline_packages"
        if need_pkg:
            required: List[str] = []
            for t in targets:
                arch = str(target_infos[t]["arch"])
                for p in projects:
                    required.append(f"{p}-linux-{arch}-offline.tar.gz")
            pkg_dir = resolve_package_dir(args.package_dir, required)
            missing = [n for n in required if not (pkg_dir / n).is_file()]
            if missing:
                raise UploadError(
                    f"以下离线包不存在于 {pkg_dir}：\n  - " + "\n  - ".join(missing) +
                    "\n请先执行：python3 pack_offline.py（或检查 --package-dir / --project / --arch）；"
                    "\n如果只是源码改动，直接用 --fast（rsync 增量同步 + 重启）即可，无需重新打包。"
                )

        mode = "rsync 增量同步" if args.sync else ("仅重启" if not need_pkg else "离线包上传")
        say("=" * 68)
        say(f"统一发布（内部维护用；模式：{mode}{' + 重启' if args.restart else ''}）")
        say(f"项目：{', '.join(projects)}")
        say(f"目标：{', '.join(targets)}")
        if need_pkg:
            say(f"离线包目录：{pkg_dir}")
            say(f"远端暂存目录：{args.stage_dir}")
            if args.deploy:
                say(f"上传后解压到：{args.install_root}/<项目>")
        else:
            say(f"安装目录：{args.install_root}/<项目>")
        if args.restart:
            say("发布后重启服务（bash appctl.sh --restart --port <项目端口>）")
        say("=" * 68)

        errors: List[str] = []
        uploaded = 0
        deployed = 0
        synced = 0
        restarted = 0
        for t in targets:
            info = target_infos[t]
            arch = str(info["arch"])
            say("")
            say(f"[目标 {t}] {info['label']}")
            if not info.get("password"):
                say("  [提示] 未配置密码，将尝试 SSH 密钥免密登录")
            target_broken = False
            for p in projects:
                if target_broken:
                    errors.append(f"{t}/{p}: 跳过（前面项目已出现目标连接/认证错误）")
                    continue
                try:
                    if args.sync:
                        sync_one(info, p, args.install_root.rstrip("/") or "/",
                                 dry_run=args.dry_run, prune=args.prune)
                        synced += 1
                        if args.restart:
                            restart_one(info, p, args.install_root.rstrip("/") or "/",
                                        args.port or project_port(p, t), dry_run=args.dry_run)
                            restarted += 1
                        continue
                    if need_pkg:
                        filename = f"{p}-linux-{arch}-offline.tar.gz"
                        local_file = pkg_dir / filename
                        if args.dry_run:
                            say(f"  [预览] 上传 {local_file} → {info['user']}@{info['host']}:{args.stage_dir}/{filename}")
                            if args.deploy:
                                say(f"  [预览] 解压到 {args.install_root}/{p}")
                            uploaded += 1
                            if args.deploy:
                                deployed += 1
                        else:
                            remote_pkg = upload_one(info, local_file, args.stage_dir)
                            uploaded += 1
                            if args.deploy:
                                deploy_one(info, p, remote_pkg, args.install_root.rstrip("/") or "/", t, args.port)
                                deployed += 1
                    if args.restart:
                        restart_one(info, p, args.install_root.rstrip("/") or "/",
                                    args.port or project_port(p, t), dry_run=args.dry_run)
                        restarted += 1
                except Exception as exc:
                    msg = str(exc)
                    errors.append(f"{t}/{p}: {msg}")
                    say(f"[失败] {t}/{p}: {msg}")
                    low = msg.lower()
                    if any(k in low for k in (
                        "connection", "timed out", "timeout", "permission denied",
                        "no route", "could not resolve", "connection refused",
                        "connection reset", "sshpass", "host key",
                    )):
                        target_broken = True
                    # 单个项目的失败不阻断同目标下其他项目的发布

        say("")
        say("=" * 68)
        if args.dry_run:
            if args.sync:
                say(f"[预览完成] 计划 rsync 增量同步 {synced} 个项目" + (f"，重启 {restarted} 个" if args.restart else ""))
            else:
                say(f"[预览完成] 计划上传 {uploaded} 个文件" + (f"，解压 {deployed} 个项目" if args.deploy else "")
                    + (f"，重启 {restarted} 个" if args.restart else ""))
            return 0
        if errors:
            say(f"[失败] 共 {len(errors)} 项错误：")
            for e in errors:
                say(f"  - {e}")
            say("=" * 68)
            return 1
        if args.sync:
            say(f"[✓] 增量同步完成：{synced} 个项目已同步" + (f"，{restarted} 个服务已重启" if args.restart else ""))
        else:
            say(f"[✓] 上传完成：{uploaded} 个离线包"
                + (f"，已解压 {deployed} 个项目目录" if args.deploy else "")
                + (f"，已重启 {restarted} 个服务" if args.restart else ""))
            if not args.deploy and not args.restart:
                say("下一步：登录服务器解压并启动，或重新执行并加 --deploy 直接解压到 /opt/<项目>")
        say("=" * 68)
        return 0
    except UploadError as exc:
        say(f"[x] {exc}")
        return 2
    except KeyboardInterrupt:
        say("\n[!] 已取消")
        return 130


if __name__ == "__main__":
    sys.exit(main())
