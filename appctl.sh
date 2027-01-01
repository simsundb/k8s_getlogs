#!/usr/bin/env bash
# =============================================================================
# appctl.sh —— db_diff / analyze_scheduler / db_monitor_dsh / gk_url / gk_git_check /
#              gk_files / gk_tools / release_console 通用离线启动脚本
# -----------------------------------------------------------------------------
# 作者：SunZH | 部门：资源管控中心
#
# 这是“统一离线部署方案”的 3 个脚本之一（另两个是 pack_offline.py、upload_offline.py）：
#   - 离线包内已自带 appctl.sh（位于项目根目录；解压后直接运行）
#   - 同一份脚本自动识别当前目录是哪个项目，统一支持：
#       --start / --status / --stop / --pause / --restart / --port / --logs
#   - 不依赖外网；首次启动会自动使用离线包内依赖准备运行环境
#
# 快速上手（在服务器上，进入解压后的项目目录后执行）：
#   bash appctl.sh --start                  # 后台启动（使用已有/默认端口）
#   bash appctl.sh --start --port 8003      # 后台启动并指定/保存端口
#   bash appctl.sh --status                 # 查看进程、端口与健康状态
#   bash appctl.sh --stop                   # 停止（暂停）
#   bash appctl.sh --pause                  # 等同 --stop
#   bash appctl.sh --restart                # 重启
#   bash appctl.sh --restart --port 8003    # 修改端口并重启
#   bash appctl.sh --port 8033              # 单独指定端口：保存端口并重启（未运行则启动）
#   bash appctl.sh --logs                   # 查看最近 100 行日志
#   bash appctl.sh --logs 200               # 查看最近 200 行日志
#   bash appctl.sh --help                   # 查看本帮助
#
# 各项目默认端口（手动部署时请按目标服务器实际空闲端口传 --port）：
#   db_diff            86(172.19.134.86):8001    50(172.19.141.50):8013
#   analyze_scheduler  86:8002                   50:8003
#   db_monitor_dsh     86:8004                   50:8004
#   gk_url             86:8011                   50:8011
#   gk_git_check       86:8006                   50:8006
#   gk_files           86:8013                   50:8013
#   gk_tools           86:8012                   50:8012
#   release_console    86:8899                   50:8899
#   gauss_check        86:8003                   50:8005（原 04.巡检，Java Web，部署目录 /opt/gauss_check）
#
# 手动拷贝（本脚本不负责上传，由你自行 scp / 拷贝离线包）：
#   db_diff 包（根目录解压）：
#     mkdir -p /opt/db_diff && tar xzf db_diff-linux-aarch64-offline.tar.gz -C /opt/db_diff
#     cd /opt/db_diff && bash appctl.sh --start --port 8013
#     # 首次部署如需登录数据源，请把 data/datasources.json + data/secret.key 放到 /opt/db_diff/data/（600）
#   analyze_scheduler 包（包含 analyze_scheduler/ 目录，解压到 /opt）：
#     tar xzf analyze_scheduler-linux-aarch64-offline.tar.gz -C /opt
#     cd /opt/analyze_scheduler && bash appctl.sh --start --port 8003
#     # 首次部署请先编辑 .env 填写 DB_HOST/DB_PASSWORD 等（权限 600）
#   db_monitor_dsh 包（根目录解压）：
#     mkdir -p /opt/db_monitor_dsh && tar xzf db_monitor_dsh-linux-aarch64-offline.tar.gz -C /opt/db_monitor_dsh
#     cd /opt/db_monitor_dsh && bash appctl.sh --start --port 8004
#
# 说明：
#   - 所有项目都以后台 nohup 方式运行；退出 SSH 后服务继续运行。
#   - 只管理当前目录下的本项目进程，不会影响同机其他项目（8001/8002/8003/8012 等）。
#   - 指定端口会持久化到本项目配置，后续 --status/--restart 自动沿用。
#   - 未指定 --port 时的默认端口：包内 PACKAGE_INFO.txt 的 DEFAULT_PORT（打包时 --port 可改）> 项目默认端口。
#   - 任意项目都支持：--start --port N / --restart --port N / 单独 --port N（保存端口并重启）。
#   - 日志通过 --logs [行数] 查看；首次启动前不会联网 pip 安装。
# =============================================================================
set -u

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR" || exit 1

ACTION=""
PORT_ARG=""
PORT_GIVEN=0
LINES=100
KIND=""

say() { printf '%s\n' "$*"; }
info() { printf '[信息] %s\n' "$*"; }
warn() { printf '[警告] %s\n' "$*" >&2; }
die() { printf '[错误] %s\n' "$*" >&2; exit 1; }

usage() {
    awk 'NR == 1 { next } /^set -u/ { exit } { sub(/^# ?/, ""); print }' "${BASH_SOURCE[0]}"
}

set_action() {
    local new="$1"
    if [ -n "$ACTION" ] && [ "$ACTION" != "$new" ]; then
        die "一次只能执行一个操作（已有 --$ACTION，又传入 --$new）；可运行 --help 查看用法"
    fi
    ACTION="$new"
}

# -----------------------------------------------------------------------------
# 解析参数（统一选项风格：--start / --status / --stop / --pause / --restart / --port）
# -----------------------------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        --start|-start)          set_action start; shift ;;
        --status|-status)        set_action status; shift ;;
        --stop|-stop)            set_action stop; shift ;;
        --pause|-pause)          set_action stop; shift ;;
        --restart|-restart)      set_action restart; shift ;;
        --port|-p)
            [ $# -ge 2 ] || die "--port 后面需要端口号，例如: bash appctl.sh --start --port 8003"
            PORT_ARG="$2"; PORT_GIVEN=1; shift 2 ;;
        --port=*)
            PORT_ARG="${1#*=}"; PORT_GIVEN=1; shift ;;
        --logs|--log)
            set_action logs; shift
            if [ $# -gt 0 ]; then
                case "$1" in
                    ''|*[!0-9]*) ;;
                    *) LINES="$1"; shift ;;
                esac
            fi ;;
        --lines|-n)
            [ $# -ge 2 ] || die "$1 后面需要行数，例如: --logs --lines 200"
            LINES="$2"; shift 2 ;;
        -h|--help|help)
            usage; exit 0 ;;
        *)
            warn "未知参数：$1"
            usage
            exit 2 ;;
    esac
done

if [ -n "$PORT_ARG" ]; then
    case "$PORT_ARG" in
        ''|*[!0-9]*) die "端口必须是数字：$PORT_ARG" ;;
    esac
    if [ "$PORT_ARG" -lt 1 ] || [ "$PORT_ARG" -gt 65535 ]; then
        die "端口范围必须是 1~65535：$PORT_ARG"
    fi
fi

# 只指定 --port 时：保存端口并重启（未运行时自动启动）
if [ -z "$ACTION" ]; then
    if [ "$PORT_GIVEN" -eq 1 ]; then
        ACTION="restart"
        info "已指定端口 $PORT_ARG：保存端口并重启（若未运行则启动）"
    else
        usage
        exit 0
    fi
fi

# -----------------------------------------------------------------------------
# 自动识别项目类型
# -----------------------------------------------------------------------------
detect_project() {
    if [ -f "$APP_DIR/GaussCheckWeb.java" ] && [ -f "$APP_DIR/start_web.sh" ] && [ -d "$APP_DIR/web" ]; then
        KIND="gauss_check"
    elif [ -d "$APP_DIR/dbdiff" ] && [ -f "$APP_DIR/app.py" ] && [ -f "$APP_DIR/db_diff_ctl.sh" ]; then
        KIND="db_diff"
    elif [ -f "$APP_DIR/scheduler.py" ] && [ -f "$APP_DIR/platformctl.sh" ] && [ -f "$APP_DIR/deploy/analyze_bgctl.sh" ]; then
        KIND="analyze_scheduler"
    elif [ -f "$APP_DIR/monitorctl.sh" ] && [ -d "$APP_DIR/monitor" ] && [ -f "$APP_DIR/app.py" ]; then
        KIND="db_monitor_dsh"
    elif [ -f "$APP_DIR/gk_url.py" ] && [ -d "$APP_DIR/web" ]; then
        KIND="gk_url"
    elif [ -f "$APP_DIR/app/main.py" ] && [ -f "$APP_DIR/app/routers/web.py" ] && [ -f "$APP_DIR/app/sql/init.sql" ]; then
        KIND="gk_git_check"
    elif [ -f "$APP_DIR/app/excel_engine.py" ] && [ -f "$APP_DIR/app/main.py" ] && [ -f "$APP_DIR/INIT.SQL" ]; then
        KIND="gk_tools"
    elif [ -f "$APP_DIR/INIT.SQL" ] && [ -f "$APP_DIR/app/main.py" ] && [ -f "$APP_DIR/requirements.txt" ]; then
        KIND="gk_files"
    elif [ -f "$APP_DIR/server.py" ] && [ -f "$APP_DIR/start.sh" ] && [ -d "$APP_DIR/static" ]; then
        KIND="release_console"
    else
        die "无法识别当前目录的项目类型：$APP_DIR
请确认这是从统一离线包解压出来的项目目录（包含 dbdiff/ 或 platformctl.sh 或 monitorctl.sh）。"
    fi
}

# 校验离线包架构是否与当前服务器一致（避免新手把 x86_64 包误传到 aarch64 服务器）
check_package_arch() {
    local pkg_arch="" host_arch
    host_arch="$(uname -m 2>/dev/null || echo unknown)"
    case "$host_arch" in
        amd64) host_arch="x86_64" ;;
        arm64) host_arch="aarch64" ;;
    esac
    if [ -f "$APP_DIR/PACKAGE_INFO.txt" ]; then
        pkg_arch="$(grep -E '^PKG_ARCH=' "$APP_DIR/PACKAGE_INFO.txt" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '\r[:space:]')"
    elif [ -f "$APP_DIR/vendor/MANIFEST.txt" ]; then
        pkg_arch="$(grep -E '^target_arch=' "$APP_DIR/vendor/MANIFEST.txt" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '\r[:space:]')"
    elif [ -f "$APP_DIR/RELEASE_INFO.txt" ]; then
        pkg_arch="$(grep -E '^arch=' "$APP_DIR/RELEASE_INFO.txt" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '\r[:space:]')"
    fi
    if [ -n "$pkg_arch" ] && [ "$pkg_arch" != "$host_arch" ]; then
        die "离线包架构不匹配：当前离线包是 ${pkg_arch}，当前服务器是 ${host_arch}。
请换用对应架构的离线包：86 用 x86_64，50（麒麟）用 aarch64。"
    fi
}

# 读取已保存的端口 / 默认端口
resolve_port() {
    # 端口优先级：已保存端口（--port 持久化） > 离线包 PACKAGE_INFO.txt 的 DEFAULT_PORT（打包 --port 写入） > 项目默认端口
    local p="" fallback=""
    case "$KIND" in
        db_diff)
            if [ -f "$APP_DIR/data/service.conf" ]; then
                p="$(grep -E '^[[:space:]]*PORT=' "$APP_DIR/data/service.conf" 2>/dev/null | tail -1 | cut -d= -f2 | tr -dc '0-9')"
            fi
            if [ -z "$p" ] && [ -f "$APP_DIR/data/port.json" ]; then
                p="$(sed -n 's/.*"port"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' "$APP_DIR/data/port.json" 2>/dev/null | head -1)"
            fi
            fallback=8001
            ;;
        analyze_scheduler)
            if [ -f "$APP_DIR/run/port" ]; then
                p="$(tr -dc '0-9' < "$APP_DIR/run/port" 2>/dev/null)"
            fi
            if [ -z "$p" ] && [ -f "$APP_DIR/.env" ]; then
                p="$(grep -E '^[[:space:]]*WEB_PORT=' "$APP_DIR/.env" 2>/dev/null | tail -1 | cut -d= -f2 | tr -dc '0-9')"
            fi
            fallback=8002
            ;;
        db_monitor_dsh)
            if [ -f "$APP_DIR/config/runtime.env" ]; then
                p="$(grep -E '^[[:space:]]*PORT=' "$APP_DIR/config/runtime.env" 2>/dev/null | tail -1 | cut -d= -f2 | tr -dc '0-9')"
            fi
            fallback=8004
            ;;
        gk_url)
            if [ -f "$APP_DIR/config/runtime.env" ]; then
                p="$(grep -E '^[[:space:]]*PORT=' "$APP_DIR/config/runtime.env" 2>/dev/null | tail -1 | cut -d= -f2 | tr -dc '0-9')"
            fi
            fallback=8011
            ;;
        gk_git_check)
            if [ -f "$APP_DIR/run/port" ]; then
                p="$(tr -dc '0-9' < "$APP_DIR/run/port" 2>/dev/null)"
            fi
            fallback=8006
            ;;
        gk_files)
            if [ -f "$APP_DIR/run/port" ]; then
                p="$(tr -dc '0-9' < "$APP_DIR/run/port" 2>/dev/null)"
            fi
            fallback=8013
            ;;
        gk_tools)
            if [ -f "$APP_DIR/run/port" ]; then
                p="$(tr -dc '0-9' < "$APP_DIR/run/port" 2>/dev/null)"
            fi
            fallback=8012
            ;;
        release_console)
            if [ -f "$APP_DIR/run/port" ]; then
                p="$(tr -dc '0-9' < "$APP_DIR/run/port" 2>/dev/null)"
            fi
            fallback=8899
            ;;
        gauss_check)
            if [ -f "$APP_DIR/run/port" ]; then
                p="$(tr -dc '0-9' < "$APP_DIR/run/port" 2>/dev/null)"
            fi
            fallback=8003
            ;;
    esac
    if [ -z "$p" ] && [ -f "$APP_DIR/PACKAGE_INFO.txt" ]; then
        p="$(grep -E '^DEFAULT_PORT=' "$APP_DIR/PACKAGE_INFO.txt" 2>/dev/null | tail -1 | cut -d= -f2 | tr -dc '0-9')"
    fi
    echo "${p:-$fallback}"
}

# 写入/更新 key=value 配置文件（保留其他行，不存在则创建）
set_kv_file() {
    local file="$1" key="$2" val="$3"
    mkdir -p "$(dirname "$file")"
    if [ ! -f "$file" ]; then
        printf '%s=%s\n' "$key" "$val" > "$file"
    elif grep -qE "^[[:space:]]*${key}=" "$file" 2>/dev/null; then
        sed -i.bak "s|^[[:space:]]*${key}=.*|${key}=${val}|" "$file" 2>/dev/null
        rm -f "${file}.bak" 2>/dev/null || true
    else
        printf '\n%s=%s\n' "$key" "$val" >> "$file"
    fi
}

# 保存指定端口（不同项目持久化位置不同，但用户只需记住 --port）
save_port() {
    local p="$1"
    case "$KIND" in
        db_diff)
            mkdir -p "$APP_DIR/data"
            # 保留 service.conf 中除 PORT 外的其他配置行（db_diff_ctl.sh 会 source 该文件）
            set_kv_file "$APP_DIR/data/service.conf" "PORT" "$p"
            printf '{"port": %s}\n' "$p" > "$APP_DIR/data/port.json"
            ;;
        analyze_scheduler)
            if [ ! -f "$APP_DIR/.env" ]; then
                if [ -f "$APP_DIR/.env.example" ]; then
                    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
                    chmod 600 "$APP_DIR/.env" 2>/dev/null || true
                    warn "未发现 $APP_DIR/.env，已从 .env.example 创建（请填写数据库连接配置）"
                else
                    die "缺少 $APP_DIR/.env 与 .env.example，无法设置端口"
                fi
            fi
            set_kv_file "$APP_DIR/.env" "WEB_PORT" "$p"
            chmod 600 "$APP_DIR/.env" 2>/dev/null || true
            mkdir -p "$APP_DIR/run" 2>/dev/null || true
            printf '%s\n' "$p" > "$APP_DIR/run/port" 2>/dev/null || true
            ;;
        db_monitor_dsh)
            mkdir -p "$APP_DIR/config"
            set_kv_file "$APP_DIR/config/runtime.env" "PORT" "$p"
            chmod 600 "$APP_DIR/config/runtime.env" 2>/dev/null || true
            ;;
        gk_url)
            mkdir -p "$APP_DIR/config"
            set_kv_file "$APP_DIR/config/runtime.env" "PORT" "$p"
            chmod 600 "$APP_DIR/config/runtime.env" 2>/dev/null || true
            ;;
        gk_git_check)
            mkdir -p "$APP_DIR/run" "$APP_DIR/data" "$APP_DIR/logs"
            printf '%s\n' "$p" > "$APP_DIR/run/port" 2>/dev/null || true
            ;;
        gk_files)
            mkdir -p "$APP_DIR/run" "$APP_DIR/data" "$APP_DIR/logs"
            printf '%s\n' "$p" > "$APP_DIR/run/port" 2>/dev/null || true
            ;;
        gk_tools)
            mkdir -p "$APP_DIR/run" "$APP_DIR/data" "$APP_DIR/logs"
            printf '%s\n' "$p" > "$APP_DIR/run/port" 2>/dev/null || true
            ;;
        release_console)
            mkdir -p "$APP_DIR/run" "$APP_DIR/logs"
            printf '%s\n' "$p" > "$APP_DIR/run/port" 2>/dev/null || true
            ;;
        gauss_check)
            mkdir -p "$APP_DIR/run" "$APP_DIR/logs"
            printf '%s\n' "$p" > "$APP_DIR/run/port" 2>/dev/null || true
            ;;
    esac
}

# -----------------------------------------------------------------------------
# 各项目首次启动准备
# -----------------------------------------------------------------------------
prepare_db_diff() {
    mkdir -p "$APP_DIR/data" "$APP_DIR/data/exports" "$APP_DIR/data/logs" 2>/dev/null || true
    [ -x "$APP_DIR/db_diff_ctl.sh" ] || chmod 755 "$APP_DIR/db_diff_ctl.sh" 2>/dev/null || true
    if [ ! -f "$APP_DIR/data/datasources.json" ] && [ "$ACTION" = "start" ]; then
        warn "未发现 $APP_DIR/data/datasources.json（以及 secret.key）"
        warn "首次部署请把项目目录 data/datasources.json 与 data/secret.key 拷到 $APP_DIR/data/（权限 600）；"
        warn "否则启动后可打开页面在「数据源管理」重新配置。"
    fi
}

prepare_analyze() {
    chmod +x "$APP_DIR/platformctl.sh" "$APP_DIR"/deploy/*.sh 2>/dev/null || true
    # 1) 先检查/创建 .env，配置不全时尽快给出提示，避免白等离线环境准备
    if [ ! -f "$APP_DIR/.env" ]; then
        if [ -f "$APP_DIR/.env.example" ]; then
            cp "$APP_DIR/.env.example" "$APP_DIR/.env"
            chmod 600 "$APP_DIR/.env"
            warn "已从 .env.example 创建 $APP_DIR/.env"
            warn "请先编辑 .env 填写 DB_HOST / DB_USER / DB_PASSWORD 等数据库配置，然后重新执行：bash appctl.sh --start --port $PORT"
            exit 2
        else
            die "缺少 $APP_DIR/.env，无法启动（请先配置数据库连接）"
        fi
    fi
    chmod 600 "$APP_DIR/.env" 2>/dev/null || true
    if grep -qE '^[[:space:]]*DB_PASSWORD=(change_me)?[[:space:]]*$' "$APP_DIR/.env" 2>/dev/null; then
        warn "检测到 $APP_DIR/.env 中的 DB_PASSWORD 仍为模板占位值"
        warn "请编辑 .env 填写真实数据库密码后重新执行：bash appctl.sh --start --port $PORT"
        exit 2
    fi
    # 2) 首次启动时使用包内 Python 运行时 + vendor/wheels 离线创建 .venv
    if [ ! -x "$APP_DIR/.venv/bin/python" ] || \
       ! "$APP_DIR/.venv/bin/python" -c 'import fastapi, uvicorn, jinja2, psycopg2, multipart' >/dev/null 2>&1; then
        if [ -f "$APP_DIR/deploy/install_offline.sh" ]; then
            info "检测到首次运行或依赖不完整，正在离线准备 Python 环境（不联网）..."
            bash "$APP_DIR/deploy/install_offline.sh" || die "离线依赖安装失败，请查看上方输出"
        else
            die "缺少 $APP_DIR/.venv 且找不到 deploy/install_offline.sh，无法启动"
        fi
    fi
}

prepare_monitor() {
    chmod +x "$APP_DIR/start_monitor.sh" "$APP_DIR/monitorctl.sh" "$APP_DIR/install_linux.sh" 2>/dev/null || true
    mkdir -p "$APP_DIR/config" 2>/dev/null || true
    # 检查元数据库/数据源配置；缺失时给出明确的新手提示，而不是让页面报连接失败
    if [ ! -f "$APP_DIR/config/seed_datasources.json" ] && \
       ! grep -qE '^[[:space:]]*GK_DM_META_PASSWORD=' "$APP_DIR/config/runtime.env" 2>/dev/null; then
        warn "未发现 $APP_DIR/config/seed_datasources.json（元数据库/数据源配置）"
        warn "首次部署请把项目目录 config/secret.key、config/seed_datasources.json、config/runtime.env 拷到 $APP_DIR/config/（权限 600）后重试。"
        exit 2
    fi
    # 启动前检查是否有 Python 3.7+ 且带 psycopg2 的解释器（与 start_monitor.sh 的候选顺序一致）
    if ! monitor_python_ready; then
        if [ -f "$APP_DIR/install_linux.sh" ] && [ -d "$APP_DIR/wheels" ]; then
            info "检测到首次运行或运行环境不完整，正在离线准备（不联网）..."
            bash "$APP_DIR/install_linux.sh" --dir "$APP_DIR" --port "$1" --no-start || \
                die "离线环境准备失败，请查看上方输出"
        else
            warn "未检测到可用 .venv 或 wheels/，将尝试使用服务器已有 Python 启动"
        fi
    fi
}

monitor_python_ready() {
    local p
    for p in "$APP_DIR/.venv/bin/python" "/opt/analyze_scheduler/.venv/bin/python" \
             "$(command -v python3 2>/dev/null || true)" "/usr/bin/python3" "/usr/local/bin/python3"; do
        [ -n "$p" ] || continue
        [ -x "$p" ] || continue
        if "$p" -c 'import sys, psycopg2; sys.exit(0 if sys.version_info >= (3, 7) else 1)' >/dev/null 2>&1; then
            return 0
        fi
    done
    return 1
}

# -----------------------------------------------------------------------------
# 进程身份校验：仅凭 PID 存活不足以证明是「本项目的进程」（PID 可能被系统复用），
# 额外核对命令行 / 工作目录，避免 stop/restart 误杀同机其他服务。
# -----------------------------------------------------------------------------
pid_alive() {
    local pid="$1"
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    case "$(ps -o stat= -p "$pid" 2>/dev/null | tr -d '[:space:]')" in
        Z*) return 1 ;;
    esac
    return 0
}

pid_cmd_contains() {
    local pid="$1" pat="$2"
    ps -o args= -p "$pid" 2>/dev/null | grep -Fq -- "$pat"
}

pid_cwd_is_app() {
    local pid="$1" cwd=""
    if [ -e "/proc/$pid/cwd" ]; then
        cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    elif command -v lsof >/dev/null 2>&1; then
        cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)"
    fi
    [ -z "$cwd" ] && return 0   # 无法读取时不做否定判断，交给命令行匹配兜底
    [ "$cwd" = "$APP_DIR" ]
}

# -----------------------------------------------------------------------------
# gk_url（内网地址导航中心）：Web 服务本身纯 Python 标准库实现；
#   申请单统计（GaussDB）需要 psycopg2，数据同步（MySQL）使用源码内置 vendor/pymysql。
#   离线包内自带 vendor/python（Python 3.11 运行时）+ vendor/wheels（psycopg2-binary），
#   首次启动离线创建 .venv 并安装 psycopg2；若缺少离线依赖则回退复用同机已有 .venv
#   或系统 python3（缺 psycopg2 时给出中文警告，统计页会提示缺少驱动，其他功能正常）。
# -----------------------------------------------------------------------------
PY_BIN=""

_url_py_ok() {
    local p="$1"
    [ -n "$p" ] && [ -x "$p" ] || return 1
    "$p" -c 'import sys, psycopg2; sys.exit(0 if sys.version_info >= (3,6) else 1)' >/dev/null 2>&1
}

prepare_url() {
    mkdir -p "$APP_DIR/data" "$APP_DIR/logs" "$APP_DIR/config" "$APP_DIR/run" 2>/dev/null || true
    chmod +x "$APP_DIR/gk_url.py" 2>/dev/null || true
    PY_BIN=""

    # 1) 已有 .venv 且 psycopg2 可用：直接使用
    if _url_py_ok "$APP_DIR/.venv/bin/python"; then
        PY_BIN="$APP_DIR/.venv/bin/python"
        return 0
    fi

    # 2) 首次运行：用包内 vendor/python 离线创建 .venv，并从 vendor/wheels 安装 psycopg2-binary
    local base_py="" cand
    for cand in "$APP_DIR/vendor/python/bin/python3.11" "$APP_DIR/vendor/python/bin/python3" \
                /opt/analyze_scheduler/vendor/python/bin/python3.11 /opt/analyze_scheduler/.venv/bin/python \
                /opt/gk_files/.venv/bin/python \
                "$(command -v python3.11 2>/dev/null || true)" "$(command -v python3 2>/dev/null || true)"; do
        if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' >/dev/null 2>&1; then
            base_py="$cand"; break
        fi
    done

    if [ -d "$APP_DIR/vendor/wheels" ] && [ -n "$base_py" ]; then
        if [ -x "$APP_DIR/.venv/bin/python" ]; then
            info "重新准备 gk_url 独立虚拟环境（离线，不联网）..."
            "$base_py" -m venv --clear "$APP_DIR/.venv" || warn "重建虚拟环境失败：$base_py -m venv --clear"
        else
            info "首次运行：正在用内置 Python 运行时创建独立虚拟环境（不联网）..."
            "$base_py" -m venv "$APP_DIR/.venv" || warn "创建虚拟环境失败：$base_py -m venv"
        fi
        if [ -x "$APP_DIR/.venv/bin/python" ] && ! _url_py_ok "$APP_DIR/.venv/bin/python"; then
            info "正在从离线 wheel 包安装 psycopg2（不联网）..."
            "$APP_DIR/.venv/bin/python" -m pip install --no-index --find-links "$APP_DIR/vendor/wheels" \
                --disable-pip-version-check --no-warn-script-location psycopg2-binary \
                || warn "离线安装 psycopg2 失败：请检查 $APP_DIR/vendor/wheels 是否完整"
        fi
        if _url_py_ok "$APP_DIR/.venv/bin/python"; then
            PY_BIN="$APP_DIR/.venv/bin/python"
            return 0
        fi
    fi

    # 3) 回退：复用同机其他项目已安装 psycopg2 的虚拟环境
    for cand in "$APP_DIR/.venv/bin/python" /opt/gk_files/.venv/bin/python /opt/analyze_scheduler/.venv/bin/python; do
        if _url_py_ok "$cand"; then
            warn "未使用独立 .venv，将复用已有 Python 解释器：$cand"
            PY_BIN="$cand"
            return 0
        fi
    done

    # 4) 最后兜底：系统 Python 3（>=3.6），保证页面导航/资源等原有功能可用
    for cand in "$(command -v python3 2>/dev/null || true)" /usr/bin/python3 /usr/local/bin/python3; do
        [ -n "$cand" ] && [ -x "$cand" ] || continue
        if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3,6) else 1)' >/dev/null 2>&1; then
            warn "未找到可用的 psycopg2 离线依赖（vendor/python + vendor/wheels 或已有 .venv）"
            warn "将使用系统 Python 启动：$cand；「申请单统计」页面会提示缺少 GaussDB 驱动，其他功能不受影响"
            PY_BIN="$cand"
            return 0
        fi
    done
    die "未找到可用的 Python 3（需要 3.6 及以上），请先安装 python3"
}

url_running_pid() {
    local pidf="$APP_DIR/run/gk_url.pid" pid
    [ -f "$pidf" ] || return 1
    pid="$(tr -dc '0-9' < "$pidf" 2>/dev/null)"
    [ -n "$pid" ] || return 1
    if pid_alive "$pid" && pid_cmd_contains "$pid" "gk_url.py"; then
        echo "$pid"
        return 0
    fi
    return 1
}

do_url_start() {
    local act="$1" port="$2" pid newpid ip
    prepare_url
    pid="$(url_running_pid || true)"
    if [ -n "$pid" ]; then
        if [ "$act" = "restart" ]; then
            info "停止旧进程（PID $pid）..."
            kill "$pid" 2>/dev/null || true
            for i in $(seq 1 25); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
            sleep 0.3
            rm -f "$APP_DIR/run/gk_url.pid"
        else
            info "gk_url 已在运行（PID $pid），如需重启请用: bash appctl.sh --restart"
            ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
            say "访问地址：http://${ip}:${port}/"
            return 0
        fi
    fi
    info "启动 gk_url（端口 $port）..."
    nohup "$PY_BIN" -u "$APP_DIR/gk_url.py" --host 0.0.0.0 --port "$port" >> "$APP_DIR/logs/app.log" 2>&1 &
    newpid=$!
    echo "$newpid" > "$APP_DIR/run/gk_url.pid"
    # 轮询等待进程稳定 + 健康检查（最多 10 秒），避免启动慢时误判失败
    local i=0 healthy=0
    while [ "$i" -lt 20 ]; do
        if ! kill -0 "$newpid" 2>/dev/null; then break; fi
        if command -v curl >/dev/null 2>&1 && \
           curl --noproxy '*' -fsS -m 2 "http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; then
            healthy=1; break
        fi
        sleep 0.5; i=$((i + 1))
    done
    if kill -0 "$newpid" 2>/dev/null; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
        say "gk_url 启动成功（PID $newpid）"
        say "访问地址：http://${ip}:${port}/"
        [ "$healthy" -eq 1 ] && say "健康检查：OK  http://127.0.0.1:${port}/healthz"
    else
        rm -f "$APP_DIR/run/gk_url.pid"
        die "gk_url 启动失败，请查看日志：bash appctl.sh --logs"
    fi
}

do_url_stop() {
    local pid
    pid="$(url_running_pid || true)"
    if [ -z "$pid" ]; then
        info "gk_url 未运行"
        rm -f "$APP_DIR/run/gk_url.pid"
        return 0
    fi
    info "停止 gk_url（PID $pid）..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 25); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    sleep 0.3
    rm -f "$APP_DIR/run/gk_url.pid"
    say "gk_url 已停止"
}

do_url_status() {
    local pid
    pid="$(url_running_pid || true)"
    if [ -n "$pid" ]; then
        say "状态：运行中（PID $pid，端口 $PORT）"
        if command -v curl >/dev/null 2>&1; then
            if curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
                say "健康检查：OK  http://127.0.0.1:${PORT}/healthz"
            else
                warn "健康检查：未响应 http://127.0.0.1:${PORT}/healthz"
            fi
        fi
    else
        say "状态：未运行"
    fi
}

do_url_logs() {
    local n="${1:-100}"
    if [ -f "$APP_DIR/logs/app.log" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/app.log ==="
        tail -n "$n" "$APP_DIR/logs/app.log"
    else
        info "日志文件还不存在：$APP_DIR/logs/app.log"
    fi
}

# -----------------------------------------------------------------------------
# release_console（86 服务统一管理台，Python 标准库 Web）：服务端模式（本机执行，不走 SSH）
# 仅依赖 Python 3.7+ 标准库，优先用包内 vendor/python（86 系统自带 3.6 不满足）
# -----------------------------------------------------------------------------
CONSOLE_PY_BIN=""
CONSOLE_PID_FILE="$APP_DIR/run/console.pid"

console_running_pid() {
    local pidf="$CONSOLE_PID_FILE" pid
    [ -f "$pidf" ] || return 1
    pid="$(tr -dc '0-9' < "$pidf" 2>/dev/null)"
    [ -n "$pid" ] || return 1
    if pid_alive "$pid" && pid_cmd_contains "$pid" "$APP_DIR/server.py"; then
        echo "$pid"
        return 0
    fi
    return 1
}

prepare_console() {
    mkdir -p "$APP_DIR/logs" "$APP_DIR/run" 2>/dev/null || true
    CONSOLE_PID_FILE="$APP_DIR/run/console.pid"
    # 首次启动：缺少 console.json 时用服务端模式模板（0.0.0.0 + 本机执行）
    if [ ! -f "$APP_DIR/console.json" ] && [ -f "$APP_DIR/console.server.json" ]; then
        cp "$APP_DIR/console.server.json" "$APP_DIR/console.json"
        info "未发现 console.json，已从 console.server.json 创建（服务端模式：0.0.0.0 监听 + 本机执行）"
    fi
    # 选择 Python 解释器：vendor/python > .venv > 系统 python3.11/3.8/3.7（必须 >= 3.7）
    local cand
    for cand in "$APP_DIR/vendor/python/bin/python3" "$APP_DIR/.venv/bin/python3" \
                "$(command -v python3.11 2>/dev/null || true)" "$(command -v python3.8 2>/dev/null || true)" \
                "$(command -v python3 2>/dev/null || true)" /usr/bin/python3 /usr/local/bin/python3; do
        [ -n "$cand" ] && [ -x "$cand" ] || continue
        if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3,7) else 1)' >/dev/null 2>&1; then
            CONSOLE_PY_BIN="$cand"
            return 0
        fi
    done
    die "未找到 Python 3.7 及以上解释器（release_console 不支持 86 自带的 Python 3.6），请确认离线包内 vendor/python 完整"
}

do_console_start() {
    local act="$1" port="$2" pid newpid ip
    prepare_console
    pid="$(console_running_pid || true)"
    if [ -n "$pid" ]; then
        if [ "$act" = "restart" ]; then
            info "停止旧进程（PID $pid）..."
            kill "$pid" 2>/dev/null || true
            for i in $(seq 1 25); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
            sleep 0.3
            rm -f "$CONSOLE_PID_FILE"
        else
            info "release_console 已在运行（PID $pid），如需重启请用: bash appctl.sh --restart"
            ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
            say "访问地址：http://${ip}:${port}/"
            return 0
        fi
    fi
    info "启动 release_console（端口 $port，服务端模式：本机执行、监听 0.0.0.0）..."
    # RELEASE_CONSOLE_* 环境变量覆盖 console.json，确保部署在 86 上以服务端模式运行
    nohup env RELEASE_CONSOLE_LOCAL_EXEC=1 RELEASE_CONSOLE_HOST=0.0.0.0 RELEASE_CONSOLE_PORT="$port" \
        "$CONSOLE_PY_BIN" -u "$APP_DIR/server.py" --host 0.0.0.0 --port "$port" \
        >> "$APP_DIR/logs/server.log" 2>&1 < /dev/null &
    newpid=$!
    echo "$newpid" > "$CONSOLE_PID_FILE"
    for i in $(seq 1 20); do
        if ! kill -0 "$newpid" 2>/dev/null; then break; fi
        if command -v curl >/dev/null 2>&1 && curl --noproxy '*' -fsS -m 2 "http://127.0.0.1:${port}/healthz" 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
            ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
            say "release_console 启动成功（PID $newpid）"
            say "访问地址：http://${ip}:${port}/"
            return 0
        fi
        sleep 0.5
    done
    if kill -0 "$newpid" 2>/dev/null; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
        warn "已启动（PID $newpid）但首页暂未响应，请查看日志：bash appctl.sh --logs"
        say "访问地址：http://${ip}:${port}/"
        return 0
    fi
    rm -f "$CONSOLE_PID_FILE"
    die "release_console 启动失败，请查看日志：bash appctl.sh --logs"
}

do_console_stop() {
    local pid
    pid="$(console_running_pid || true)"
    if [ -z "$pid" ]; then
        info "release_console 未运行"
        rm -f "$CONSOLE_PID_FILE"
        return 0
    fi
    info "停止 release_console（PID $pid）..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 25); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    sleep 0.3
    rm -f "$CONSOLE_PID_FILE"
    say "release_console 已停止"
}

do_console_status() {
    local pid
    pid="$(console_running_pid || true)"
    if [ -n "$pid" ]; then
        say "状态：运行中（PID $pid，端口 $PORT）"
        if command -v curl >/dev/null 2>&1; then
            if curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${PORT}/healthz" 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
                say "健康检查：OK  http://127.0.0.1:${PORT}/healthz"
            else
                warn "健康检查：未响应 http://127.0.0.1:${PORT}/healthz"
            fi
        fi
    else
        say "状态：未运行"
    fi
}

do_console_logs() {
    local n="${1:-100}"
    if [ -f "$APP_DIR/logs/server.log" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/server.log ==="
        tail -n "$n" "$APP_DIR/logs/server.log"
    else
        info "日志文件还不存在：$APP_DIR/logs/server.log"
    fi
}

# -----------------------------------------------------------------------------
# gk_git_check（GIT仓库巡检与治理平台，FastAPI）：内置 vendor/python + vendor/wheels 离线准备依赖
# -----------------------------------------------------------------------------
GC_PY_BIN=""
GC_PID_FILE="$APP_DIR/run/gk_git_check.pid"

prepare_gitcheck() {
    mkdir -p "$APP_DIR/data" "$APP_DIR/logs" "$APP_DIR/run" 2>/dev/null || true
    GC_PID_FILE="$APP_DIR/run/gk_git_check.pid"
    local need="fastapi uvicorn jinja2 multipart itsdangerous cryptography requests"

    _gc_py_ok() {
        local p="$1"
        [ -n "$p" ] && [ -x "$p" ] || return 1
        "$p" -c 'import fastapi,uvicorn,jinja2,multipart,itsdangerous,cryptography,requests' >/dev/null 2>&1
    }

    # 1) 已有 .venv 且依赖齐全：直接使用
    if _gc_py_ok "$APP_DIR/.venv/bin/python"; then
        GC_PY_BIN="$APP_DIR/.venv/bin/python"
        return 0
    fi

    # 2) 首次启动：用包内 vendor/python 创建 .venv，并从 vendor/wheels 离线安装依赖（不联网）
    local base_py=""
    local cand
    for cand in "$APP_DIR/vendor/python/bin/python3.11" "$APP_DIR/vendor/python/bin/python3" \
                /opt/analyze_scheduler/vendor/python/bin/python3.11 /opt/analyze_scheduler/.venv/bin/python \
                "$(command -v python3.11 2>/dev/null || true)" "$(command -v python3 2>/dev/null || true)"; do
        if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' >/dev/null 2>&1; then
            base_py="$cand"; break
        fi
    done

    if [ -d "$APP_DIR/vendor/wheels" ] && [ -n "$base_py" ]; then
        if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
            info "首次运行：正在用内置 Python 运行时创建独立虚拟环境（不联网）..."
            "$base_py" -m venv "$APP_DIR/.venv" || die "创建虚拟环境失败：$base_py -m venv"
        fi
        if ! _gc_py_ok "$APP_DIR/.venv/bin/python"; then
            info "正在从离线 wheel 包安装依赖（不联网）..."
            "$APP_DIR/.venv/bin/python" -m pip install --no-index --find-links "$APP_DIR/vendor/wheels" \
                --disable-pip-version-check --no-warn-script-location -r "$APP_DIR/requirements.txt" \
                || die "离线依赖安装失败：请检查 $APP_DIR/vendor/wheels 是否完整"
        fi
        if _gc_py_ok "$APP_DIR/.venv/bin/python"; then
            GC_PY_BIN="$APP_DIR/.venv/bin/python"
            return 0
        fi
    fi

    # 3) 兜底：复用服务器上已有依赖齐全的解释器
    for cand in "$base_py" /opt/analyze_scheduler/.venv/bin/python /opt/analyze_scheduler/vendor/python/bin/python3.11; do
        if _gc_py_ok "$cand"; then
            warn "未使用独立 .venv，将复用已有 Python 解释器：$cand"
            GC_PY_BIN="$cand"
            return 0
        fi
    done
    die "缺少可用的 Python 运行环境或离线依赖（需要 Python 3.8+，以及 fastapi/uvicorn/jinja2/python-multipart/itsdangerous/cryptography/requests）。
请确认离线包内 vendor/python 与 vendor/wheels 存在；或手动在 $APP_DIR 下创建 .venv 并安装 requirements.txt。"
}

# 等待 uvicorn 类服务就绪：进程存活且（若可用）健康检查响应，返回 0 表示就绪
wait_uvicorn_ready() {
    local pid="$1" port="$2" i=0
    while [ "$i" -lt 20 ]; do
        kill -0 "$pid" 2>/dev/null || return 1
        if command -v curl >/dev/null 2>&1 && \
           curl --noproxy '*' -fsS -m 2 "http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; then
            return 0
        fi
        sleep 0.5; i=$((i + 1))
    done
    kill -0 "$pid" 2>/dev/null
}

gc_running_pid() {
    [ -f "$GC_PID_FILE" ] || return 1
    local pid
    pid="$(tr -dc '0-9' < "$GC_PID_FILE" 2>/dev/null)"
    [ -n "$pid" ] || return 1
    if pid_alive "$pid" && pid_cmd_contains "$pid" "uvicorn" && pid_cwd_is_app "$pid"; then
        echo "$pid"; return 0
    fi
    return 1
}

do_gitcheck_start() {
    local act="$1" port="$2" pid newpid ip
    prepare_gitcheck
    pid="$(gc_running_pid || true)"
    if [ -n "$pid" ]; then
        if [ "$act" = "restart" ]; then
            info "停止旧进程（PID $pid）..."
            kill "$pid" 2>/dev/null || true
            for i in $(seq 1 25); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
            sleep 0.3
            rm -f "$GC_PID_FILE"
        else
            info "gk_git_check 已在运行（PID $pid），如需重启请用: bash appctl.sh --restart"
            ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
            say "访问地址：http://${ip}:${port}/login"
            return 0
        fi
    fi
    info "启动 gk_git_check（端口 $port）..."
    (
        cd "$APP_DIR" || exit 1
        GK_GIT_PORT="$port" nohup "$GC_PY_BIN" -m uvicorn app.main:app --host 0.0.0.0 --port "$port" \
            >> "$APP_DIR/logs/web.out" 2>&1 &
        echo $! > "$GC_PID_FILE"
    )
    sleep 0.5
    newpid="$(tr -dc '0-9' < "$GC_PID_FILE" 2>/dev/null)"
    if [ -n "$newpid" ] && wait_uvicorn_ready "$newpid" "$port"; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
        say "gk_git_check 启动成功（PID $newpid）"
        say "访问地址：http://${ip}:${port}/login"
        say "默认账号信息请查看项目 README（不在脚本中保存明文密码）"
    else
        rm -f "$GC_PID_FILE"
        die "gk_git_check 启动失败，请查看日志：bash appctl.sh --logs"
    fi
}

do_gitcheck_stop() {
    local pid
    pid="$(gc_running_pid || true)"
    if [ -z "$pid" ]; then
        info "gk_git_check 未运行"
        rm -f "$GC_PID_FILE"
        return 0
    fi
    info "停止 gk_git_check（PID $pid）..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
        sleep 0.3
    fi
    rm -f "$GC_PID_FILE"
    say "已停止"
}

do_gitcheck_status() {
    GC_PID_FILE="$APP_DIR/run/gk_git_check.pid"
    local pid
    pid="$(gc_running_pid || true)"
    if [ -n "$pid" ]; then
        say "状态：运行中（PID $pid，端口 $PORT）"
        if command -v curl >/dev/null 2>&1; then
            if curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
                say "健康检查：OK  http://127.0.0.1:${PORT}/healthz"
            else
                warn "健康检查：未响应 http://127.0.0.1:${PORT}/healthz"
            fi
        fi
    else
        say "状态：未运行"
    fi
}

do_gitcheck_logs() {
    local n="${1:-100}"
    if [ -f "$APP_DIR/logs/app.log" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/app.log ==="
        tail -n "$n" "$APP_DIR/logs/app.log"
    else
        info "日志文件还不存在：$APP_DIR/logs/app.log"
    fi
    if [ -f "$APP_DIR/logs/web.out" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/web.out ==="
        tail -n "$n" "$APP_DIR/logs/web.out"
    fi
}

# -----------------------------------------------------------------------------
# gk_files（文件页面管理，FastAPI + GaussDB USTORE 全文检索）：
#   应用源码 + vendor/python + vendor/wheels（fastapi/uvicorn/python-multipart/psycopg2-binary）
#   首次启动离线创建 .venv；数据库连接全部来自环境变量或项目目录 .env（GK_FILES_DB_*）
# -----------------------------------------------------------------------------
GF_PY_BIN=""
GF_PID_FILE="$APP_DIR/run/gk_files.pid"

_gf_py_ok() {
    local p="$1"
    [ -n "$p" ] && [ -x "$p" ] || return 1
    "$p" -c 'import fastapi,uvicorn,multipart,psycopg2,pydantic' >/dev/null 2>&1
}

prepare_files() {
    mkdir -p "$APP_DIR/data" "$APP_DIR/logs" "$APP_DIR/run" 2>/dev/null || true
    GF_PID_FILE="$APP_DIR/run/gk_files.pid"
    chmod +x "$APP_DIR/scripts/init_db.py" 2>/dev/null || true

    # 1) 首次运行：没有 .env 且环境变量也没提供数据库配置时，从模板创建并提示填写
    if [ ! -f "$APP_DIR/.env" ]; then
        if [ -z "${GK_FILES_DB_HOST:-}" ] && [ -z "${GK_FILES_DB_PASSWORD:-}" ]; then
            if [ -f "$APP_DIR/.env.example" ]; then
                cp "$APP_DIR/.env.example" "$APP_DIR/.env"
                chmod 600 "$APP_DIR/.env" 2>/dev/null || true
                warn "已从 .env.example 创建 $APP_DIR/.env（尚未填写数据库连接）"
                warn "请先编辑 $APP_DIR/.env 填写 GK_FILES_DB_HOST / GK_FILES_DB_NAME / GK_FILES_DB_USER / GK_FILES_DB_PASSWORD，"
                warn "然后重新执行：bash appctl.sh --start --port $1"
                exit 2
            fi
            die "缺少 $APP_DIR/.env（或 .env.example），无法启动：请配置 GK_FILES_DB_HOST 等数据库环境变量"
        fi
    else
        chmod 600 "$APP_DIR/.env" 2>/dev/null || true
        if grep -qE '^[[:space:]]*GK_FILES_DB_PASSWORD=(change_me)?[[:space:]]*$' "$APP_DIR/.env" 2>/dev/null \
           && [ -z "${GK_FILES_DB_PASSWORD:-}" ]; then
            warn "检测到 $APP_DIR/.env 中的 GK_FILES_DB_PASSWORD 仍为模板占位值"
            warn "请编辑 $APP_DIR/.env 填写真实数据库密码后重新执行：bash appctl.sh --start --port $1"
            exit 2
        fi
    fi

    # 2) 准备 Python 环境：已有 .venv 且依赖齐全直接使用
    if _gf_py_ok "$APP_DIR/.venv/bin/python"; then
        GF_PY_BIN="$APP_DIR/.venv/bin/python"
        return 0
    fi

    local base_py="" cand
    for cand in "$APP_DIR/vendor/python/bin/python3.11" "$APP_DIR/vendor/python/bin/python3" \
                /opt/analyze_scheduler/vendor/python/bin/python3.11 /opt/analyze_scheduler/.venv/bin/python \
                "$(command -v python3.11 2>/dev/null || true)" "$(command -v python3 2>/dev/null || true)"; do
        if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' >/dev/null 2>&1; then
            base_py="$cand"; break
        fi
    done

    if [ -d "$APP_DIR/vendor/wheels" ] && [ -n "$base_py" ]; then
        if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
            info "首次运行：正在用内置 Python 运行时创建独立虚拟环境（不联网）..."
            "$base_py" -m venv "$APP_DIR/.venv" || die "创建虚拟环境失败：$base_py -m venv"
        fi
        if ! _gf_py_ok "$APP_DIR/.venv/bin/python"; then
            info "正在从离线 wheel 包安装依赖（不联网）..."
            "$APP_DIR/.venv/bin/python" -m pip install --no-index --find-links "$APP_DIR/vendor/wheels" \
                --disable-pip-version-check --no-warn-script-location -r "$APP_DIR/requirements.txt" \
                || die "离线依赖安装失败：请检查 $APP_DIR/vendor/wheels 是否完整"
        fi
        if _gf_py_ok "$APP_DIR/.venv/bin/python"; then
            GF_PY_BIN="$APP_DIR/.venv/bin/python"
            return 0
        fi
    fi

    for cand in "$base_py" /opt/analyze_scheduler/.venv/bin/python /opt/analyze_scheduler/vendor/python/bin/python3.11; do
        if _gf_py_ok "$cand"; then
            warn "未使用独立 .venv，将复用已有 Python 解释器：$cand"
            GF_PY_BIN="$cand"
            return 0
        fi
    done
    die "缺少可用的 Python 运行环境或离线依赖（需要 Python 3.8+，以及 fastapi/uvicorn/python-multipart/psycopg2-binary）。
请确认离线包内 vendor/python 与 vendor/wheels 存在；或手动在 $APP_DIR 下创建 .venv 并安装 requirements.txt。"
}

gf_running_pid() {
    [ -f "$GF_PID_FILE" ] || return 1
    local pid
    pid="$(tr -dc '0-9' < "$GF_PID_FILE" 2>/dev/null)"
    [ -n "$pid" ] || return 1
    if pid_alive "$pid" && pid_cmd_contains "$pid" "uvicorn" && pid_cwd_is_app "$pid"; then
        echo "$pid"; return 0
    fi
    return 1
}

do_files_start() {
    local act="$1" port="$2" pid newpid ip
    prepare_files "$port"
    pid="$(gf_running_pid || true)"
    if [ -n "$pid" ]; then
        if [ "$act" = "restart" ]; then
            info "停止旧进程（PID $pid）..."
            kill "$pid" 2>/dev/null || true
            for i in $(seq 1 25); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
            sleep 0.3
            rm -f "$GF_PID_FILE"
        else
            info "gk_files 已在运行（PID $pid），如需重启请用: bash appctl.sh --restart"
            ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
            say "访问地址：http://${ip}:${port}/"
            return 0
        fi
    fi
    info "启动 gk_files（端口 $port）..."
    (
        cd "$APP_DIR" || exit 1
        GK_FILES_HOST="0.0.0.0" GK_FILES_PORT="$port" nohup "$GF_PY_BIN" -m uvicorn app.main:app --host 0.0.0.0 --port "$port" \
            >> "$APP_DIR/logs/web.out" 2>&1 &
        echo $! > "$GF_PID_FILE"
    )
    sleep 0.5
    newpid="$(tr -dc '0-9' < "$GF_PID_FILE" 2>/dev/null)"
    if [ -n "$newpid" ] && wait_uvicorn_ready "$newpid" "$port"; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
        say "gk_files 启动成功（PID $newpid）"
        say "访问地址：http://${ip}:${port}/"
        if command -v curl >/dev/null 2>&1; then
            local hz
            hz="$(curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${port}/healthz" 2>/dev/null || true)"
            [ -n "$hz" ] && say "健康检查：$hz"
        fi
    else
        rm -f "$GF_PID_FILE"
        die "gk_files 启动失败，请查看日志：bash appctl.sh --logs"
    fi
}

do_files_stop() {
    local pid
    pid="$(gf_running_pid || true)"
    if [ -z "$pid" ]; then
        info "gk_files 未运行"
        rm -f "$GF_PID_FILE"
        return 0
    fi
    info "停止 gk_files（PID $pid）..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
        sleep 0.3
    fi
    rm -f "$GF_PID_FILE"
    say "已停止"
}

do_files_status() {
    GF_PID_FILE="$APP_DIR/run/gk_files.pid"
    local pid
    pid="$(gf_running_pid || true)"
    if [ -n "$pid" ]; then
        say "状态：运行中（PID $pid，端口 $PORT）"
        if command -v curl >/dev/null 2>&1; then
            local hz
            hz="$(curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${PORT}/healthz" 2>/dev/null || true)"
            if [ -n "$hz" ]; then
                say "健康检查：$hz"
            else
                warn "健康检查：未响应 http://127.0.0.1:${PORT}/healthz"
            fi
        fi
    else
        say "状态：未运行"
    fi
}

do_files_logs() {
    local n="${1:-100}"
    if [ -f "$APP_DIR/logs/web.out" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/web.out ==="
        tail -n "$n" "$APP_DIR/logs/web.out"
    else
        info "日志文件还不存在：$APP_DIR/logs/web.out"
    fi
    if [ -f "$APP_DIR/logs/app.log" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/app.log ==="
        tail -n "$n" "$APP_DIR/logs/app.log"
    fi
}

# -----------------------------------------------------------------------------
# gk_tools（工具平台，FastAPI + GaussDB）：
#   应用源码 + vendor/python + vendor/wheels（fastapi/uvicorn/python-multipart/psycopg2-binary/
#   openpyxl/pypinyin/pymysql）首次启动离线创建 .venv；数据库连接来自环境变量或项目目录 .env（GK_TOOLS_DB_*）
# -----------------------------------------------------------------------------
GT_PY_BIN=""
GT_PID_FILE="$APP_DIR/run/gk_tools.pid"

_gt_py_ok() {
    local p="$1"
    [ -n "$p" ] && [ -x "$p" ] || return 1
    "$p" -c 'import fastapi,uvicorn,multipart,psycopg2,pydantic,openpyxl,pypinyin,pymysql' >/dev/null 2>&1
}

prepare_tools() {
    mkdir -p "$APP_DIR/data" "$APP_DIR/logs" "$APP_DIR/run" 2>/dev/null || true
    GT_PID_FILE="$APP_DIR/run/gk_tools.pid"
    chmod +x "$APP_DIR/scripts/init_db.py" 2>/dev/null || true

    # 1) 首次运行：没有 .env 且环境变量也没提供数据库配置时，从模板创建并提示填写
    if [ ! -f "$APP_DIR/.env" ]; then
        if [ -z "${GK_TOOLS_DB_HOST:-}" ] && [ -z "${GK_TOOLS_DB_PASSWORD:-}" ]; then
            if [ -f "$APP_DIR/.env.example" ]; then
                cp "$APP_DIR/.env.example" "$APP_DIR/.env"
                chmod 600 "$APP_DIR/.env" 2>/dev/null || true
                warn "已从 .env.example 创建 $APP_DIR/.env（尚未填写数据库连接）"
                warn "请先编辑 $APP_DIR/.env 填写 GK_TOOLS_DB_HOST / GK_TOOLS_DB_NAME / GK_TOOLS_DB_USER / GK_TOOLS_DB_PASSWORD，"
                warn "然后重新执行：bash appctl.sh --start --port $1"
                exit 2
            fi
            die "缺少 $APP_DIR/.env（或 .env.example），无法启动：请配置 GK_TOOLS_DB_HOST 等数据库环境变量"
        fi
    else
        chmod 600 "$APP_DIR/.env" 2>/dev/null || true
        if grep -qE '^[[:space:]]*GK_TOOLS_DB_PASSWORD=(change_me)?[[:space:]]*$' "$APP_DIR/.env" 2>/dev/null \
           && [ -z "${GK_TOOLS_DB_PASSWORD:-}" ]; then
            warn "检测到 $APP_DIR/.env 中的 GK_TOOLS_DB_PASSWORD 仍为模板占位值"
            warn "请编辑 $APP_DIR/.env 填写真实数据库密码后重新执行：bash appctl.sh --start --port $1"
            exit 2
        fi
    fi

    # 2) 准备 Python 环境：已有 .venv 且依赖齐全直接使用
    if _gt_py_ok "$APP_DIR/.venv/bin/python"; then
        GT_PY_BIN="$APP_DIR/.venv/bin/python"
        return 0
    fi

    local base_py="" cand
    for cand in "$APP_DIR/vendor/python/bin/python3.11" "$APP_DIR/vendor/python/bin/python3" \
                /opt/analyze_scheduler/vendor/python/bin/python3.11 /opt/analyze_scheduler/.venv/bin/python \
                "$(command -v python3.11 2>/dev/null || true)" "$(command -v python3 2>/dev/null || true)"; do
        if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' >/dev/null 2>&1; then
            base_py="$cand"; break
        fi
    done

    if [ -d "$APP_DIR/vendor/wheels" ] && [ -n "$base_py" ]; then
        if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
            info "首次运行：正在用内置 Python 运行时创建独立虚拟环境（不联网）..."
            "$base_py" -m venv "$APP_DIR/.venv" || die "创建虚拟环境失败：$base_py -m venv"
        fi
        if ! _gt_py_ok "$APP_DIR/.venv/bin/python"; then
            info "正在从离线 wheel 包安装依赖（不联网）..."
            "$APP_DIR/.venv/bin/python" -m pip install --no-index --find-links "$APP_DIR/vendor/wheels" \
                --disable-pip-version-check --no-warn-script-location -r "$APP_DIR/requirements.txt" \
                || die "离线依赖安装失败：请检查 $APP_DIR/vendor/wheels 是否完整（需要 openpyxl / pypinyin 等）"
        fi
        if _gt_py_ok "$APP_DIR/.venv/bin/python"; then
            GT_PY_BIN="$APP_DIR/.venv/bin/python"
            return 0
        fi
    fi

    for cand in "$base_py" /opt/gk_files/.venv/bin/python /opt/analyze_scheduler/.venv/bin/python /opt/analyze_scheduler/vendor/python/bin/python3.11; do
        if _gt_py_ok "$cand"; then
            warn "未使用独立 .venv，将复用已有 Python 解释器：$cand"
            GT_PY_BIN="$cand"
            return 0
        fi
    done
    die "缺少可用的 Python 运行环境或离线依赖（需要 Python 3.8+，以及 fastapi/uvicorn/python-multipart/psycopg2-binary/openpyxl/pypinyin）。
请确认离线包内 vendor/python 与 vendor/wheels 存在；或手动在 $APP_DIR 下创建 .venv 并安装 requirements.txt。"
}

gt_running_pid() {
    [ -f "$GT_PID_FILE" ] || return 1
    local pid
    pid="$(tr -dc '0-9' < "$GT_PID_FILE" 2>/dev/null)"
    [ -n "$pid" ] || return 1
    if pid_alive "$pid" && pid_cmd_contains "$pid" "uvicorn" && pid_cwd_is_app "$pid"; then
        echo "$pid"; return 0
    fi
    return 1
}

do_tools_start() {
    local act="$1" port="$2" pid newpid ip
    prepare_tools "$port"
    pid="$(gt_running_pid || true)"
    if [ -n "$pid" ]; then
        if [ "$act" = "restart" ]; then
            info "停止旧进程（PID $pid）..."
            kill "$pid" 2>/dev/null || true
            for i in $(seq 1 25); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
            sleep 0.3
            rm -f "$GT_PID_FILE"
        else
            info "gk_tools 已在运行（PID $pid），如需重启请用: bash appctl.sh --restart"
            ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
            say "访问地址：http://${ip}:${port}/login"
            return 0
        fi
    fi
    info "启动 gk_tools（端口 $port）..."
    (
        cd "$APP_DIR" || exit 1
        GK_TOOLS_HOST="0.0.0.0" GK_TOOLS_PORT="$port" nohup "$GT_PY_BIN" -m uvicorn app.main:app --host 0.0.0.0 --port "$port" \
            >> "$APP_DIR/logs/web.out" 2>&1 &
        echo $! > "$GT_PID_FILE"
    )
    sleep 0.5
    newpid="$(tr -dc '0-9' < "$GT_PID_FILE" 2>/dev/null)"
    if [ -n "$newpid" ] && wait_uvicorn_ready "$newpid" "$port"; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
        say "gk_tools 启动成功（PID $newpid）"
        say "访问地址：http://${ip}:${port}/login"
        say "默认账号信息请查看项目 README（不在脚本中保存明文密码）"
        if command -v curl >/dev/null 2>&1; then
            local hz
            hz="$(curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${port}/healthz" 2>/dev/null || true)"
            [ -n "$hz" ] && say "健康检查：$hz"
        fi
    else
        rm -f "$GT_PID_FILE"
        die "gk_tools 启动失败，请查看日志：bash appctl.sh --logs"
    fi
}

do_tools_stop() {
    local pid
    pid="$(gt_running_pid || true)"
    if [ -z "$pid" ]; then
        info "gk_tools 未运行"
        rm -f "$GT_PID_FILE"
        return 0
    fi
    info "停止 gk_tools（PID $pid）..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
        sleep 0.3
    fi
    rm -f "$GT_PID_FILE"
    say "已停止"
}

do_tools_status() {
    GT_PID_FILE="$APP_DIR/run/gk_tools.pid"
    local pid
    pid="$(gt_running_pid || true)"
    if [ -n "$pid" ]; then
        say "状态：运行中（PID $pid，端口 $PORT）"
        if command -v curl >/dev/null 2>&1; then
            local hz
            hz="$(curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${PORT}/healthz" 2>/dev/null || true)"
            if [ -n "$hz" ]; then
                say "健康检查：$hz"
            else
                warn "健康检查：未响应 http://127.0.0.1:${PORT}/healthz"
            fi
        fi
    else
        say "状态：未运行"
    fi
}

do_tools_logs() {
    local n="${1:-100}"
    if [ -f "$APP_DIR/logs/web.out" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/web.out ==="
        tail -n "$n" "$APP_DIR/logs/web.out"
    else
        info "日志文件还不存在：$APP_DIR/logs/web.out"
    fi
    if [ -f "$APP_DIR/logs/app.log" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/app.log ==="
        tail -n "$n" "$APP_DIR/logs/app.log"
    fi
}

# -----------------------------------------------------------------------------
# gauss_check（原 04.巡检，仓库 simsundb/checksql；GaussDB 数据库巡检 Web 版，Java）：统一 appctl 管理
#   目录 /opt/gauss_check；启动脚本 start_web.sh（优先 javac 编译，无 javac 用 .build/ 预编译 class）
#   端口持久化 run/port，PID run/gauss_check.pid，日志 logs/web.log
#   兼容旧版遗留的 web.pid / web.log（首次接管时会自动识别旧进程）
# -----------------------------------------------------------------------------
GS_PID_FILE="$APP_DIR/run/gauss_check.pid"

gs_running_pid() {
    local pidf pid
    for pidf in "$GS_PID_FILE" "$APP_DIR/web.pid"; do
        [ -f "$pidf" ] || continue
        pid="$(tr -dc '0-9' < "$pidf" 2>/dev/null)"
        [ -n "$pid" ] || continue
        if pid_alive "$pid" && pid_cmd_contains "$pid" "GaussCheckWeb" && pid_cwd_is_app "$pid"; then
            echo "$pid"
            return 0
        fi
    done
    return 1
}

prepare_gauss_check() {
    mkdir -p "$APP_DIR/run" "$APP_DIR/logs" "$APP_DIR/data" 2>/dev/null || true
    GS_PID_FILE="$APP_DIR/run/gauss_check.pid"
    chmod +x "$APP_DIR/start_web.sh" 2>/dev/null || true
    if ! command -v java >/dev/null 2>&1; then
        die "未找到 java 命令（需要 JDK/JRE 8+），请先安装并配置 PATH"
    fi
    if [ ! -f "$APP_DIR/web/index.html" ]; then
        die "缺少 $APP_DIR/web/index.html，离线包或目录不完整"
    fi
    if [ ! -f "$APP_DIR/.build/GaussCheckWeb.class" ] && ! command -v javac >/dev/null 2>&1; then
        die "既无 .build/GaussCheckWeb.class 预编译 class，也没有 javac 可用于编译，无法启动"
    fi
}

do_gauss_start() {
    local act="$1" port="$2" pid newpid ip i health=0
    prepare_gauss_check
    pid="$(gs_running_pid || true)"
    if [ -n "$pid" ]; then
        if [ "$act" = "restart" ]; then
            info "停止旧进程（PID $pid）..."
            kill "$pid" 2>/dev/null || true
            for i in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
            sleep 0.3
            rm -f "$GS_PID_FILE" "$APP_DIR/web.pid"
        else
            info "gauss_check 已在运行（PID $pid），如需重启请用: bash appctl.sh --restart"
            ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
            say "访问地址：http://${ip}:${port}/"
            return 0
        fi
    fi
    info "启动 gauss_check（端口 $port）..."
    (
        cd "$APP_DIR" || exit 1
        nohup bash "$APP_DIR/start_web.sh" "$port" >> "$APP_DIR/logs/web.log" 2>&1 < /dev/null &
        echo $! > "$GS_PID_FILE"
    )
    sleep 0.5
    newpid="$(tr -dc '0-9' < "$GS_PID_FILE" 2>/dev/null)"
    # 首次启动可能触发 javac 编译，最多等待 20 秒
    for i in $(seq 1 40); do
        kill -0 "$newpid" 2>/dev/null || break
        if command -v curl >/dev/null 2>&1 && \
           (curl --noproxy '*' -fsS -m 2 "http://127.0.0.1:${port}/healthz" 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"' || \
            curl --noproxy '*' -fsS -m 2 -o /dev/null "http://127.0.0.1:${port}/" 2>/dev/null); then
            health=1
            break
        fi
        sleep 0.5
    done
    if [ -n "$newpid" ] && kill -0 "$newpid" 2>/dev/null; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ip="${ip:-$(hostname -i 2>/dev/null | awk '{print $1}')}"; ip="${ip:-<服务器IP>}"
        say "gauss_check 启动成功（PID $newpid）"
        say "访问地址：http://${ip}:${port}/"
        [ "$health" -eq 1 ] && say "健康检查：OK  http://127.0.0.1:${port}/healthz" || warn "已启动但健康检查暂未响应，请查看日志：bash appctl.sh --logs"
    else
        rm -f "$GS_PID_FILE"
        die "gauss_check 启动失败，请查看日志：bash appctl.sh --logs"
    fi
}

do_gauss_stop() {
    local pid
    pid="$(gs_running_pid || true)"
    if [ -z "$pid" ]; then
        info "gauss_check 未运行"
        rm -f "$GS_PID_FILE" "$APP_DIR/web.pid"
        return 0
    fi
    info "停止 gauss_check（PID $pid）..."
    kill "$pid" 2>/dev/null || true
    for i in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
        sleep 0.3
    fi
    rm -f "$GS_PID_FILE" "$APP_DIR/web.pid"
    say "gauss_check 已停止"
}

do_gauss_status() {
    local pid
    pid="$(gs_running_pid || true)"
    if [ -n "$pid" ]; then
        say "状态：运行中（PID $pid，端口 $PORT）"
        if command -v curl >/dev/null 2>&1; then
            if curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${PORT}/healthz" 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
                say "健康检查：OK  http://127.0.0.1:${PORT}/healthz"
            else
                warn "健康检查：未响应 http://127.0.0.1:${PORT}/healthz"
            fi
        fi
    else
        say "状态：未运行"
    fi
}

do_gauss_logs() {
    local n="${1:-100}"
    if [ -f "$APP_DIR/logs/web.log" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/logs/web.log ==="
        tail -n "$n" "$APP_DIR/logs/web.log"
    elif [ -f "$APP_DIR/web.log" ]; then
        say "=== 最近 $n 行日志：$APP_DIR/web.log（旧版日志） ==="
        tail -n "$n" "$APP_DIR/web.log"
    else
        info "日志文件还不存在：$APP_DIR/logs/web.log"
    fi
}

# -----------------------------------------------------------------------------
# 执行操作
# -----------------------------------------------------------------------------
do_start_or_restart() {
    local act="$1"
    local port="$2"
    case "$KIND" in
        db_diff)
            prepare_db_diff
            bash "$APP_DIR/db_diff_ctl.sh" "$act"
            ;;
        analyze_scheduler)
            prepare_analyze
            bash "$APP_DIR/deploy/analyze_bgctl.sh" "$act" --port "$port"
            ;;
        db_monitor_dsh)
            prepare_monitor "$port"
            bash "$APP_DIR/monitorctl.sh" "$act" "$port"
            ;;
        gk_url)
            do_url_start "$act" "$port"
            ;;
        gk_git_check)
            do_gitcheck_start "$act" "$port"
            ;;
        gk_files)
            do_files_start "$act" "$port"
            ;;
        gk_tools)
            do_tools_start "$act" "$port"
            ;;
        release_console)
            do_console_start "$act" "$port"
            ;;
        gauss_check)
            do_gauss_start "$act" "$port"
            ;;
    esac
}

do_stop() {
    case "$KIND" in
        db_diff)           bash "$APP_DIR/db_diff_ctl.sh" stop ;;
        analyze_scheduler) bash "$APP_DIR/deploy/analyze_bgctl.sh" stop ;;
        db_monitor_dsh)    bash "$APP_DIR/monitorctl.sh" stop ;;
        gk_url)            do_url_stop ;;
        gk_git_check)      do_gitcheck_stop ;;
        gk_files)          do_files_stop ;;
        gk_tools)          do_tools_stop ;;
        release_console)   do_console_stop ;;
        gauss_check)       do_gauss_stop ;;
    esac
}

do_status() {
    case "$KIND" in
        db_diff)           bash "$APP_DIR/db_diff_ctl.sh" status ;;
        analyze_scheduler) bash "$APP_DIR/deploy/analyze_bgctl.sh" status ;;
        db_monitor_dsh)    bash "$APP_DIR/monitorctl.sh" status ;;
        gk_url)            do_url_status ;;
        gk_git_check)      do_gitcheck_status ;;
        gk_files)          do_files_status ;;
        gk_tools)          do_tools_status ;;
        release_console)   do_console_status ;;
        gauss_check)       do_gauss_status ;;
    esac
}

do_logs() {
    local n="${1:-100}"
    case "$n" in
        ''|*[!0-9]*) die "日志行数必须是数字：$n" ;;
    esac
    case "$KIND" in
        db_diff)
            if [ -f "$APP_DIR/data/app.log" ]; then
                say "=== 最近 $n 行日志：$APP_DIR/data/app.log ==="
                tail -n "$n" "$APP_DIR/data/app.log"
            else
                info "日志文件还不存在：$APP_DIR/data/app.log"
            fi
            ;;
        analyze_scheduler)
            for f in "$APP_DIR/logs/web.out" "$APP_DIR/logs/scheduler.out"; do
                say "=== 最近 $n 行日志：$f ==="
                if [ -f "$f" ]; then
                    tail -n "$n" "$f"
                else
                    say "[文件不存在]"
                fi
            done
            ;;
        db_monitor_dsh)
            if [ -f "$APP_DIR/monitor.log" ]; then
                say "=== 最近 $n 行日志：$APP_DIR/monitor.log ==="
                tail -n "$n" "$APP_DIR/monitor.log"
            else
                info "日志文件还不存在：$APP_DIR/monitor.log"
            fi
            ;;
        gk_url)
            do_url_logs "$n"
            ;;
        gk_git_check)
            do_gitcheck_logs "$n"
            ;;
        gk_files)
            do_files_logs "$n"
            ;;
        gk_tools)
            do_tools_logs "$n"
            ;;
        release_console)
            do_console_logs "$n"
            ;;
        gauss_check)
            do_gauss_logs "$n"
            ;;
    esac
}


# 统一判断某项目的服务是否正在运行（供 --start --port N 时自动切换为重启）
service_running() {
    case "$KIND" in
        db_diff)
            local pid=""
            [ -f "$APP_DIR/data/service.pid" ] && pid="$(tr -dc '0-9' < "$APP_DIR/data/service.pid" 2>/dev/null)"
            pid_alive "$pid" && pid_cmd_contains "$pid" "app.py"
            ;;
        analyze_scheduler)
            local pid="" f
            for f in "$APP_DIR/run/web.pid" "$APP_DIR/run/scheduler.pid"; do
                [ -f "$f" ] || continue
                pid="$(tr -dc '0-9' < "$f" 2>/dev/null)"
                if pid_alive "$pid"; then return 0; fi
            done
            return 1
            ;;
        db_monitor_dsh)
            local pid=""
            [ -f "$APP_DIR/monitor.pid" ] && pid="$(tr -dc '0-9' < "$APP_DIR/monitor.pid" 2>/dev/null)"
            pid_alive "$pid" && pid_cwd_is_app "$pid"
            ;;
        gk_url)           [ -n "$(url_running_pid || true)" ] ;;
        gk_git_check)     [ -n "$(gc_running_pid || true)" ] ;;
        gk_files)         [ -n "$(gf_running_pid || true)" ] ;;
        gk_tools)         [ -n "$(gt_running_pid || true)" ] ;;
        release_console)  [ -n "$(console_running_pid || true)" ] ;;
        gauss_check)      [ -n "$(gs_running_pid || true)" ] ;;
        *)                return 1 ;;
    esac
}

detect_project
check_package_arch
PORT="$(resolve_port)"

# 只有 start/restart（或单独 --port）才持久化新端口
if [ "$PORT_GIVEN" -eq 1 ]; then
    if [ "$ACTION" = "start" ] || [ "$ACTION" = "restart" ]; then
        # 服务已在运行时 `--start --port N` 按重启处理，避免「端口已改但旧进程仍在旧端口」
        if [ "$ACTION" = "start" ] && service_running; then
            info "服务正在运行，--start --port 将按重启处理"
            ACTION="restart"
        fi
        save_port "$PORT_ARG"
        PORT="$PORT_ARG"
        info "已指定并保存端口：$PORT"
    else
        warn "--port 仅对 --start / --restart 生效；当前 --$ACTION 将沿用已保存端口 $PORT"
    fi
fi

info "项目：$KIND  目录：$APP_DIR  端口：$PORT"
case "$ACTION" in
    start)   do_start_or_restart start "$PORT" ;;
    restart) do_start_or_restart restart "$PORT" ;;
    stop)    do_stop ;;
    status)  do_status ;;
    logs)    do_logs "$LINES" ;;
    *)       die "未知操作：$ACTION" ;;
esac
exit $?
