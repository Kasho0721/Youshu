"""D11-A3 部署配置守护测试（不联网、不执行 ssh / 实际部署）。

覆盖：
1. 仓库内 tracked 文件不得出现 127.0.0.1 / 0.0.0.0 之外的 IPv4（防止把真实服务器 IP 写进仓库）；
2. nginx 配置的关键指令（SSE 代理、上传大小、SPA fallback、端口占位、静态目录）；
3. systemd unit 的关键行（用户、环境文件、DB/uploads 路径、uvicorn 启动参数、内存与沙箱限制）；
4. deploy/*.sh 的 bash -n 语法、可执行位、deploy.env 定位与必填变量校验；
5. shellcheck 可用时要求 exit 0（未安装则跳过）；
6. 关键部署文件齐全。

设计原则：断言语义而不是固定整行字符串，容忍等号两侧空格、引号、变量拼接与
`source "$SCRIPT_DIR/deploy.env"` 这类路径写法差异。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy"

#: 唯一允许出现在仓库里的 IPv4 地址（本机回环 + 未指定地址；0.0.0.0/0 掩码同属允许）
ALLOWED_IPS = frozenset({"127.0.0.1", "0.0.0.0"})
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

#: 超过该大小或有 NUL 字节的文件视为二进制/超大文件，跳过 IP 扫描
MAX_SCAN_BYTES = 2 * 1024 * 1024

#: 必须在 deploy/ 下存在且可执行的脚本
REQUIRED_SCRIPTS = ("bootstrap.sh", "release.sh", "rollback.sh", "backup.sh", "upload.sh")
#: 需要 source deploy.env 的脚本（backup.sh 只用固定路径，不依赖 deploy.env）
SOURCE_ENV_SCRIPTS = ("bootstrap.sh", "release.sh", "rollback.sh", "upload.sh")
#: 每个脚本至少要校验的变量（upload 与 release/rollback 一致；bootstrap 不需要 SSH 用户）
SCRIPT_REQUIRED_KEYS = {
    "bootstrap.sh": ("DEPLOY_HOST", "DEPLOY_USER", "WEB_PORT"),
    "release.sh": ("DEPLOY_HOST", "DEPLOY_SSH_USER", "DEPLOY_USER", "WEB_PORT"),
    "rollback.sh": ("DEPLOY_HOST", "DEPLOY_SSH_USER", "DEPLOY_USER", "WEB_PORT"),
    "upload.sh": ("DEPLOY_HOST", "DEPLOY_SSH_USER", "DEPLOY_USER", "WEB_PORT"),
}

#: deploy/env 模板中必须出现的变量
DEPLOY_ENV_KEYS = ("DEPLOY_HOST", "DEPLOY_USER", "WEB_PORT")
DEPLOY_ENV_EXAMPLE_KEYS = (
    "DEPLOY_HOST",
    "DEPLOY_SSH_USER",
    "DEPLOY_USER",
    "WEB_PORT",
    "LEGACY_NGINX_CONF",
)
SSH_SCRIPTS = ("release.sh", "rollback.sh")
SYSTEMD_SERVICE_UNITS = (
    "systemd/xiaoqi.service",
    "systemd/xiaoqi-backup.service",
    "systemd/xiaoqi-review.service",
)
#: 不允许作为 systemd 服务用户硬编码出现的旧用户名（应由 __DEPLOY_USER__ 占位符替换）
LEGACY_SERVICE_USERNAMES = ("xiaoqi", "curly-potato")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _tracked_files() -> list[str]:
    """git ls-files 列出仓库 tracked 文件（相对仓库根目录）。"""
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        "无法执行 git ls-files，IP 扫描测试需要 git 仓库："
        + result.stderr.decode("utf-8", "replace")
    )
    return [name for name in result.stdout.decode("utf-8").split("\0") if name]


def _read_text(relative_path: str) -> str | None:
    """读取 tracked 文件的文本内容；二进制/超大文件返回 None（跳过）。"""
    path = REPO_ROOT / relative_path
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
        if size > MAX_SCAN_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\0" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _deploy_file(relative: str) -> Path:
    path = DEPLOY_DIR / relative
    assert path.is_file(), f"缺少部署文件：{path.relative_to(REPO_ROOT)}"
    return path


def _deploy_text(relative: str) -> str:
    return _deploy_file(relative).read_text(encoding="utf-8")


def _has_assignment(text: str, key: str, value_pattern: str) -> bool:
    """匹配 systemd/nginx 风格的 `Key=value`（容忍空格与引号）。"""
    pattern = (
        r"(?m)^\s*"
        + re.escape(key)
        + r"\s*=\s*[\"']?"
        + value_pattern
        + r"[\"']?\s*$"
    )
    return re.search(pattern, text) is not None


def _has_var_guard(script: str, var: str) -> bool:
    """脚本是否对空变量做了「报错并非零退出」的校验。

    支持两种常见写法：
    - `${VAR:?错误信息}`（参数展开直接退出）；
    - `if [[ -z "$VAR" ]]; then echo ...; exit 1; fi` / die / fail 等显式判断。
    """
    if re.search(r"\$\{" + re.escape(var) + r":\?", script):
        return True

    # 常见写法：[ -n "$VAR" ] || fail / [ -z "$VAR" ] && exit 1
    inline_guard = re.compile(
        r"\[\[?\s+-[zn]\s+[\"']?\$\{?"
        + re.escape(var)
        + r"\}?[\"']?\s*\]\]?\s*(?:\|\||&&)\s*"
        r"(?:fail\b|die\b|exit\s+[1-9]|return\s+[1-9])"
    )
    if inline_guard.search(script):
        return True

    lines = script.splitlines()
    for index, line in enumerate(lines):
        if not re.search(r"\b" + re.escape(var) + r"\b", line):
            continue
        # -z "$VAR" / -z "${VAR}" / ! -n "$VAR"
        if re.search(r"-z\s+[\"']?\$\{?" + re.escape(var) + r"\}?[\"']?", line):
            window = "\n".join(lines[index : index + 3])
            if re.search(r"\b(exit\s+[1-9]|return\s+[1-9]|die\b|fail\b)", window):
                return True
    return False


# ---------------------------------------------------------------------------
# 1) 仓库内 IPv4 扫描
# ---------------------------------------------------------------------------


def test_tracked_files_have_no_public_ipv4() -> None:
    """仓库 tracked 文件不得出现 127.0.0.1 / 0.0.0.0 之外的 IPv4 地址。"""
    files = _tracked_files()
    assert len(files) > 50, f"git ls-files 结果异常（仅 {len(files)} 个文件）"

    violations: list[str] = []
    scanned = 0
    for relative_path in files:
        text = _read_text(relative_path)
        if text is None:
            continue
        scanned += 1
        for line_number, line in enumerate(text.splitlines(), start=1):
            for match in IPV4_RE.finditer(line):
                address = match.group(0)
                if address in ALLOWED_IPS:
                    continue
                violations.append(f"{relative_path}:{line_number}: {address}")

    assert scanned > 50, f"实际只扫描了 {scanned} 个文本文件，扫描逻辑可能有误"
    assert not violations, (
        "仓库 tracked 文件中出现非回环 IPv4 地址（真实服务器 IP 只能放在未跟踪的 "
        "deploy/deploy.env）：\n" + "\n".join(violations[:50])
    )


# ---------------------------------------------------------------------------
# 2) nginx 配置
# ---------------------------------------------------------------------------


def test_nginx_config_has_critical_settings() -> None:
    text = _deploy_text("nginx/xiaoqi.conf")
    lower = text.lower()

    assert re.search(r"\bproxy_buffering\s+off\s*;", lower), "nginx 缺少 proxy_buffering off（SSE 必须关闭缓冲）"
    assert re.search(r"\bproxy_read_timeout\s+300s\s*;", lower), "nginx 缺少 proxy_read_timeout 300s"
    assert re.search(r"\bclient_max_body_size\s+12m\s*;", lower), "nginx 缺少 client_max_body_size 12m"
    assert re.search(
        r"\btry_files\s+\$uri\s+\$uri/\s+/index\.html\s*;", lower
    ), "nginx 缺少 SPA fallback：try_files $uri $uri/ /index.html;"

    # 静态根目录
    assert "/srv/xiaoqi/app/frontend/dist" in lower, "nginx root 未指向 /srv/xiaoqi/app/frontend/dist"

    # /api/ 反向代理到本机 uvicorn
    assert re.search(r"location\s+(?:\^~\s+|=\s+|~\s+)?/api/", lower), "nginx 缺少 /api/ location"
    assert re.search(
        r"proxy_pass\s+http://127\.0\.0\.1:8000\s*;", lower
    ), "nginx /api/ 未代理到 http://127.0.0.1:8000"

    # 端口必须来自安装时替换的占位符/变量，不能把 WEB_PORT 数字写死
    # （用原始大小写文本检查占位符，nginx 模板里是 __WEB_PORT__）
    placeholder = re.compile(
        r"__WEB_PORT__|\$\{WEB_PORT\}|%WEB_PORT%|\{\{\s*WEB_PORT\s*\}\}|WEB_PORT",
        re.IGNORECASE,
    )
    listen_lines = [
        line
        for line in text.splitlines()
        if re.search(r"\blisten\b", line) and not line.strip().startswith("#")
    ]
    assert listen_lines, "nginx 配置缺少 listen 指令"
    for line in listen_lines:
        assert placeholder.search(line), (
            "nginx listen 未使用 WEB_PORT 占位符/变量（端口应在安装时替换，不能硬编码）：" + line.strip()
        )


def test_site_nginx_config_serves_only_site_dir_and_redirects_go() -> None:
    text = _deploy_text("nginx/xiaoqi-site.conf")
    lower = text.lower()

    assert re.search(r"(?m)^\s*root\s+/srv/xiaoqi/app/site\s*;", lower), (
        "官网 nginx root 必须只指向 /srv/xiaoqi/app/site"
    )
    assert "frontend/dist" not in lower and "proxy_pass" not in lower, (
        "官网站点不能服务 App 构建产物或代理后端"
    )
    listen_lines = [
        line
        for line in text.splitlines()
        if re.search(r"\blisten\b", line) and not line.strip().startswith("#")
    ]
    assert listen_lines and all("__SITE_PORT__" in line for line in listen_lines), (
        "官网 listen 必须使用 __SITE_PORT__ 占位符"
    )
    assert re.search(r"return\s+302\s+http://\$host:__WEB_PORT__\$1\s*;", text), (
        "官网 /go/ 必须 302 到同主机的 __WEB_PORT__"
    )


def test_bootstrap_installs_site_conf_only_when_site_port_set() -> None:
    script = _deploy_text("bootstrap.sh")
    assert 'if [ -n "$SITE_PORT" ]' in script, "bootstrap 需要在 SITE_PORT 非空时才安装官网"
    assert "/etc/nginx/conf.d/xiaoqi-site.conf" in script, "bootstrap 未安装官网 nginx 配置"
    assert "SITE_PORT 不能与 WEB_PORT" in script, "bootstrap 需要拒绝与 WEB_PORT 相同的 SITE_PORT"


def test_site_page_links_to_app_only_through_go() -> None:
    page = (REPO_ROOT / "site" / "index.html").read_text(encoding="utf-8")
    assert 'href="/go/"' in page, "官网的试用按钮应链接到 /go/"
    assert not re.search(r'href="https?://', page), "官网不能写死外部/服务器地址"
    for match in IPV4_RE.finditer(page):
        assert match.group(0) in ALLOWED_IPS, "官网出现非回环 IPv4：" + match.group(0)


# ---------------------------------------------------------------------------
# 3) systemd unit
# ---------------------------------------------------------------------------


def test_systemd_unit_has_critical_settings() -> None:
    text = _deploy_text("systemd/xiaoqi.service")

    assert _has_assignment(
        text, "User", r"__DEPLOY_USER__"
    ), "systemd User 必须是 __DEPLOY_USER__ 占位符（不能写死用户名）"
    assert _has_assignment(
        text, "Group", r"__DEPLOY_USER__"
    ), "systemd Group 必须是 __DEPLOY_USER__ 占位符（不能写死用户名）"
    assert _has_assignment(
        text, "EnvironmentFile", r"/srv/xiaoqi/config/xiaoqi\.env"
    ), "systemd EnvironmentFile 必须指向 /srv/xiaoqi/config/xiaoqi.env"
    assert "app/backend/.env" not in text, "systemd 不应再读取 app 目录内的 .env"
    assert re.search(
        r"DB_URL=sqlite:////srv/xiaoqi/data/app\.db", text
    ), "systemd 缺少 DB_URL=sqlite:////srv/xiaoqi/data/app.db"
    assert re.search(
        r"UPLOADS_DIR=/srv/xiaoqi/data/uploads", text
    ), "systemd 缺少 UPLOADS_DIR=/srv/xiaoqi/data/uploads"

    assert "/srv/xiaoqi/venv/bin/uvicorn" in text, "systemd ExecStart 未使用 /srv/xiaoqi/venv/bin/uvicorn"
    assert re.search(r"--host\s+127\.0\.0\.1\b", text), "uvicorn 未监听 --host 127.0.0.1（只能由 nginx 反代）"
    assert re.search(r"--workers\s+1\b", text), "uvicorn 必须 --workers 1（1.8GB 内存约束）"

    assert re.search(
        r"(?m)^\s*MemoryMax\s*=\s*(?:1G|1024M)\s*$", text
    ), "systemd 缺少 MemoryMax=1G"
    assert re.search(
        r"(?m)^\s*ProtectSystem\s*=\s*strict\s*$", text
    ), "systemd 缺少 ProtectSystem=strict"
    assert re.search(
        r"(?m)^\s*ReadWritePaths\s*=.*?/srv/xiaoqi/data", text
    ), "systemd ReadWritePaths 未包含 /srv/xiaoqi/data"


def test_review_service_and_timer_follow_backup_pattern() -> None:
    """D32-4：夜间复核 service/timer 与备份同款用户/工作目录/环境文件，02:30 每日触发。"""
    service = _deploy_text("systemd/xiaoqi-review.service")
    assert _has_assignment(service, "User", r"__DEPLOY_USER__")
    assert _has_assignment(service, "Group", r"__DEPLOY_USER__")
    assert _has_assignment(
        service, "EnvironmentFile", r"/srv/xiaoqi/config/xiaoqi\.env"
    ), "夜间复核 service 必须读取与 xiaoqi.service 相同的环境文件"
    assert _has_assignment(
        service, "WorkingDirectory", r"/srv/xiaoqi/app/backend"
    ), "夜间复核 service 的工作目录必须与 xiaoqi.service 相同"
    assert re.search(r"(?m)^\s*MemoryMax\s*=\s*512M\s*$", service), (
        "夜间复核 service 缺少 MemoryMax=512M"
    )
    assert "scripts/nightly_review.py" in service, "夜间复核 service 未运行 nightly_review.py"
    assert re.search(r"DB_URL=sqlite:////srv/xiaoqi/data/app\.db", service), (
        "夜间复核 service 缺少与 xiaoqi.service 一致的 DB_URL"
    )

    timer = _deploy_text("systemd/xiaoqi-review.timer")
    assert re.search(r"(?m)^\s*OnCalendar\s*=\*-\*-\*\s+02:30:00\s*$", timer), (
        "夜间复核 timer 必须在每日 02:30 触发"
    )
    assert re.search(r"(?m)^\s*Persistent\s*=\s*true\s*$", timer), (
        "夜间复核 timer 必须 Persistent=true"
    )
    assert re.search(r"(?m)^\s*Unit\s*=\s*xiaoqi-review\.service\s*$", timer), (
        "夜间复核 timer 的 Unit 必须指向 xiaoqi-review.service"
    )


def test_bootstrap_installs_and_enables_review_timer() -> None:
    """D32-4：bootstrap 必须像备份一样安装并启用夜间复核 service/timer。"""
    script = _deploy_text("bootstrap.sh")
    assert "xiaoqi-review.service" in script, "bootstrap 未安装 xiaoqi-review.service"
    assert "xiaoqi-review.timer" in script, "bootstrap 未安装 xiaoqi-review.timer"
    assert re.search(
        r"systemctl\s+enable\s+--now\s+xiaoqi-review\.timer", script
    ), "bootstrap 未启用 xiaoqi-review.timer"
    assert re.search(
        r"for\s+\w+\s+in\s+[^\n]*xiaoqi-review\.timer", script
    ), "bootstrap 应把 review timer 与 backup timer 一起安装"


# ---------------------------------------------------------------------------
# 4) deploy/*.sh 脚本
# ---------------------------------------------------------------------------


def test_required_shell_scripts_exist_and_are_executable() -> None:
    for name in REQUIRED_SCRIPTS:
        path = _deploy_file(name)
        assert os.access(path, os.X_OK), f"deploy/{name} 缺少可执行位"


def test_shell_scripts_pass_bash_syntax_check() -> None:
    scripts = sorted(DEPLOY_DIR.glob("*.sh"))
    assert scripts, "deploy/ 下没有任何 .sh 脚本"
    for path in scripts:
        result = subprocess.run(
            ["bash", "-n", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"bash -n 失败：deploy/{path.name}\n{result.stderr}"


def test_shell_scripts_source_deploy_env_and_validate_required_values() -> None:
    for name in SOURCE_ENV_SCRIPTS:
        script = _deploy_file(name).read_text(encoding="utf-8")

        assert "deploy.env" in script, f"deploy/{name} 未定位 deploy.env"
        assert re.search(
            r"(?m)^\s*(?:source|\.)\s+", script
        ), f"deploy/{name} 未 source deploy.env（或通过变量加载）"

        for var in SCRIPT_REQUIRED_KEYS[name]:
            assert re.search(r"\b" + var + r"\b", script), f"deploy/{name} 未引用 {var}"
            assert _has_var_guard(script, var), (
                f"deploy/{name} 未在 {var} 为空时报错退出"
            )


def test_deploy_env_example_has_required_placeholders() -> None:
    text = _deploy_text("deploy.env.example")
    for key in DEPLOY_ENV_EXAMPLE_KEYS:
        assert re.search(
            rf"(?m)^\s*{key}\s*=\s*$", text
        ) or re.search(rf"(?m)^\s*{key}\s*=\s*\S+", text), f"deploy.env.example 缺少 {key}"

    # 模板里不能出现真实 IP（模板会被 tracked；真实值只放未跟踪的 deploy/deploy.env）
    for match in IPV4_RE.finditer(text):
        assert match.group(0) in ALLOWED_IPS, (
            "deploy.env.example 出现非回环 IPv4：" + match.group(0)
        )


# ---------------------------------------------------------------------------
# 5) shellcheck（未安装时跳过）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck 未安装，跳过")
def test_shellcheck_passes_on_deploy_scripts() -> None:
    scripts = sorted(DEPLOY_DIR.glob("*.sh"))
    assert scripts, "deploy/ 下没有任何 .sh 脚本"
    for path in scripts:
        result = subprocess.run(
            ["shellcheck", "-x", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, f"shellcheck 未通过：deploy/{path.name}\n{result.stdout}\n{result.stderr}"


# ---------------------------------------------------------------------------
# 6) 关键文件齐全
# ---------------------------------------------------------------------------


def test_required_deploy_files_exist() -> None:
    _deploy_file("nginx/xiaoqi.conf")
    _deploy_file("systemd/xiaoqi.service")
    _deploy_file("README.md")
    _deploy_file("deploy.env.example")

    timers = list(DEPLOY_DIR.glob("**/*.timer"))
    assert timers, "缺少 systemd backup timer 文件（deploy/**/*.timer）"


# ---------------------------------------------------------------------------
# 7) D11 适配：root SSH 发布 + DEPLOY_USER 应用服务用户（不硬编码）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unit", SYSTEMD_SERVICE_UNITS)
def test_systemd_units_use_deploy_user_placeholder(unit: str) -> None:
    """所有 service 都必须用 __DEPLOY_USER__ 占位符，安装时由 bootstrap 替换。"""
    text = _deploy_text(unit)
    assert _has_assignment(text, "User", r"__DEPLOY_USER__"), f"{unit} 缺少 User=__DEPLOY_USER__"
    assert _has_assignment(text, "Group", r"__DEPLOY_USER__"), f"{unit} 缺少 Group=__DEPLOY_USER__"
    for match in re.finditer(r"(?m)^\s*(?:User|Group)\s*=\s*(\S+)\s*$", text):
        assert match.group(1) == "__DEPLOY_USER__", (
            f"{unit} 硬编码了服务用户名：{match.group(0).strip()}"
        )


def test_deploy_files_do_not_hardcode_service_user() -> None:
    """deploy/ 跟踪文件里不能把服务用户写死（User=/Group= 只允许 __DEPLOY_USER__ 占位符）。

    注意 /srv/xiaoqi 是项目路径（允许出现），这里只检查「服务用户名语境」：
    User=/Group=、runuser -u、chown、sudo -u、owner、用户 X 等。
    """
    for relative in (
        "bootstrap.sh",
        "release.sh",
        "rollback.sh",
        "backup.sh",
        "README.md",
        "deploy.env.example",
        "systemd/xiaoqi.service",
        "systemd/xiaoqi-backup.service",
    ):
        text = _deploy_text(relative)
        assert "curly-potato" not in text, f"deploy/{relative} 出现硬编码服务用户名"
        assert "XIAOQI_USER" not in text, f"deploy/{relative} 仍有 XIAOQI_USER 变量"
        for legacy in LEGACY_SERVICE_USERNAMES:
            user = re.escape(legacy)
            patterns = (
                rf"(?m)^\s*(?:User|Group)\s*=\s*{user}\s*$",
                rf"runuser\s+-u\s+{user}\b",
                rf"chown(?:\s+-\w+)*\s+{user}\b",
                rf"sudo\s+-u\s+{user}\b",
                rf"owner\s+{user}\b",
                rf"用户\s+{user}\b",
            )
            for pattern in patterns:
                assert re.search(pattern, text) is None, (
                    f"deploy/{relative} 把服务用户写死了：{pattern}"
                )


def test_bootstrap_replaces_deploy_user_placeholder() -> None:
    """bootstrap 安装 systemd unit 时必须 sed 替换 __DEPLOY_USER__，并以 DEPLOY_USER 运行 uv/venv。"""
    script = _deploy_text("bootstrap.sh")
    assert "__DEPLOY_USER__" in script, "bootstrap 未处理 __DEPLOY_USER__ 占位符"
    assert re.search(r"sed\b[^\n]*__DEPLOY_USER__", script), "bootstrap 未用 sed 替换 __DEPLOY_USER__"
    assert 'runuser -u "$DEPLOY_USER"' in script, "bootstrap 未以 DEPLOY_USER 执行 uv/venv"
    assert re.search(r"chown[^\n]*\$DEPLOY_USER", script), "bootstrap 未把目录 chown 给 DEPLOY_USER"
    assert re.search(r"/srv/xiaoqi/(?:data|backups|venv)", script), "bootstrap 路径应保持在 /srv/xiaoqi 下"


@pytest.mark.parametrize("name", SSH_SCRIPTS)
def test_ssh_scripts_use_deploy_ssh_user(name: str) -> None:
    """release/rollback 的 SSH/rsync 目标必须是 DEPLOY_SSH_USER@DEPLOY_HOST（root 密钥登录）。"""
    script = _deploy_text(name)
    assert re.search(
        r"[\"']?\$DEPLOY_SSH_USER@\$DEPLOY_HOST", script
    ), f"deploy/{name} 未使用 DEPLOY_SSH_USER@DEPLOY_HOST"
    assert _has_var_guard(script, "DEPLOY_SSH_USER"), (
        f"deploy/{name} 未在 DEPLOY_SSH_USER 为空时报错退出"
    )


def test_release_chowns_app_writable_dirs_to_deploy_user() -> None:
    script = _deploy_text("release.sh")
    assert re.search(
        r"chown[^\n]*\$DEPLOY_USER[^\n]*/srv/xiaoqi/data", script
    ), "release 未把 /srv/xiaoqi/data chown 给 DEPLOY_USER"
    assert "/srv/xiaoqi/backups" in script, "release 未处理 /srv/xiaoqi/backups 归属"
    assert "upload.sh" in script, "release 必须通过 deploy/upload.sh 上传"


# ---------------------------------------------------------------------------
# 8) D11-fix1：旧站点名移入 deploy.env / .env 移出 app / 只上传 tracked+dist+deploy.env
# ---------------------------------------------------------------------------


def _read_deploy_env_value(key: str) -> str | None:
    """从 deploy/deploy.env 读取一个键（不打印任何值；文件缺失返回 None）。"""
    path = DEPLOY_DIR / "deploy.env"
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if name.strip() == key:
            value = value.strip().strip("'\"")
            return value or None
    return None


def test_legacy_nginx_conf_name_not_in_tracked_files() -> None:
    """旧站点名不得出现在任何 tracked 文件里（名字从 deploy.env 读取，测试代码不含字面量）。"""
    value = _read_deploy_env_value("LEGACY_NGINX_CONF")
    if not value:
        pytest.skip("deploy/deploy.env 未配置 LEGACY_NGINX_CONF，跳过旧站点名扫描")
    assert value.endswith(".conf"), "LEGACY_NGINX_CONF 必须指向 .conf 文件"
    legacy_name = value[: -len(".conf")]
    if not legacy_name:
        pytest.skip("LEGACY_NGINX_CONF 名称为空，跳过旧站点名扫描")
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "grep", "-l", "-i", "-F", "--", legacy_name],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 0:
        files = sorted({line.split(":", 1)[0] for line in result.stdout.splitlines() if line})
        raise AssertionError(
            "旧站点名仍出现在 tracked 文件（共 "
            + str(len(files))
            + " 个文件）；请改用 LEGACY_NGINX_CONF 变量："
            + ", ".join(files)
        )
    assert result.returncode == 1, "git grep 执行异常（不是「无匹配」）：" + result.stderr


def test_bootstrap_migrates_env_out_of_app_dir() -> None:
    """bootstrap 需要把 app/backend/.env 一次性迁移到 /srv/xiaoqi/config/xiaoqi.env 并清理残留。"""
    script = _deploy_text("bootstrap.sh")
    assert "/srv/xiaoqi/config" in script, "bootstrap 未使用 /srv/xiaoqi/config 目录"
    assert "xiaoqi.env" in script, "bootstrap 未使用 config/xiaoqi.env 文件"
    assert re.search(r"chmod\s+700", script), "bootstrap 需要把 /srv/xiaoqi/config 设为 700"
    assert re.search(r"chmod\s+600", script), "bootstrap 需要把 config/xiaoqi.env 设为 600"
    assert re.search(r"mv\s+\"?\$APP_LEGACY_ENV", script) or re.search(
        r"mv\s+[^\n]*backend/\.env", script
    ), "bootstrap 需要把 app/backend/.env mv 到 config/xiaoqi.env"
    assert ".prev/backend/.env" in script, "bootstrap 需要清理 app.prev 里的 .env 残留"
    assert "rollback-backup/backend/.env" in script, "bootstrap 需要清理 app.rollback-backup 里的 .env 残留"


def test_bootstrap_legacy_nginx_conf_logic() -> None:
    script = _deploy_text("bootstrap.sh")
    assert "LEGACY_NGINX_CONF" in script, "bootstrap 未使用 LEGACY_NGINX_CONF 变量"
    assert re.search(r"\*/\*\)", script), "bootstrap 需要拒绝含 / 的 LEGACY_NGINX_CONF"
    assert re.search(r"\*\.conf\)", script), "bootstrap 需要要求 LEGACY_NGINX_CONF 以 .conf 结尾"
    assert "xiaoqi.conf" in script, "bootstrap 需要拒绝把本站配置当旧站点处理"
    assert ".disabled-" in script, "bootstrap 需要用 .disabled-YYYYMMDD 改名禁用"


def test_bootstrap_reloads_running_nginx() -> None:
    script = _deploy_text("bootstrap.sh")
    assert re.search(r"systemctl\s+is-active\s+--quiet\s+nginx", script), (
        "bootstrap 缺少 nginx 运行状态判断"
    )
    assert re.search(r"systemctl\s+reload\s+nginx", script), (
        "bootstrap 在 nginx 已运行时必须 reload 使新配置生效"
    )


def test_release_and_rollback_do_not_operate_on_env_files() -> None:
    """release/rollback 不得 copy/move/chmod/chown/删除任何 .env（配置由 systemd 注入）。"""
    for name in ("release.sh", "rollback.sh"):
        text = _deploy_text(name)
        code_lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
        for line in code_lines:
            if ".env" not in line:
                continue
            assert re.search(
                r"\b(?:cp|mv|rm|chmod|chown|install|touch|tee)\b", line
            ) is None, f"deploy/{name} 仍在操作 .env 文件：" + line.strip()


def test_release_uses_upload_script_without_own_rsync() -> None:
    script = _deploy_text("release.sh")
    assert "upload.sh" in script, "release.sh 必须调用 deploy/upload.sh"
    assert re.search(r"(?m)^\s*rsync\b", script) is None, "release.sh 不应再自带 rsync 段"


def test_smoke_checks_require_status_ok() -> None:
    for name in ("release.sh", "rollback.sh"):
        script = _deploy_text(name)
        assert re.search(
            r'"status"\[\[:space:\]\]\*:\[\[:space:\]\]\*"ok"', script
        ), f"deploy/{name} 冒烟必须精确匹配 status=ok（不能只匹配 status）"


def test_rollback_syncs_dependencies_before_restart() -> None:
    script = _deploy_text("rollback.sh")
    assert "requirements.lock" in script, "rollback 需要比较两版 requirements.lock"
    assert re.search(r"uv\s+pip\s+sync", script), "rollback 需要用回滚版本 lock 执行 uv pip sync"
    assert re.search(r"runuser\s+-u\s+\$DEPLOY_USER", script), (
        "rollback 的 uv pip sync 需以 DEPLOY_USER 身份执行"
    )


def test_backup_script_does_not_depend_on_deploy_env() -> None:
    script = _deploy_text("backup.sh")
    code = "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    )
    assert "deploy.env" not in code, "backup.sh 不应 source/校验 deploy.env"
    assert "DEPLOY_HOST" not in code, "backup.sh 不应依赖 DEPLOY_HOST 等无关配置"
    assert "/srv/xiaoqi/data" in script and "/srv/xiaoqi/backups" in script


def test_upload_list_contains_only_tracked_dist_and_deploy_env() -> None:
    """upload.sh --list 只能包含 tracked 文件 + frontend/dist + deploy/deploy.env。"""
    ignored_relative = "backend/scripts/sample_invoice.test.pdf"
    ignored_path = REPO_ROOT / ignored_relative
    dist_index = REPO_ROOT / "frontend/dist/index.html"
    created_dist = False
    try:
        ignored_path.write_bytes(b"%PDF-1.4 test")
        if not dist_index.exists():
            dist_index.parent.mkdir(parents=True, exist_ok=True)
            dist_index.write_text('<!doctype html><div id="app"></div>', encoding="utf-8")
            created_dist = True
        result = subprocess.run(
            ["bash", str(DEPLOY_DIR / "upload.sh"), "--list"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, "upload.sh --list 失败：" + result.stderr
        listed = set(result.stdout.splitlines())
        assert ignored_relative not in listed, "ignored/untracked 文件不允许进入上传清单"
        assert "frontend/dist/index.html" in listed, "上传清单必须包含 frontend/dist 产物"
        assert "deploy/deploy.env" in listed, "上传清单必须包含 deploy/deploy.env"
        tracked = set(_tracked_files())
        allowed = tracked | {
            line for line in listed if line.startswith("frontend/dist/")
        } | {"deploy/deploy.env"}
        unexpected = sorted(listed - allowed)
        assert not unexpected, (
            "上传清单包含 tracked/frontend-dist/deploy.env 之外的文件："
            + ", ".join(unexpected[:10])
        )
    finally:
        if ignored_path.exists():
            ignored_path.unlink()
        if created_dist:
            dist_index.unlink(missing_ok=True)
            try:
                dist_index.parent.rmdir()
            except OSError:
                pass

# ---------------------------------------------------------------------------
# 9) D10-fix4 FIX-5：release.sh 服务器健康检查必须避免嵌套引号
# ---------------------------------------------------------------------------


def _extract_shell_assignment(script: str, name: str) -> str | None:
    match = re.search(
        r"(?m)^\s*" + re.escape(name) + r"=(['\"])(.+?)\1\s*$", script
    )
    return match.group(2) if match else None


def _run_health_check_locally(remote_cmd: str, pattern: str, stub_body: str) -> int:
    """用 bash -c + stub curl 执行 release.sh 发出的远程健康检查命令并返回 grep 结果。"""
    snippet = "\n".join(
        [
            'curl() { printf "%s" "$STUB_BODY"; }',
            'BODY="$(eval "$REMOTE_HEALTH_CMD")"',
            'printf "%s" "$BODY" | grep -q "$HEALTH_OK_PATTERN"',
        ]
    )
    result = subprocess.run(
        ["bash", "-c", snippet],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "REMOTE_HEALTH_CMD": remote_cmd,
            "HEALTH_OK_PATTERN": pattern,
            "STUB_BODY": stub_body,
        },
    )
    return result.returncode


def test_release_remote_health_check_has_no_nested_quotes() -> None:
    """release.sh 远程健康检查命令必须作为变量整体传给 ssh_run，不能在双引号里再拼 grep。"""
    script = _deploy_text("release.sh")
    remote_cmd = _extract_shell_assignment(script, "REMOTE_HEALTH_CMD")
    assert remote_cmd, "release.sh 需要 REMOTE_HEALTH_CMD 变量（避免嵌套引号）"
    assert "curl" in remote_cmd and "/api/health" in remote_cmd
    assert re.search(r'ssh_run\s+"\$REMOTE_HEALTH_CMD"', script), (
        'release.sh 应通过 BODY="$(ssh_run "$REMOTE_HEALTH_CMD" ...)" 取回响应体'
    )
    assert re.search(r'ssh_run\s+"[^"]*\|\s*grep', script) is None, (
        "ssh_run 的远程命令里不能嵌套引号/管道 grep（会被 Mac 侧 shell 吃掉）"
    )
    assert "health_is_ok" in script, "release.sh 应复用 health_is_ok 判断"
    assert re.search(r"seq\s+1\s+30", script), "release.sh 应保留 30 秒轮询"


def test_release_health_check_stub_ok_and_error() -> None:
    """抽取 release.sh 的远程命令/匹配模式，用 stub curl 验证 ok 成功、error 失败。"""
    script = _deploy_text("release.sh")
    remote_cmd = _extract_shell_assignment(script, "REMOTE_HEALTH_CMD")
    pattern = _extract_shell_assignment(script, "HEALTH_OK_PATTERN")
    assert remote_cmd and pattern, "release.sh 需要 REMOTE_HEALTH_CMD 与 HEALTH_OK_PATTERN"
    assert _run_health_check_locally(remote_cmd, pattern, '{"status":"ok"}') == 0, (
        "stub 返回 status=ok 时健康检查应成功"
    )
    assert _run_health_check_locally(remote_cmd, pattern, '{"status":"error"}') != 0, (
        "stub 返回 status=error 时健康检查必须失败"
    )
    assert _run_health_check_locally(remote_cmd, pattern, '{"status":"okay"}') != 0, (
        "匹配必须严格到 status=ok，不能匹配 okay"
    )


# ---------------------------------------------------------------------------
# 10) D12-fix1 FIX-4：数据库/备份文件权限（UMask + bootstrap chmod）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unit", SYSTEMD_SERVICE_UNITS)
def test_systemd_units_set_umask_0077(unit: str) -> None:
    """所有 service unit 都必须设置 UMask=0077，避免 app.db 与夜间备份默认 644 被同机用户读取。"""
    text = _deploy_text(unit)
    assert _has_assignment(text, "UMask", r"0077"), f"{unit} 缺少 UMask=0077"


def test_bootstrap_restricts_data_and_backup_permissions() -> None:
    """bootstrap 必须把 data/backups 目录设为 700，并把已有 *.db 文件设为 600。"""
    script = _deploy_text("bootstrap.sh")
    assert re.search(
        r"chmod\s+700[^\n]*\$DATA_DIR[^\n]*\$BACKUP_DIR", script
    ), "bootstrap 需要对 $DATA_DIR 与 $BACKUP_DIR 执行 chmod 700"
    assert re.search(
        r"find[^\n]*\.db[^\n]*chmod\s+600", script
    ) or re.search(r"chmod\s+600[^\n]*\.db", script), (
        "bootstrap 需要把已有的 *.db 文件 chmod 600（owner 保持应用服务用户）"
    )


def test_backup_runs_cleanup_uploads_with_days_7() -> None:
    """D14：备份完成后清理 7 天前未入账发票文件；失败只告警，不破坏备份。"""
    script = _deploy_text("backup.sh")
    assert "APP_DIR" in script, "backup.sh 应定义/使用 APP_DIR"
    assert "cleanup_uploads.py" in script
    assert "--days 7" in script
    assert "--db" in script and "--uploads-dir" in script
    assert "venv/bin/python" in script
    assert '"$APP_DIR/backend/scripts/cleanup_uploads.py"' in script
    # 清理失败必须被 if 包住，不能因 set -e 让备份整体失败
    assert re.search(
        r'if\s+"/srv/xiaoqi/venv/bin/python"\s+"\$APP_DIR/backend/scripts/cleanup_uploads\.py"',
        script,
    ), "cleanup 调用应放在 if 条件中"


def test_upload_list_keeps_non_ascii_tracked_paths_unquoted() -> None:
    """D16-C：--list 必须原样输出 UTF-8 中文路径，不能带 git quotePath 转义/引号。"""
    script = _deploy_text("upload.sh")
    assert "core.quotePath=false" in script
    non_ascii_paths = [
        path for path in _tracked_files() if any(ord(char) > 127 for char in path)
    ]
    if not non_ascii_paths:
        pytest.skip("仓库没有非 ASCII tracked 路径")
    result = subprocess.run(
        ["bash", str(DEPLOY_DIR / "upload.sh"), "--list"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    listed = set(result.stdout.splitlines())
    for path in non_ascii_paths:
        assert path in listed, f"上传清单缺少/转义了非 ASCII 路径：{path}"
    assert not any(line.startswith('"') for line in listed), "路径不应被 git 引号转义"
