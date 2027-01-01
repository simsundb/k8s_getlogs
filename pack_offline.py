#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pack_offline.py —— 多项目统一离线打包脚本（在 macOS / Linux 本机执行；不负责上传）

作者：SunZH | 部门：资源管控中心

==============================================================
它是 3 个统一脚本之一
--------------------------------------------------------------
统一离线部署方案一共 **3 个脚本**（8 个受管项目各持有一份完全相同的副本，由
workspace 根目录的 sync_scripts.py 统一同步）：
  1) 本脚本 pack_offline.py：在本机打包，生成离线包 + SHA256SUMS.txt（自动注入 appctl.sh）
  2) upload_offline.py：维护者内部使用的上传/rsync 快速发布工具（不打进离线包逻辑）
  3) appctl.sh：服务器端启动/状态/停止/重启/指定端口（已打进每个离线包）

普通用户可**人工拷贝**（scp / U 盘 / 堡垒机等均可），本脚本不联网上传、
不执行 SSH、不保存任何服务器密码。

==============================================================
支持项目与目标环境
--------------------------------------------------------------
  项目                 86（CentOS 7 x86_64）   50（麒麟 V10 aarch64 / ky10）
  db_diff              8001                    8013
  analyze_scheduler    8002                    8003
  db_monitor_dsh       8004                    8004
  gk_url               8011                    8011

本机 macOS 只负责打包；一次命令自动打出全部受管项目 × 2 种 Linux 架构离线包：
  - linux-x86_64 ：给 86 使用
  - linux-aarch64：给 50 使用
所有包都内置目标架构运行依赖，目标服务器不能上网也能安装启动。

==============================================================
最简单的用法
--------------------------------------------------------------
  # 1) 一条命令打全部受管项目 × 2 种架构离线包 → offline_packages/
  python3 pack_offline.py

  # 2) 可选：只打某个项目 / 某种架构
  python3 pack_offline.py --project db_diff
  python3 pack_offline.py --project analyze_scheduler --arch aarch64
  python3 pack_offline.py --project all --arch x86_64

  # 3) 人工把对应架构的 tar.gz 拷到服务器，解压后执行包内 appctl.sh：
  #    例如 50（aarch64）：
  scp offline_packages/db_diff-linux-aarch64-offline.tar.gz root@172.19.141.50:/tmp/
  #    在服务器上：
  mkdir -p /opt/db_diff && tar xzf /tmp/db_diff-linux-aarch64-offline.tar.gz -C /opt/db_diff
  cd /opt/db_diff && bash appctl.sh --start --port 8013

  analyze_scheduler 包内已含 analyze_scheduler/ 目录，解压到 /opt 即可：
  tar xzf /tmp/analyze_scheduler-linux-aarch64-offline.tar.gz -C /opt
  cd /opt/analyze_scheduler && bash appctl.sh --start --port 8003

  db_monitor_dsh：
  mkdir -p /opt/db_monitor_dsh && tar xzf /tmp/db_monitor_dsh-linux-aarch64-offline.tar.gz -C /opt/db_monitor_dsh
  cd /opt/db_monitor_dsh && bash appctl.sh --start --port 8004

==============================================================
输出产物（默认目录 offline_packages/）
--------------------------------------------------------------
  db_diff-linux-x86_64-offline.tar.gz
  db_diff-linux-aarch64-offline.tar.gz
  analyze_scheduler-linux-x86_64-offline.tar.gz
  analyze_scheduler-linux-aarch64-offline.tar.gz
  db_monitor_dsh-linux-x86_64-offline.tar.gz
  db_monitor_dsh-linux-aarch64-offline.tar.gz
  SHA256SUMS.txt（校验文件）

每个包内都已经包含可执行启动脚本 appctl.sh（统一选项）：
  --start | --status | --stop | --pause | --restart | --port 端口 | --logs [行数] | --help

==============================================================
配置与安全说明
--------------------------------------------------------------
  - 离线包不包含 SSH 密码、deploy*.json、.git、__pycache__ 等；但 db_diff 包不含
    data/datasources.json + data/secret.key，analyze_scheduler 包不含 .env，
    首次部署请人工把对应配置文件放到服务器项目目录（权限 600）。
  - db_monitor_dsh 沿用项目原有打包规则：若本机存在 config/secret.key、
    config/seed_datasources.json（含数据库连接配置）会随包携带，目标机已有配置时
    install_linux.sh 会保留目标机配置；请妥善保管离线包。
  - 依赖 wheel / Python 运行时会缓存在各项目本地目录，后续重复打包可复用。
  - 若本机代理端口不通，脚本会自动尝试直连下载依赖；无外网时使用已有缓存。
  - 不得连接或操作广东现场南基 172.33.0.1 的任何环境；只允许公司测试环境相关操作。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import shlex
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
APPCTL = ROOT / "appctl.sh"
DEFAULT_OUT = ROOT / "offline_packages"
# 受管项目清单（必须与下方 PROJECTS 的 key 完全一致；新增项目时两处一起改）
PROJECT_NAMES = ("db_diff", "analyze_scheduler", "db_monitor_dsh", "gk_url",
                 "gk_git_check", "gk_files", "gk_tools", "release_console", "gauss_check")


def _detect_workspace() -> Tuple[Path, Optional[str]]:
    """脚本既可放在 02.ai_project 根目录，也可拷贝到各受管项目目录同步使用。
    先按「当前目录名是否受管项目」判断（最可靠，支持任意一个项目目录），
    再按「根目录下是否同时存在多个受管项目目录」兜底。"""
    if ROOT.name in PROJECT_NAMES and not all((ROOT / name).is_dir() for name in PROJECT_NAMES):
        return ROOT.parent, ROOT.name
    if all((ROOT / name).is_dir() for name in PROJECT_NAMES):
        return ROOT, None
    # 兼容新增项目尚未补齐全部 8 个目录的早期工作区
    if any((ROOT / name).is_dir() for name in PROJECT_NAMES):
        return ROOT, None
    if ROOT.parent.name and ROOT.name not in PROJECT_NAMES:
        return ROOT, None
    return ROOT, None


WORKSPACE, CURRENT_PROJECT = _detect_workspace()

PROJECTS: Dict[str, Dict[str, object]] = {
    "db_diff": {
        "label": "db_diff 对象变更管理平台",
        "dir": WORKSPACE / "db_diff",
        "prefix": "",
    },
    "analyze_scheduler": {
        "label": "analyze_scheduler 表分析调度平台",
        "dir": WORKSPACE / "analyze_scheduler",
        "prefix": "analyze_scheduler/",
    },
    "db_monitor_dsh": {
        "label": "db_monitor_dsh GaussDB 监控大屏",
        "dir": WORKSPACE / "db_monitor_dsh",
        "prefix": "",
    },
    "gk_url": {
        "label": "gk_url 内网地址导航中心",
        "dir": WORKSPACE / "gk_url",
        "prefix": "",
    },
    "gk_git_check": {
        "label": "gk_git_check GIT仓库巡检与治理平台",
        "dir": WORKSPACE / "gk_git_check",
        "prefix": "",
    },
    "gk_files": {
        "label": "gk_files 文件页面管理（全文检索）",
        "dir": WORKSPACE / "gk_files",
        "prefix": "",
    },
    "gk_tools": {
        "label": "gk_tools 工具平台（Excel/CSV 导入 GaussDB）",
        "dir": WORKSPACE / "gk_tools",
        "prefix": "",
    },
    "release_console": {
        "label": "release_console 86 服务统一管理台",
        "dir": WORKSPACE / "release_console",
        "prefix": "",
    },
    "gauss_check": {
        "label": "gauss_check 数据库巡检 Web（原 04.巡检，仓库 simsundb/checksql）",
        "dir": WORKSPACE / "gauss_check",
        "prefix": "",
    },
}
ARCHES = ("x86_64", "aarch64")


def say(msg: str = "") -> None:
    print(msg, flush=True)


def selected_projects(spec: str) -> List[str]:
    raw = (spec or "all").strip()
    if raw in ("all", "全部"):
        return list(PROJECTS.keys())
    out: List[str] = []
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        if name not in PROJECTS:
            raise SystemExit(f"[x] 未知项目：{name}（可选：{', '.join(PROJECTS)} 或 all）")
        if name not in out:
            out.append(name)
    if not out:
        raise SystemExit("[x] 没有选择项目")
    return out


def clean_env() -> Dict[str, str]:
    """若本机代理端口未监听，则临时去掉代理变量（避免本地死代理导致下载失败）。"""
    env = dict(os.environ)
    for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        val = env.get(key)
        if not val:
            continue
        try:
            rest = val.split("://", 1)[-1]
            hostport = rest.split("/", 1)[0]
            host, port_s = hostport.rsplit(":", 1) if ":" in hostport else (hostport, "80")
            with socket.create_connection((host, int(port_s)), timeout=0.5):
                pass
        except Exception:
            env.pop(key, None)
            env.pop("PROXY_URL", None)
    env.setdefault("COPYFILE_DISABLE", "1")
    return env


def run_cmd(cmd: List[str], cwd: Path, timeout: int = 1800) -> int:
    say(f"[构建] {' '.join(shlex.quote(c) for c in cmd)}")
    try:
        r = subprocess.run(cmd, cwd=str(cwd), env=clean_env(), timeout=timeout)
        return r.returncode
    except subprocess.TimeoutExpired:
        say(f"[x] 命令超时（{timeout}s）：{' '.join(cmd)}")
        return 124
    except FileNotFoundError as e:
        say(f"[x] 找不到命令：{e}")
        return 127


def latest(paths: List[Path]) -> Optional[Path]:
    existing = [p for p in paths if p.is_file()]
    if not existing:
        return None
    return max(existing, key=lambda p: p.stat().st_mtime)



def _find_analyze_pkg(arch: str, out_dir: Optional[Path] = None) -> Optional[Path]:
    """查找 analyze_scheduler 离线包（提供目标架构 Python 运行时）。
    优先本次输出目录 out_dir，其次脚本目录/工作区 default offline_packages。"""
    candidates: List[Path] = []
    if out_dir is not None:
        candidates.append(out_dir / f"analyze_scheduler-linux-{arch}-offline.tar.gz")
    candidates += [
        ROOT / "offline_packages" / f"analyze_scheduler-linux-{arch}-offline.tar.gz",
        WORKSPACE / "offline_packages" / f"analyze_scheduler-linux-{arch}-offline.tar.gz",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _build_gk_git_check_package(pdir: Path, arch: str, out_dir: Optional[Path] = None) -> Path:
    """gk_git_check 离线包：应用源码 + 复用 analyze_scheduler 离线包内的目标架构 Python 运行时 +
    vendor/wheels（离线创建 .venv 所需依赖），目标机无需联网。"""
    dist = pdir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    pkg = dist / f"gk_git_check-linux-{arch}-offline.raw.tar.gz"
    if pkg.exists():
        pkg.unlink()

    analyze_pkg = _find_analyze_pkg(arch, out_dir)
    if analyze_pkg is None:
        raise RuntimeError(
            f"缺少 {arch} 架构的内置 Python 运行时来源："
            f"offline_packages/analyze_scheduler-linux-{arch}-offline.tar.gz（请先打包 analyze_scheduler）"
        )

    def _bad(name: str) -> bool:
        base = name.rsplit("/", 1)[-1]
        return (base in (".DS_Store", "__pycache__") or base.startswith("._")
                or base.endswith(".pyc") or "/.git/" in f"/{name}/")

    platform_tag = "manylinux2014_aarch64" if arch == "aarch64" else "manylinux2014_x86_64"
    # 持久化 wheel 缓存（按架构区分），后续重复打包直接复用，无需联网
    extra_dir = dist / f".wheels_cache_gk_git_check_{arch}"
    _need_whls = ("itsdangerous", "cryptography", "requests")
    _cached_names = {w.name.lower() for w in extra_dir.glob("*.whl")} if extra_dir.is_dir() else set()
    if not all(any(n.startswith(pref) for n in _cached_names) for pref in _need_whls):
        if extra_dir.exists():
            import shutil
            shutil.rmtree(extra_dir)
        extra_dir.mkdir(parents=True, exist_ok=True)
        rc = run_cmd([sys.executable, "-m", "pip", "download", "--dest", str(extra_dir),
                      "--only-binary=:all:", "--platform", platform_tag,
                      "--python-version", "311", "--implementation", "cp", "--abi", "cp311",
                      "itsdangerous", "cryptography", "requests"], pdir)
        if rc != 0:
            raise RuntimeError(f"下载 gk_git_check 离线 wheels 失败（{arch}）")
    else:
        say(f"[缓存] 复用 gk_git_check 离线 wheels 缓存（{len(_cached_names)} 个 whl，免联网）")

    with tarfile.open(pkg, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        def add_src(src: Path, arc: str):
            if src.is_file():
                if _bad(arc):
                    return
                ti = tf.gettarinfo(str(src), arcname=arc)
                ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
                with open(src, "rb") as fh:
                    tf.addfile(ti, fh)
            elif src.is_dir():
                for child in sorted(src.rglob("*")):
                    if child.is_dir():
                        continue
                    rel = f"{arc}/{child.relative_to(src).as_posix()}"
                    # 跳过敏感/本地产物：data/、logs/、.venv、deploy_secrets.local.md
                    if rel.startswith(("data/", "logs/")) or "deploy_secrets" in rel:
                        continue
                    if _bad(rel):
                        continue
                    ti = tf.gettarinfo(str(child), arcname=rel)
                    ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
                    with open(child, "rb") as fh:
                        tf.addfile(ti, fh)
        for rel in ("app", "scripts"):
            if (pdir / rel).is_dir():
                add_src(pdir / rel, rel)
        for rel in ("requirements.txt", "README.md"):
            if (pdir / rel).is_file():
                add_src(pdir / rel, rel)
        if (pdir / "docs" / "REQUIREMENTS.md").is_file():
            add_src(pdir / "docs" / "REQUIREMENTS.md", "docs/REQUIREMENTS.md")

        # 从 analyze_scheduler 离线包复用目标架构 Python 运行时与通用 wheels
        with tarfile.open(analyze_pkg, "r:gz") as src_tf:
            for m in src_tf.getmembers():
                name = m.name
                if name.startswith("./"):
                    name = name[2:]
                if "/vendor/python/" in name or name.endswith("/vendor/python"):
                    part = name.split("/vendor/python", 1)[1].lstrip("/")
                    arc = "vendor/python" + (("/" + part) if part else "")
                    if not arc or arc.endswith("/."):
                        continue
                    m2 = m
                    m2.name = arc
                    m2.uid = m2.gid = 0; m2.uname = m2.gname = "root"; m2.pax_headers = {}
                    if m2.isdir():
                        tf.addfile(m2)
                    elif m2.isfile():
                        f = src_tf.extractfile(m)
                        if f is not None:
                            tf.addfile(m2, f)
                    elif m2.issym() or m2.islnk():
                        tf.addfile(m2)
                elif "/vendor/wheels/" in name and name.endswith(".whl"):
                    whl_name = name.rsplit("/", 1)[-1]
                    arc = f"vendor/wheels/{whl_name}"
                    ti = tarfile.TarInfo(arc)
                    data = src_tf.extractfile(m).read()
                    ti.size = len(data); ti.mode = 0o644
                    ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
                    tf.addfile(ti, io.BytesIO(data))

        for whl in sorted(extra_dir.glob("*.whl")):
            data = whl.read_bytes()
            ti = tarfile.TarInfo(f"vendor/wheels/{whl.name}")
            ti.size = len(data); ti.mode = 0o644
            ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
            tf.addfile(ti, io.BytesIO(data))

        info_txt = (
            "PKG_PROJECT=gk_git_check\n"
            f"PKG_ARCH={arch}\n"
            "DEFAULT_PORT=8006\n"
            "VERSION=1.0.0\n"
        ).encode("utf-8")
        ti = tarfile.TarInfo("PACKAGE_INFO.txt")
        ti.size = len(info_txt); ti.mode = 0o644
        ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
        tf.addfile(ti, io.BytesIO(info_txt))
    # 注意：extra_dir 是持久化 wheel 缓存，打包成功后保留，供下次免联网复用
    say(f"[构建] gk_git_check（FastAPI）源码 + 内置 Python 运行时 + 离线 wheels 已归档：{pkg.name}")
    return pkg


def _build_gk_files_package(pdir: Path, arch: str, out_dir: Optional[Path] = None) -> Path:
    """gk_files 离线包：应用源码（app/、INIT.SQL、scripts/、.env.example）+
    复用 analyze_scheduler 离线包内的目标架构 Python 运行时（vendor/python）与通用 wheels
    （vendor/wheels：fastapi / uvicorn / python-multipart / psycopg2-binary 等），
    目标机首次启动由 appctl.sh 离线创建 .venv，无需联网。"""
    dist = pdir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    pkg = dist / f"gk_files-linux-{arch}-offline.raw.tar.gz"
    if pkg.exists():
        pkg.unlink()

    analyze_pkg = _find_analyze_pkg(arch, out_dir)
    if analyze_pkg is None:
        raise RuntimeError(
            f"缺少 {arch} 架构的内置 Python 运行时来源："
            f"offline_packages/analyze_scheduler-linux-{arch}-offline.tar.gz（请先打包 analyze_scheduler）"
        )

    def _bad(name: str) -> bool:
        base = name.rsplit("/", 1)[-1]
        return (base in (".DS_Store", "__pycache__", ".env") or base.startswith("._")
                or base.endswith(".pyc") or "/.git/" in f"/{name}/" or name == ".env")

    # 逻辑名 -> wheel 文件名前缀（python-multipart 的 wheel 名为 python_multipart）
    required_whls = {
        "fastapi": ("fastapi",),
        "uvicorn": ("uvicorn",),
        "multipart": ("python_multipart", "multipart"),
        "psycopg2": ("psycopg2",),
    }
    found_whls = []

    with tarfile.open(pkg, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        def add_file(src: Path, arc: str) -> None:
            if _bad(arc):
                return
            ti = tf.gettarinfo(str(src), arcname=arc)
            ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
            with open(src, "rb") as fh:
                tf.addfile(ti, fh)

        # 应用源码
        app_dir = pdir / "app"
        if not app_dir.is_dir():
            raise RuntimeError(f"gk_files 缺少 app/ 目录：{app_dir}")
        for child in sorted(app_dir.rglob("*")):
            if child.is_dir():
                continue
            rel = f"app/{child.relative_to(app_dir).as_posix()}"
            if "__pycache__" in rel or rel.startswith("app/data/") or rel.startswith("app/logs/"):
                continue
            add_file(child, rel)
        for rel in ("INIT.SQL", "requirements.txt", "README.md", ".env.example"):
            src = pdir / rel
            if src.is_file():
                add_file(src, rel)
        scripts_dir = pdir / "scripts"
        if scripts_dir.is_dir():
            for child in sorted(scripts_dir.rglob("*")):
                if child.is_file() and "__pycache__" not in child.as_posix() and not child.name.endswith(".pyc"):
                    add_file(child, f"scripts/{child.relative_to(scripts_dir).as_posix()}")
        for child in sorted((pdir / "docs").glob("*")) if (pdir / "docs").is_dir() else []:
            if child.is_file():
                add_file(child, f"docs/{child.name}")

        # 复用 analyze_scheduler 离线包中的目标架构 Python 运行时与 wheels
        with tarfile.open(analyze_pkg, "r:gz") as src_tf:
            for m in src_tf.getmembers():
                name = m.name[2:] if m.name.startswith("./") else m.name
                if "/vendor/python/" in name or name.endswith("/vendor/python"):
                    part = name.split("/vendor/python", 1)[1].lstrip("/")
                    arc = "vendor/python" + (("/" + part) if part else "")
                    if not arc or arc.endswith("/."):
                        continue
                    m2 = m
                    m2.name = arc
                    m2.uid = m2.gid = 0; m2.uname = m2.gname = "root"; m2.pax_headers = {}
                    if m2.isdir():
                        tf.addfile(m2)
                    elif m2.isfile():
                        f = src_tf.extractfile(m)
                        if f is not None:
                            tf.addfile(m2, f)
                    elif m2.issym() or m2.islnk():
                        tf.addfile(m2)
                elif "/vendor/wheels/" in name and name.endswith(".whl"):
                    whl_name = name.rsplit("/", 1)[-1]
                    low = whl_name.lower()
                    # 保留 analyze 包内全部 wheels（含 starlette / pydantic 等传递依赖），
                    # 否则离线 pip install 无法解析依赖
                    found_whls.append(whl_name)
                    data = src_tf.extractfile(m).read()
                    ti = tarfile.TarInfo(f"vendor/wheels/{whl_name}")
                    ti.size = len(data); ti.mode = 0o644
                    ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
                    tf.addfile(ti, io.BytesIO(data))

        missing_whls = [name for name, reqs in required_whls.items()
                        if not any(w.lower().startswith(req) for w in found_whls for req in reqs)]
        if missing_whls:
            raise RuntimeError(f"analyze_scheduler 离线包缺少 gk_files 所需 wheels：{', '.join(missing_whls)}")

        info_txt = (
            "PKG_PROJECT=gk_files\n"
            f"PKG_ARCH={arch}\n"
            "DEFAULT_PORT=8013\n"
            "VERSION=1.0.0\n"
        ).encode("utf-8")
        ti = tarfile.TarInfo("PACKAGE_INFO.txt")
        ti.size = len(info_txt); ti.mode = 0o644
        ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
        tf.addfile(ti, io.BytesIO(info_txt))
    say(f"[构建] gk_files（FastAPI）源码 + 内置 Python 运行时 + 离线 wheels 已归档：{pkg.name}")
    return pkg


def _build_gk_url_package(pdir: Path, arch: str, out_dir: Optional[Path] = None) -> Path:
    """gk_url 离线包：应用源码（gk_url.py / tickets.py / auth.py / README.md / web/）+
    纯 Python 驱动 vendor/pymysql + 复用 analyze_scheduler 离线包内的目标架构 Python
    运行时（vendor/python）与 psycopg2-binary wheel（vendor/wheels），
    目标机首次启动由 appctl.sh 离线创建 .venv，用于 GaussDB 统计查询与 MySQL 数据同步。"""
    dist = pdir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    pkg = dist / f"gk_url-linux-{arch}-offline.raw.tar.gz"
    if pkg.exists():
        pkg.unlink()

    analyze_pkg = _find_analyze_pkg(arch, out_dir)
    if analyze_pkg is None:
        raise RuntimeError(
            f"缺少 {arch} 架构的内置 Python 运行时来源："
            f"offline_packages/analyze_scheduler-linux-{arch}-offline.tar.gz（请先打包 analyze_scheduler）"
        )

    def _bad(rel: str) -> bool:
        base = rel.rsplit("/", 1)[-1]
        return (base in (".DS_Store", "__pycache__", ".env") or base.startswith("._")
                or base.endswith(".pyc") or "/.git/" in f"/{rel}/")

    for rel in ("gk_url.py", "tickets.py", "auth.py", "README.md", "web"):
        if not (pdir / rel).exists():
            raise RuntimeError(f"gk_url 缺少文件：{pdir / rel}")

    found_psycopg2 = False
    with tarfile.open(pkg, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        def add_file(src: Path, arc: str) -> None:
            if _bad(arc):
                return
            ti = tf.gettarinfo(str(src), arcname=arc)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            with open(src, "rb") as fh:
                tf.addfile(ti, fh)

        # 应用源码（根目录直接放文件，与原有 gk_url 包结构一致）
        for rel in ("gk_url.py", "tickets.py", "auth.py", "README.md"):
            add_file(pdir / rel, rel)
        for child in sorted((pdir / "web").rglob("*")):
            if child.is_dir():
                continue
            rel = "web/" + child.relative_to(pdir / "web").as_posix()
            add_file(child, rel)
        # 纯 Python MySQL 驱动（若已放置则随包携带）
        vendor_pymysql = pdir / "vendor" / "pymysql"
        if vendor_pymysql.is_dir():
            for child in sorted(vendor_pymysql.rglob("*")):
                if child.is_dir():
                    continue
                rel = "vendor/pymysql/" + child.relative_to(vendor_pymysql).as_posix()
                add_file(child, rel)
        else:
            say("[提示] gk_url/vendor/pymysql 不存在，离线包的 MySQL 数据同步功能将不可用")

        # 复用 analyze_scheduler 离线包中的目标架构 Python 运行时与 psycopg2-binary wheel
        with tarfile.open(analyze_pkg, "r:gz") as src_tf:
            for m in src_tf.getmembers():
                name = m.name[2:] if m.name.startswith("./") else m.name
                if "/vendor/python/" in name or name.endswith("/vendor/python"):
                    part = name.split("/vendor/python", 1)[1].lstrip("/")
                    arc = "vendor/python" + (("/" + part) if part else "")
                    if not arc or arc.endswith("/."):
                        continue
                    m2 = m
                    m2.name = arc
                    m2.uid = m2.gid = 0
                    m2.uname = m2.gname = "root"
                    m2.pax_headers = {}
                    if m2.isdir():
                        tf.addfile(m2)
                    elif m2.isfile():
                        f = src_tf.extractfile(m)
                        if f is not None:
                            tf.addfile(m2, f)
                    elif m2.issym() or m2.islnk():
                        tf.addfile(m2)
                elif "/vendor/wheels/" in name and name.endswith(".whl"):
                    whl_name = name.rsplit("/", 1)[-1]
                    if not whl_name.lower().startswith("psycopg2"):
                        continue  # gk_url 只需要 GaussDB 驱动 psycopg2-binary
                    found_psycopg2 = True
                    data = src_tf.extractfile(m).read()
                    ti = tarfile.TarInfo(f"vendor/wheels/{whl_name}")
                    ti.size = len(data)
                    ti.mode = 0o644
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = "root"
                    tf.addfile(ti, io.BytesIO(data))

        if not found_psycopg2:
            raise RuntimeError(
                f"analyze_scheduler 离线包缺少 {arch} 架构的 psycopg2-binary wheel，无法离线安装 GaussDB 驱动"
            )
        info_txt = (
            "PKG_PROJECT=gk_url\n"
            f"PKG_ARCH={arch}\n"
            "DEFAULT_PORT=8011\n"
            "VERSION=1.0.0\n"
        ).encode("utf-8")
        ti = tarfile.TarInfo("PACKAGE_INFO.txt")
        ti.size = len(info_txt)
        ti.mode = 0o644
        ti.mtime = int(time.time())
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = "root"
        tf.addfile(ti, io.BytesIO(info_txt))
    say(f"[构建] gk_url 源码 + 内置 Python 运行时 + 离线 psycopg2 wheel 已归档：{pkg.name}")
    return pkg


def _build_release_console_package(pdir: Path, arch: str, out_dir: Optional[Path] = None) -> Path:
    """release_console 离线包：应用源码（server.py / start.sh / static/ / console.server.json / README.md）+
    复用 analyze_scheduler 离线包内的目标架构内置 Python 运行时（vendor/python，3.11）。
    目标机（86）系统 python3 是 3.6 不满足要求，appctl.sh 启动时优先使用包内 vendor/python。
    服务端部署时 appctl.sh 以服务端模式启动（0.0.0.0:8899，本机执行、不走 SSH），
    首次启动缺少 console.json 时由 console.server.json 模板生成。"""
    dist = pdir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    pkg = dist / f"release_console-linux-{arch}-offline.raw.tar.gz"
    if pkg.exists():
        pkg.unlink()

    analyze_pkg = _find_analyze_pkg(arch, out_dir)
    if analyze_pkg is None:
        raise RuntimeError(
            f"缺少 {arch} 架构的内置 Python 运行时来源："
            f"offline_packages/analyze_scheduler-linux-{arch}-offline.tar.gz（请先打包 analyze_scheduler）"
        )

    for rel in ("server.py", "start.sh", "console.server.json", "README.md", "static/index.html",
                "pack_offline.py", "upload_offline.py"):
        if not (pdir / rel).is_file():
            raise RuntimeError(f"release_console 缺少文件：{pdir / rel}")

    def _bad(rel: str) -> bool:
        base = rel.rsplit("/", 1)[-1]
        return (base in (".DS_Store", "__pycache__", ".env") or base.startswith("._")
                or base.endswith(".pyc") or "/.git/" in f"/{rel}/")

    with tarfile.open(pkg, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        def add_file(src: Path, arc: str) -> None:
            if _bad(arc):
                return
            ti = tf.gettarinfo(str(src), arcname=arc)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            with open(src, "rb") as fh:
                tf.addfile(ti, fh)

        # 应用源码（根目录直接放文件，与统一离线包结构一致；console.json 由 appctl 首次启动时从模板生成，不覆盖现场配置）
        for rel in ("server.py", "start.sh", "console.server.json", "README.md",
                    "pack_offline.py", "upload_offline.py"):
            add_file(pdir / rel, rel)
        for child in sorted((pdir / "static").rglob("*")):
            if child.is_dir():
                continue
            rel = "static/" + child.relative_to(pdir / "static").as_posix()
            add_file(child, rel)

        # 复用 analyze_scheduler 离线包中的目标架构 Python 运行时
        with tarfile.open(analyze_pkg, "r:gz") as src_tf:
            for m in src_tf.getmembers():
                name = m.name[2:] if m.name.startswith("./") else m.name
                if "/vendor/python/" in name or name.endswith("/vendor/python"):
                    part = name.split("/vendor/python", 1)[1].lstrip("/")
                    arc = "vendor/python" + (("/" + part) if part else "")
                    if not arc or arc.endswith("/."):
                        continue
                    m2 = m
                    m2.name = arc
                    m2.uid = m2.gid = 0
                    m2.uname = m2.gname = "root"
                    m2.pax_headers = {}
                    if m2.isdir():
                        tf.addfile(m2)
                    elif m2.isfile():
                        f = src_tf.extractfile(m)
                        if f is not None:
                            tf.addfile(m2, f)
                    elif m2.issym() or m2.islnk():
                        tf.addfile(m2)

        info_txt = (
            "PKG_PROJECT=release_console\n"
            f"PKG_ARCH={arch}\n"
            "DEFAULT_PORT=8899\n"
            "VERSION=1.0.0\n"
        ).encode("utf-8")
        ti = tarfile.TarInfo("PACKAGE_INFO.txt")
        ti.size = len(info_txt)
        ti.mode = 0o644
        ti.mtime = int(time.time())
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = "root"
        tf.addfile(ti, io.BytesIO(info_txt))
    say(f"[构建] release_console 源码 + 内置 Python 运行时已归档：{pkg.name}")
    return pkg


def _build_gk_tools_package(pdir: Path, arch: str, out_dir: Optional[Path] = None) -> Path:
    """gk_tools 离线包：应用源码（app/、INIT.SQL、scripts/、.env.example、README.md）+
    复用 analyze_scheduler 离线包内的目标架构 Python 运行时（vendor/python）与通用 wheels
    （fastapi / uvicorn / python-multipart / psycopg2-binary 等），并附带 openpyxl / pypinyin /
    pymysql 纯 Python wheel；同时携带 Oracle JDBC 驱动与连接测试类（app/jdbc/，目标机有 Java 时
    可用于 Oracle 数据源连接测试）；目标机首次启动由 appctl.sh 离线创建 .venv，无需联网。"""
    dist = pdir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    pkg = dist / f"gk_tools-linux-{arch}-offline.raw.tar.gz"
    if pkg.exists():
        pkg.unlink()

    analyze_pkg = _find_analyze_pkg(arch, out_dir)
    if analyze_pkg is None:
        raise RuntimeError(
            f"缺少 {arch} 架构的内置 Python 运行时来源："
            f"offline_packages/analyze_scheduler-linux-{arch}-offline.tar.gz（请先打包 analyze_scheduler）"
        )

    def _bad(name: str) -> bool:
        base = name.rsplit("/", 1)[-1]
        return (base in (".DS_Store", "__pycache__", ".env") or base.startswith("._")
                or base.endswith(".pyc") or "/.git/" in f"/{name}/" or name == ".env")

    required_whls = {
        "fastapi": ("fastapi",),
        "uvicorn": ("uvicorn",),
        "multipart": ("python_multipart", "multipart"),
        "psycopg2": ("psycopg2",),
        "openpyxl": ("openpyxl",),
        "pypinyin": ("pypinyin",),
        "et_xmlfile": ("et_xmlfile",),
        "pymysql": ("pymysql",),
    }
    found_whls = []

    # 额外依赖（openpyxl / pypinyin 及其传递依赖 et_xmlfile）均为纯 Python wheel，架构无关；
    # 持久化缓存在 dist/.wheels_cache_gk_tools，后续重复打包直接复用，无需联网、不再重下
    extra_dir = dist / ".wheels_cache_gk_tools"
    _need_whls = ("openpyxl", "pypinyin", "pymysql", "et_xmlfile")
    _cached_names = {w.name.lower() for w in extra_dir.glob("*.whl")} if extra_dir.is_dir() else set()
    if not all(any(n.startswith(pref) for n in _cached_names) for pref in _need_whls):
        if extra_dir.exists():
            import shutil as _sh
            _sh.rmtree(extra_dir)
        extra_dir.mkdir(parents=True, exist_ok=True)
        rc = run_cmd([sys.executable, "-m", "pip", "download", "--dest", str(extra_dir),
                      "--only-binary=:all:", "--platform", "any", "--python-version", "311",
                      "openpyxl==3.1.5", "pypinyin==0.51.0", "pymysql==1.1.1"], pdir)
        if rc != 0:
            raise RuntimeError(f"下载 gk_tools 额外离线 wheels 失败（{arch}）")
    else:
        say(f"[缓存] 复用 gk_tools 离线 wheels 缓存（{len(_cached_names)} 个 whl，免联网）")

    # Excel 智能处理依赖：pandas / numpy（按目标架构）/ xlrd / XlsxWriter 等；同样持久化缓存
    bin_dir = dist / f".wheels_cache_gk_tools_{arch}"
    _need_bin = ("pandas", "numpy", "xlrd", "xlsxwriter", "python_dateutil", "pytz", "tzdata", "six")
    _bin_names = {w.name.lower() for w in bin_dir.glob("*.whl")} if bin_dir.is_dir() else set()
    if not all(any(n.startswith(pref) for n in _bin_names) for pref in _need_bin):
        if bin_dir.exists():
            import shutil as _sh2
            _sh2.rmtree(bin_dir)
        bin_dir.mkdir(parents=True, exist_ok=True)
        platform_tag = "manylinux2014_aarch64" if arch == "aarch64" else "manylinux2014_x86_64"
        rc = run_cmd([sys.executable, "-m", "pip", "download", "--dest", str(bin_dir),
                      "--only-binary=:all:", "--platform", platform_tag,
                      "--python-version", "311", "--implementation", "cp", "--abi", "cp311",
                      "pandas==2.2.3", "numpy==1.26.4", "xlrd==2.0.1", "XlsxWriter==3.2.0",
                      "python-dateutil==2.9.0.post0", "pytz==2024.2", "tzdata==2024.2", "six==1.16.0"], pdir)
        if rc != 0:
            raise RuntimeError(f"下载 gk_tools Excel 处理依赖 wheels 失败（{arch}）")
    else:
        say(f"[缓存] 复用 gk_tools {arch} Excel 依赖 wheels 缓存（{len(_bin_names)} 个 whl，免联网）")

    with tarfile.open(pkg, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        def add_file(src: Path, arc: str) -> None:
            if _bad(arc):
                return
            ti = tf.gettarinfo(str(src), arcname=arc)
            ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
            with open(src, "rb") as fh:
                tf.addfile(ti, fh)

        app_dir = pdir / "app"
        if not app_dir.is_dir():
            raise RuntimeError(f"gk_tools 缺少 app/ 目录：{app_dir}")
        for child in sorted(app_dir.rglob("*")):
            if child.is_dir():
                continue
            rel = f"app/{child.relative_to(app_dir).as_posix()}"
            if "__pycache__" in rel or rel.startswith("app/data/") or rel.startswith("app/logs/"):
                continue
            add_file(child, rel)
        for rel in ("INIT.SQL", "requirements.txt", "README.md", ".env.example"):
            src = pdir / rel
            if src.is_file():
                add_file(src, rel)
        scripts_dir = pdir / "scripts"
        if scripts_dir.is_dir():
            for child in sorted(scripts_dir.rglob("*")):
                if child.is_file() and "__pycache__" not in child.as_posix() and not child.name.endswith(".pyc"):
                    add_file(child, f"scripts/{child.relative_to(scripts_dir).as_posix()}")

        with tarfile.open(analyze_pkg, "r:gz") as src_tf:
            for m in src_tf.getmembers():
                name = m.name[2:] if m.name.startswith("./") else m.name
                if "/vendor/python/" in name or name.endswith("/vendor/python"):
                    part = name.split("/vendor/python", 1)[1].lstrip("/")
                    arc = "vendor/python" + (("/" + part) if part else "")
                    if not arc or arc.endswith("/."):
                        continue
                    m2 = m
                    m2.name = arc
                    m2.uid = m2.gid = 0; m2.uname = m2.gname = "root"; m2.pax_headers = {}
                    if m2.isdir():
                        tf.addfile(m2)
                    elif m2.isfile():
                        f = src_tf.extractfile(m)
                        if f is not None:
                            tf.addfile(m2, f)
                    elif m2.issym() or m2.islnk():
                        tf.addfile(m2)
                elif "/vendor/wheels/" in name and name.endswith(".whl"):
                    whl_name = name.rsplit("/", 1)[-1]
                    found_whls.append(whl_name)
                    data = src_tf.extractfile(m).read()
                    ti = tarfile.TarInfo(f"vendor/wheels/{whl_name}")
                    ti.size = len(data); ti.mode = 0o644
                    ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
                    tf.addfile(ti, io.BytesIO(data))

        for _wdir in (extra_dir, bin_dir):
            for whl in sorted(_wdir.glob("*.whl")):
                if whl.name in found_whls:
                    continue
                found_whls.append(whl.name)
                data = whl.read_bytes()
                ti = tarfile.TarInfo(f"vendor/wheels/{whl.name}")
                ti.size = len(data); ti.mode = 0o644
                ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
                tf.addfile(ti, io.BytesIO(data))

        missing_whls = [name for name, reqs in required_whls.items()
                        if not any(w.lower().startswith(req) for w in found_whls for req in reqs)]
        if missing_whls:
            raise RuntimeError(f"gk_tools 离线包缺少 wheels：{', '.join(missing_whls)}")
        if not any(w.lower().startswith("pandas") for w in found_whls) or not any(w.lower().startswith("numpy") for w in found_whls):
            raise RuntimeError("gk_tools 离线包缺少 pandas / numpy wheels（Excel 智能处理依赖）")

        info_txt = (
            "PKG_PROJECT=gk_tools\n"
            f"PKG_ARCH={arch}\n"
            "DEFAULT_PORT=8012\n"
            "VERSION=1.0.0\n"
        ).encode("utf-8")
        ti = tarfile.TarInfo("PACKAGE_INFO.txt")
        ti.size = len(info_txt); ti.mode = 0o644
        ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
        tf.addfile(ti, io.BytesIO(info_txt))

    say(f"[构建] gk_tools（FastAPI）源码 + 内置 Python 运行时 + 离线 wheels 已归档：{pkg.name}")
    return pkg


def _build_gauss_check_package(pdir: Path, arch: str, out_dir: Optional[Path] = None) -> Path:
    """gauss_check（原 04.巡检，仓库 simsundb/checksql）离线包：GaussDB 巡检 Web 版（Java）。
    包含源码、web/、query/、lib/ 依赖 jar、config.yaml、start_web.sh 与预编译 .build/（若存在），
    不包含敏感配置 db-config.json / db.properties（含明文密码，需人工放到服务器目录）。"""
    dist = pdir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    pkg = dist / f"gauss_check-linux-{arch}-offline.raw.tar.gz"
    if pkg.exists():
        pkg.unlink()
    for rel in ("GaussCheckWeb.java", "start_web.sh", "config.yaml", "web/index.html"):
        if not (pdir / rel).is_file():
            raise RuntimeError(f"gauss_check 缺少文件：{pdir / rel}")

    SENSITIVE = {"db-config.json", "db.properties"}

    def _skip(rel: str) -> bool:
        base = rel.rsplit("/", 1)[-1]
        if base in (".DS_Store", "__pycache__", ".git") or base.startswith("._"):
            return True
        if base in SENSITIVE or base.startswith(".db-config-"):
            return True
        if base.endswith((".pyc", ".log", ".pid", ".xlsx", ".tmp")):
            return True
        if "/.git/" in f"/{rel}/" or rel.startswith((".git/", "data/", "logs/", "run/", "dist/")):
            return True
        return False

    with tarfile.open(pkg, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        def add_file(src: Path, arc: str) -> None:
            if _skip(arc):
                return
            ti = tf.gettarinfo(str(src), arcname=arc)
            ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
            with open(src, "rb") as fh:
                tf.addfile(ti, fh)

        for rel in ("GaussCheckWeb.java", "GaussCheck.java", "start_web.sh", "config.yaml",
                    "README.md", "partkey_check.sql"):
            if (pdir / rel).is_file():
                add_file(pdir / rel, rel)
        for d in ("web", "query", "lib", ".build", "tools"):
            dpath = pdir / d
            if not dpath.is_dir():
                continue
            for child in sorted(dpath.rglob("*")):
                if child.is_dir():
                    continue
                rel = f"{d}/{child.relative_to(dpath).as_posix()}"
                if d == ".build" and not rel.endswith(".class"):
                    continue
                if d == "tools" and (not rel.endswith(".py") and not rel.startswith("tools/")):
                    continue
                if d == "tools" and (rel.startswith("tools/verify_out/") or not rel.endswith(".py")):
                    continue  # 仅打包校验工具脚本，不带输出报告
                if _skip(rel):
                    continue
                add_file(child, rel)

        info_txt = (
            "PKG_PROJECT=gauss_check\n"
            f"PKG_ARCH={arch}\n"
            "DEFAULT_PORT=8003\n"
            "VERSION=1.0.0\n"
        ).encode("utf-8")
        ti = tarfile.TarInfo("PACKAGE_INFO.txt")
        ti.size = len(info_txt); ti.mode = 0o644
        ti.uid = ti.gid = 0; ti.uname = ti.gname = "root"
        tf.addfile(ti, io.BytesIO(info_txt))
    say(f"[构建] gauss_check（Java Web 巡检）源码 + lib 依赖 + web/query 已归档：{pkg.name}")
    return pkg


def build_source_package(project: str, arch: str, refresh_deps: bool = False,
                         out_dir: Optional[Path] = None) -> Path:
    """调用各项目既有构建方式生成原始离线包，返回原始包路径。
    out_dir 用于定位本次已生成的 analyze_scheduler 离线包（自定义 --out 场景）。"""
    info = PROJECTS[project]
    pdir: Path = info["dir"]  # type: ignore[assignment]
    if not pdir.is_dir():
        raise RuntimeError(f"项目目录不存在：{pdir}")

    if project == "db_diff":
        cmd = [sys.executable, "deploy_offline.py", "package", "--only", arch]
        if refresh_deps:
            cmd.append("--refresh-deps")
        rc = run_cmd(cmd, pdir)
        if rc != 0:
            raise RuntimeError(f"db_diff 打包失败（rc={rc}）")
        pkg = latest(list((pdir / "dist").glob(f"db_diff-*-linux-{arch}-offline.tar.gz")))
        if not pkg:
            raise RuntimeError(f"未找到 db_diff {arch} 离线包")
        return pkg

    if project == "analyze_scheduler":
        script = pdir / "deploy" / "prepare_offline_bundle.sh"
        if not script.is_file():
            raise RuntimeError(f"缺少打包脚本：{script}")
        rc = run_cmd(["bash", str(script), "--arch", arch], pdir)
        if rc != 0:
            raise RuntimeError(f"analyze_scheduler 打包失败（rc={rc}）")
        pkg = latest(list((pdir / "deploy" / "offline" / "dist").glob(
            f"analyze_scheduler_offline_linux-{arch}_*.tar.gz")))
        if not pkg:
            raise RuntimeError(f"未找到 analyze_scheduler {arch} 离线包")
        return pkg

    if project == "gk_url":
        return _build_gk_url_package(pdir, arch, out_dir=out_dir)

    if project == "gk_git_check":
        return _build_gk_git_check_package(pdir, arch, out_dir=out_dir)

    if project == "gk_files":
        return _build_gk_files_package(pdir, arch, out_dir=out_dir)

    if project == "gk_tools":
        return _build_gk_tools_package(pdir, arch, out_dir=out_dir)

    if project == "release_console":
        return _build_release_console_package(pdir, arch, out_dir=out_dir)

    if project == "gauss_check":
        return _build_gauss_check_package(pdir, arch, out_dir=out_dir)

    if project == "db_monitor_dsh":
        script = pdir / "deploy" / "release_offline.sh"
        if not script.is_file():
            raise RuntimeError(f"缺少打包脚本：{script}")
        rc = run_cmd(["bash", "deploy/release_offline.sh", "build", arch], pdir)
        if rc != 0:
            raise RuntimeError(f"db_monitor_dsh 打包失败（rc={rc}）")
        pkg = pdir / "dist" / f"db_monitor_dsh_offline_{arch}.tar.gz"
        if not pkg.is_file():
            raise RuntimeError(f"未找到 db_monitor_dsh {arch} 离线包：{pkg}")
        return pkg

    raise RuntimeError(f"未实现项目：{project}")


def _normalized_mode(name: str, mode: int, is_dir: bool) -> int:
    if is_dir:
        return 0o755
    if name.endswith(".sh") or (mode & 0o111):
        return 0o755
    return 0o644


def inject_appctl(src: Path, dst: Path, prefix: str, default_port: Optional[int] = None,
                  project: str = "") -> None:
    """把统一启动脚本 appctl.sh 注入离线包，并统一属主/权限/清理 macOS 垃圾文件。
    default_port 不为空时，把包内 PACKAGE_INFO.txt 的 DEFAULT_PORT 改为该端口（appctl.sh 读取为默认端口）。"""
    if not APPCTL.is_file():
        raise RuntimeError(f"缺少统一启动脚本：{APPCTL}")
    appctl_bytes = APPCTL.read_bytes()
    wrapper_name = prefix + "appctl.sh"
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    seen_wrapper = False
    seen_info = False
    file_count = 0

    def _patch_pkg_info(raw: bytes) -> bytes:
        text = raw.decode("utf-8", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        out_lines, replaced = [], False
        for ln in lines:
            if ln.startswith("DEFAULT_PORT=") or ln.startswith("PORT="):
                if not replaced:
                    out_lines.append("DEFAULT_PORT=%d" % int(default_port))
                    replaced = True
                continue
            out_lines.append(ln)
        if not replaced:
            out_lines.append("DEFAULT_PORT=%d" % int(default_port))
        return ("\n".join(out_lines) + "\n").encode("utf-8")
    try:
        with tarfile.open(src, "r:gz") as fin, tarfile.open(tmp, "w:gz", format=tarfile.PAX_FORMAT) as fout:
            # 保留原始包里的目录结构；analyze_scheduler 需先有顶层目录条目，此处在遍历中自然保留
            for member in fin.getmembers():
                name = member.name[2:] if member.name.startswith("./") else member.name
                if not name or name == ".":
                    continue
                base = name.rstrip("/").rsplit("/", 1)[-1]
                if base == ".DS_Store" or base.startswith("._"):
                    continue
                member.name = name
                member.uid = 0
                member.gid = 0
                member.uname = "root"
                member.gname = "root"
                member.pax_headers = {}
                if member.isdir():
                    member.mode = _normalized_mode(name, member.mode, True)
                    fout.addfile(member)
                elif member.isfile():
                    if name == wrapper_name:
                        data = appctl_bytes
                        seen_wrapper = True
                    else:
                        f = fin.extractfile(member)
                        if f is None:
                            continue
                        data = f.read()
                    if name == "PACKAGE_INFO.txt":
                        seen_info = True
                        if default_port:
                            data = _patch_pkg_info(data)
                    member.mode = _normalized_mode(name, member.mode, False)
                    if name == wrapper_name:
                        member.mode = 0o755
                    member.size = len(data)
                    fout.addfile(member, io.BytesIO(data))
                    file_count += 1
                elif member.issym() or member.islnk():
                    # 保留 Python 运行时里的符号链接（如共享库/terminfo）
                    fout.addfile(member)
                else:
                    # 其他特殊成员不纳入交付包
                    continue
            if default_port and not seen_info:
                info_txt = (
                    (f"PKG_PROJECT={project}\n" if project else "")
                    + f"DEFAULT_PORT={int(default_port)}\n"
                ).encode("utf-8")
                ti = tarfile.TarInfo("PACKAGE_INFO.txt")
                ti.size = len(info_txt)
                ti.mode = 0o644
                ti.mtime = int(time.time())
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                fout.addfile(ti, io.BytesIO(info_txt))
                file_count += 1
            if not seen_wrapper:
                ti = tarfile.TarInfo(wrapper_name)
                ti.size = len(appctl_bytes)
                ti.mode = 0o755
                ti.mtime = int(time.time())
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                fout.addfile(ti, io.BytesIO(appctl_bytes))
                file_count += 1
        os.replace(tmp, dst)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _port_note = f"，DEFAULT_PORT={int(default_port)}" if default_port else ""
    say(f"[注入] {dst.name}：已包含 {wrapper_name}（文件数约 {file_count}{_port_note}）")


def verify_package(path: Path, wrapper_name: str) -> None:
    try:
        with tarfile.open(path, "r:gz") as tf:
            names = tf.getnames()
    except Exception as e:
        raise RuntimeError(f"离线包完整性校验失败：{path}（{e}）")
    if wrapper_name not in names:
        raise RuntimeError(f"离线包缺少统一启动脚本 {wrapper_name}：{path}")
    for bad in ("data/datasources.json", "secret.key"):
        if bad in names:
            raise RuntimeError(f"离线包包含不应打包的敏感文件 {bad}：{path}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def print_manual_guide(arch: str, out_dir: Path) -> None:
    role = "50（麒麟 V10 aarch64）" if arch == "aarch64" else "86（CentOS 7 x86_64）"
    port_diff = 8013 if arch == "aarch64" else 8001
    port_analyze = 8003 if arch == "aarch64" else 8002
    say("")
    say(f"--- 手动拷贝与启动（{role}） ---")
    say(f"1) 人工上传（示例）：")
    say(f"   scp {out_dir}/db_diff-linux-{arch}-offline.tar.gz root@服务器IP:/tmp/")
    say(f"   scp {out_dir}/analyze_scheduler-linux-{arch}-offline.tar.gz root@服务器IP:/tmp/")
    say(f"   scp {out_dir}/db_monitor_dsh-linux-{arch}-offline.tar.gz root@服务器IP:/tmp/")
    say("2) 服务器上解压并启动（统一使用 appctl.sh 选项）：")
    say(f"   # db_diff（端口 {port_diff}）")
    say(f"   mkdir -p /opt/db_diff && tar xzf /tmp/db_diff-linux-{arch}-offline.tar.gz -C /opt/db_diff")
    say(f"   cd /opt/db_diff && bash appctl.sh --start --port {port_diff}")
    say(f"   # analyze_scheduler（包内目录为 analyze_scheduler/，端口 {port_analyze}）")
    say(f"   tar xzf /tmp/analyze_scheduler-linux-{arch}-offline.tar.gz -C /opt")
    say(f"   cd /opt/analyze_scheduler && bash appctl.sh --start --port {port_analyze}")
    say(f"   # db_monitor_dsh（端口 8004）")
    say(f"   mkdir -p /opt/db_monitor_dsh && tar xzf /tmp/db_monitor_dsh-linux-{arch}-offline.tar.gz -C /opt/db_monitor_dsh")
    say(f"   cd /opt/db_monitor_dsh && bash appctl.sh --start --port 8004")
    say(f"   # gk_files（端口 8013；打包时 --port N 可改默认端口）")
    say(f"   mkdir -p /opt/gk_files && tar xzf /tmp/gk_files-linux-{arch}-offline.tar.gz -C /opt/gk_files")
    say(f"   cd /opt/gk_files && bash appctl.sh --start --port 8013")
    say(f"   # gk_tools（端口 8012；打包时 --port N 可改默认端口）")
    say(f"   mkdir -p /opt/gk_tools && tar xzf /tmp/gk_tools-linux-{arch}-offline.tar.gz -C /opt/gk_tools")
    say(f"   cd /opt/gk_tools && bash appctl.sh --start --port 8012")
    say("3) 日常操作（在对应项目目录执行，同一套选项）：")
    say("   bash appctl.sh --status")
    say("   bash appctl.sh --restart")
    say("   bash appctl.sh --restart --port 新端口")
    say("   bash appctl.sh --stop        # 或 --pause")
    say("   bash appctl.sh --logs 100")


def cmd_pack(args: argparse.Namespace) -> int:
    if not APPCTL.is_file():
        say(f"[x] 找不到统一启动脚本：{APPCTL}")
        return 1
    projects = selected_projects(args.project)
    arches = list(ARCHES) if args.arch == "all" else [args.arch]
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    say("=" * 68)
    say("db_diff 多项目统一离线打包（本机只打包，不执行上传；上传请人工拷贝）")
    say(f"项目：{', '.join(projects)}")
    say(f"架构：{', '.join(arches)}")
    say(f"输出目录：{out_dir}")
    say(f"统一启动脚本：{APPCTL}")
    say("=" * 68)

    results: List[Tuple[str, str, Path, int]] = []
    failed: List[str] = []
    for arch in arches:
        for project in projects:
            info = PROJECTS[project]
            label = str(info["label"])
            prefix = str(info["prefix"])
            say("")
            say("-" * 68)
            say(f"[{project}] {label}  → linux-{arch}")
            say("-" * 68)
            try:
                src = build_source_package(project, arch, refresh_deps=bool(args.refresh_deps), out_dir=out_dir)
                dst = out_dir / f"{project}-linux-{arch}-offline.tar.gz"
                inject_appctl(src, dst, prefix, default_port=args.port, project=project)
                verify_package(dst, prefix + "appctl.sh")
                size = dst.stat().st_size
                results.append((project, arch, dst, size))
                say(f"[✓] 生成：{dst}（{size / 1024 / 1024:.2f} MB）")
            except Exception as e:
                say(f"[x] {project} / {arch} 打包失败：{e}")
                failed.append(f"{project}/{arch}")

    # 写 SHA256SUMS（合并输出目录中所有已存在的受管离线包，避免单项目重打时覆盖其他包的校验值）
    if results:
        sums_lines = []
        for pname in PROJECTS:
            for arch in ARCHES:
                pkg = out_dir / f"{pname}-linux-{arch}-offline.tar.gz"
                if not pkg.is_file():
                    continue
                try:
                    sums_lines.append(f"{sha256_file(pkg)}  {pkg.name}")
                except Exception:
                    pass
        if sums_lines:
            (out_dir / "SHA256SUMS.txt").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    say("")
    say("=" * 68)
    if results:
        say("[✓] 离线包清单：")
        for project, arch, dst, size in results:
            say(f"  {project:18s} {arch:8s} {size / 1024 / 1024:6.2f} MB  {dst.name}")
        if (out_dir / "SHA256SUMS.txt").is_file():
            say(f"  校验文件：{out_dir / 'SHA256SUMS.txt'}")
        for arch in arches:
            if any(a == arch for _, a, _, _ in results):
                print_manual_guide(arch, out_dir)
    if failed:
        say("")
        say(f"[x] 失败项：{', '.join(failed)}")
        say("=" * 68)
        return 1
    say("")
    say("[✓] 打包完成。下一步：人工拷贝对应架构的 tar.gz 到服务器，解压后执行 bash appctl.sh --start [--port 端口]")
    say("=" * 68)
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_project = CURRENT_PROJECT or "all"
    epilog = """\
常用示例（在 02.ai_project 根目录：默认全部受管项目；在某个项目目录内：默认只打本项目）:
  python3 pack_offline.py                                   # 默认项目 × 2 种架构（x86_64 + aarch64）
  python3 pack_offline.py --project all                     # 明确打全部受管项目（含 gauss_check / release_console）
  python3 pack_offline.py --project db_diff                 # 只打包 db_diff（两种架构）
  python3 pack_offline.py --project analyze_scheduler --arch aarch64
  python3 pack_offline.py --arch x86_64 --out /tmp/offline   # 指定输出目录

产物位于脚本所在目录的 offline_packages/，每个包内都带有统一启动脚本 appctl.sh：
  bash appctl.sh --start [--port 8003]   # 后台启动/指定端口
  bash appctl.sh --status                # 查看状态
  bash appctl.sh --stop                  # 停止（--pause 同义）
  bash appctl.sh --restart [--port 8003] # 重启/改端口重启
  bash appctl.sh --logs [行数]           # 查看日志
"""
    ap = argparse.ArgumentParser(
        prog="pack_offline.py",
        description="db_diff / analyze_scheduler / db_monitor_dsh / gk_url / gk_git_check / gk_files / gk_tools / release_console / gauss_check 统一离线打包（x86_64 + aarch64）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    ap.add_argument("--project", default=default_project,
                    help=f"项目：默认 {default_project}；all / db_diff / analyze_scheduler / db_monitor_dsh / gk_url / gk_git_check / gk_files / gk_tools / release_console，支持逗号分隔")
    ap.add_argument("--arch", choices=("all", "x86_64", "aarch64"), default="all",
                    help="目标架构：all（默认，两种都打）/ x86_64（86）/ aarch64（50 麒麟）")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help=f"输出目录（默认 {DEFAULT_OUT}）")
    ap.add_argument("--port", type=int, default=None,
                    help="改写离线包默认端口（写入包内 PACKAGE_INFO.txt 的 DEFAULT_PORT，appctl.sh 未指定 --port 时使用；范围 1~65535）")
    ap.add_argument("--refresh-deps", action="store_true",
                    help="忽略本地依赖缓存重新下载（仅 db_diff 的 psycopg2 wheel 支持）")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.port is not None and not (1 <= args.port <= 65535):
        say(f"[x] 端口范围必须是 1~65535：{args.port}")
        return 2
    return cmd_pack(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("\n[!] 已取消")
        sys.exit(130)
    except Exception as exc:
        say(f"[x] 执行失败：{exc}")
        sys.exit(1)
