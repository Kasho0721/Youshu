# 小企有数部署手册（deploy/）

本目录包含服务器初始化、上传、发布、回滚与备份脚本。**所有真实主机 IP 与旧站点配置名只写在
未跟踪的 deploy/deploy.env 中（已被 .gitignore 忽略）；跟踪文件里不出现真实 IP、不写死站点端口，
也不写旧站点的具体名字。**

部署模型：

- **SSH / rsync / 上传 / 发布 / 回滚**：一律用 **root 密钥登录**（deploy.env 中 DEPLOY_SSH_USER=root）。
- **应用进程**：只以 **DEPLOY_USER** 对应的应用服务用户运行；该用户**没有 SSH key、没有 sudo、没有密码**。
  用户名不写死在任何跟踪文件里（systemd unit 里是 __DEPLOY_USER__ 占位符，bootstrap 安装时替换）。
- **文件归属**：应用需要写的目录（/srv/xiaoqi/data、uploads、backups）chown 给应用服务用户；
  代码目录 root 所有、全员可读；业务配置 /srv/xiaoqi/config/xiaoqi.env 为 600 root:root，
  由 systemd 以 root 读取后注入环境变量（应用用户不需要读该文件）。

目标结构：

    Browser
      |
      v
    Nginx : WEB_PORT
      |-- /            -> /srv/xiaoqi/app/frontend/dist   （Vite 静态文件，SPA）
      |-- /api/        -> http://127.0.0.1:8000            （uvicorn，1 worker，User=DEPLOY_USER）

    /srv/xiaoqi/app        代码（上传清单：git tracked + frontend/dist + deploy/deploy.env；root 所有、全员可读）
    /srv/xiaoqi/venv       uv 创建的 Python 3.15 虚拟环境（owner DEPLOY_USER）
    应用用户家目录/.config/uv/uv.toml   uv 的 PyPI 镜像配置（bootstrap 写入，owner DEPLOY_USER；PYPI_MIRROR 为空时不写）
    /srv/xiaoqi/config     业务配置目录 700 root:root
      xiaoqi.env           QWEN_* / JWT_SECRET / DEMO_LOGIN_KEY / JUDGE_LOGIN_KEY 等，600 root:root（systemd EnvironmentFile）
    /srv/xiaoqi/data       app.db + uploads/（owner DEPLOY_USER；发布不会覆盖）
    /srv/xiaoqi/backups    每日 SQLite 备份（owner DEPLOY_USER；保留 7 份）与 uploads 压缩包

---

## 1. 配置 deploy/deploy.env

    cp deploy/deploy.env.example deploy/deploy.env
    # 填写：
    #   DEPLOY_HOST        服务器公网 IP 或域名
    #   DEPLOY_SSH_USER    SSH/上传/发布用户，固定 root（现有密钥登录）
    #   DEPLOY_USER        应用服务用户（只跑服务，无 SSH/sudo）
    #   WEB_PORT           站点端口
    #   LEGACY_NGINX_CONF  可选：/etc/nginx/conf.d/ 下要禁用的旧站点文件名（形如 old-site.conf）

- 前四个变量任一为空，相关脚本都会以中文错误退出；LEGACY_NGINX_CONF 可留空（则 bootstrap 跳过旧站点处理）。
- deploy.env 已被 .gitignore 忽略，**禁止提交**；旧站点的真实文件名也只允许出现在这里。
- WEB_PORT 由用户选择；需要是非标准端口，并在云安全组放行（浏览器拒绝端口如 6000、6665-6669、10080 不要用）。
- DEPLOY_USER 不能是 root；bootstrap 会校验该用户存在。

## 2. 一次性服务器准备（D11 Part B，需 root 或云控制台）

以下步骤由用户在服务器/云控制台完成（bootstrap 不会替你创建用户或改安全组）：

1. 以 root 登录服务器，创建**应用服务用户**（示例，用户名以 deploy.env 的 DEPLOY_USER 为准）：

        useradd --create-home --shell /usr/sbin/nologin <DEPLOY_USER>

   - 该用户**不需要 SSH key，也不需要 sudo，不需要密码**；只用于运行 xiaoqi 服务进程。
   - SSH/上传/发布/回滚全部使用 root 现有密钥登录，不把密钥或 sudo 交给应用用户。
2. 云安全组：对公网放行 WEB_PORT；22 端口仅放行你自己的 IP。
3. 首次上传仓库（之后用 deploy/release.sh；上传脚本只传受跟踪文件 + frontend/dist + deploy/deploy.env）：

        bash deploy/upload.sh

   首次上传前需要先在本机构建前端（cd frontend && npm run build）。
   upload.sh 会在同步前通过 root SSH 检查服务器是否安装 rsync，缺失时自动执行 dnf install -y rsync 并打印过程；
   若自动安装失败会给出中文提示，可手工在服务器执行 dnf install -y rsync 后重试。
4. 在服务器填 Qwen 密钥（bootstrap 生成的 /srv/xiaoqi/config/xiaoqi.env 中 QWEN_API_KEY 为空）：

        sudo vi /srv/xiaoqi/config/xiaoqi.env   # 只填 QWEN_API_KEY，保持 600 root:root
        sudo systemctl restart xiaoqi

5. 不需要临时 sudo：应用服务用户从未获得 sudo，部署全程用 root SSH。

## 3. 首次部署（在服务器上以 root 运行）

    cd /srv/xiaoqi/app
    bash deploy/bootstrap.sh

bootstrap 会依次（幂等，已完成的会打印 [跳过]，日志中动态显示应用服务用户名）：

1. 检测 swap（已有 /swapfile 或系统已有 swap 则跳过），没有才创建 2GB /swapfile。
2. dnf 安装 nginx、tmux、sqlite（备份用）、curl、rsync（已安装自动跳过）。
3. 校验应用服务用户（DEPLOY_USER）存在且不是 root。
4. 修正代码目录读权限（chmod -R a+rX /srv/xiaoqi/app），保证应用用户与 nginx 可读。
5. 以应用服务用户安装固定版本 uv（UV_VERSION=0.13.0 官方 installer）；按脚本顶部 PYPI_MIRROR
   （默认阿里云 https://mirrors.aliyun.com/pypi/simple/，设为空则用官方 PyPI）写
   ~/.config/uv/uv.toml（内容相同则跳过，不同则先备份 .bak-时间戳 再覆盖）；然后 uv python install 3.15，
   并校验 python --version 必须精确等于 3.15.0（否则报错退出，避免装到 3.15 预览版）。
6. 创建/复用 /srv/xiaoqi/venv：root 先 install -d -o/-g 建目录并归属应用服务用户；已有 venv/bin/python 则跳过，
   目录存在但非空且不是有效 venv 时打印中文提示且不删除（Idempotent、不破坏现有 venv）；
   然后 uv pip sync backend/requirements.lock。
7. 创建 /srv/xiaoqi/data、data/uploads、/srv/xiaoqi/backups，并 chown 给应用服务用户。
8. 安装 nginx 配置（把 __WEB_PORT__ 替换成 deploy.env 的 WEB_PORT）。
9. 旧站点配置处理：仅当 deploy.env 配置了 LEGACY_NGINX_CONF 时，把 /etc/nginx/conf.d/ 下该文件
   改名为 <文件名>.disabled-YYYYMMDD（**绝不删除**；当天已改名则跳过；拒绝含 / 或不以 .conf 结尾的值，
   也拒绝指向本站 xiaoqi.conf）。
10. 安装 systemd 服务、备份 timer 与夜间复核 timer：三个 service 中的 __DEPLOY_USER__ 占位符替换为 DEPLOY_USER；
    service 以应用服务用户运行，root 不运行应用进程。
11. 配置目录 /srv/xiaoqi/config（700 root:root）与业务环境文件 /srv/xiaoqi/config/xiaoqi.env：
    - 若 app/backend/.env 存在而 config/xiaoqi.env 不存在 → 一次性 mv 迁移过来，chown root:root、chmod 600；
    - 若 config/xiaoqi.env 已存在 → 绝不覆盖；
    - 两者都不存在 → 从 .env.example 生成（新 JWT_SECRET，QWEN_API_KEY 留空）放到 config/xiaoqi.env；
    - 清理 app/backend/.env 以及 app.prev / app.rollback-backup 里的 .env 残留（密钥只留在 config 目录）。
12. nginx -t；若 nginx 已在运行则 systemctl reload（使端口变更生效），否则 enable --now。
13. enable/restart xiaoqi.service、enable --now xiaoqi-backup.timer 与 xiaoqi-review.timer，并等待 /api/health 返回 status=ok。

注意：DB_URL 与 UPLOADS_DIR 由 systemd 的 Environment= 固定为 /srv/xiaoqi/data，
/systemd 的 EnvironmentFile 是 /srv/xiaoqi/config/xiaoqi.env；业务 .env 不要再放回 app 目录。

完成后检查：

    systemctl status xiaoqi nginx
    curl -s http://127.0.0.1:8000/api/health       # {"status":"ok"}
    systemctl list-timers xiaoqi-backup.timer xiaoqi-review.timer
    ps -o user,cmd -C uvicorn                      # 应以 DEPLOY_USER 运行，而不是 root

### PyPI 镜像（国内服务器加速，默认阿里云）

- 镜像地址由 bootstrap.sh 顶部变量 PYPI_MIRROR 控制，默认 https://mirrors.aliyun.com/pypi/simple/。
- bootstrap 会把它写成应用服务用户家目录下的 ~/.config/uv/uv.toml：

      [[index]]
      url = "https://mirrors.aliyun.com/pypi/simple/"
      default = true

- 已存在且内容相同 → 打印 [跳过]；内容不同 → 先备份为 uv.toml.bak-时间戳 再覆盖（owner 应用服务用户）。
- release.sh / rollback.sh 里的 uv pip sync 已经以应用服务用户运行，会自动使用该镜像；requirements.lock 里的 hash 仍会校验。
- 关闭镜像：把 bootstrap.sh 顶部 PYPI_MIRROR 改成空字符串后重跑 bootstrap（或手工删除 ~/.config/uv/uv.toml）；
  release/rollback 不会重新写这个文件。

## 4. 日常发布（在 Mac 上运行）

    bash deploy/release.sh

要求：git 工作区干净（脚本会拒绝未提交改动）、frontend/node_modules 已安装（构建在 Mac 上完成，
服务器内存只有 1.8GB，不在服务器构建前端）。脚本流程：

1. 检查 SSH 连通性（DEPLOY_SSH_USER@DEPLOY_HOST，固定 root）；打印 commit；
   本地 cd backend && .venv/bin/pytest -q；本地 cd frontend && npm run build。
2. 服务器上把当前 /srv/xiaoqi/app 复制为 /srv/xiaoqi/app.prev（首次发布跳过）。
3. 调用 deploy/upload.sh 上传：只包含 git tracked 文件 + frontend/dist/** + deploy/deploy.env，
   使用 rsync --delete（仓库中删除的文件在服务器上也会删除），不上传任何 ignored/untracked 文件。
4. 修正权限与归属：chmod -R a+rX 代码目录；chown -R 应用服务用户 /srv/xiaoqi/data 与 /srv/xiaoqi/backups。
   **发布脚本不 touch/copy/chmod 任何 .env**（配置由 systemd 从 config/xiaoqi.env 注入）。
5. 比较 requirements.lock 的 sha256，只有变化时才以应用服务用户身份（runuser）执行 uv pip sync。
6. systemctl restart xiaoqi（root 通过 SSH 执行），等待 127.0.0.1:8000/api/health 返回 status=ok。
7. 从 Mac 冒烟：GET http://DEPLOY_HOST:WEB_PORT/api/health 必须返回 {"status":"ok"}，
   GET / 必须返回应用 HTML；打印 PASS/FAIL 并反映到退出码。

注意：SSH 用 DEPLOY_SSH_USER（root）；应用服务用户 DEPLOY_USER 不需要（也不应该有）SSH key 或 sudo。

### 产品官网（可选，独立端口）

官网是仓库根目录的 `site/`（纯静态页面，不需要构建），由单独的 nginx 站点 `deploy/nginx/xiaoqi-site.conf` 提供：

- 在 deploy/deploy.env 填 `SITE_PORT`（与 WEB_PORT 不同），并在安全组放行该端口；
- **第一次启用或改端口**：先 `bash deploy/release.sh` 把 site/ 和模板传上去，再到服务器以 root 重跑
  `bash /srv/xiaoqi/app/deploy/bootstrap.sh`（安装 /etc/nginx/conf.d/xiaoqi-site.conf 并 reload nginx）；
- 之后只改官网内容时，正常 `release.sh` 即可（rsync 更新 site/，nginx 不需要 reload）；
- 官网按钮都链到 `/go/…`，nginx 302 到同一主机的 WEB_PORT（App），所以页面和仓库里都不出现真实地址；
- SITE_PORT 留空并重跑 bootstrap，会移除官网站点配置；release.sh 只在 SITE_PORT 非空时冒烟官网首页，失败只打印警告、不影响 App 发布结果。

## 5. 回滚

    bash deploy/rollback.sh

通过 root SSH 在服务器上把 app.prev 与 app 切换。若两版 requirements.lock 不同，会先用回滚版本的 lock
以应用服务用户身份执行 uv pip sync，然后重启并做健康检查（要求 status=ok）；失败会自动换回并提示。
首次发布前没有 app.prev，无法回滚。

## 6. 备份与恢复

- 定时器 xiaoqi-backup.timer 每日 03:30 触发（xiaoqi-backup.service 以应用服务用户运行）。
- backup.sh 只使用固定路径，**不依赖 deploy.env**（夜间备份不应受无关配置影响）。
- 备份内容：/srv/xiaoqi/backups/app-YYYYMMDD.db（sqlite3 .backup，热备安全）与 uploads-YYYYMMDD.tar.gz；
  保留最近 7 份（同日重跑覆盖当天）。
- 手动执行（以应用服务用户）：

        sudo systemctl start xiaoqi-backup.service
        # 或
        sudo -u <DEPLOY_USER> bash /srv/xiaoqi/app/deploy/backup.sh

- 恢复步骤（示例，先停服务避免写冲突）：

        sudo systemctl stop xiaoqi
        sudo -u <DEPLOY_USER> cp /srv/xiaoqi/backups/app-YYYYMMDD.db /srv/xiaoqi/data/app.db
        # 如需恢复上传文件：
        sudo -u <DEPLOY_USER> tar -xzf /srv/xiaoqi/backups/uploads-YYYYMMDD.tar.gz -C /srv/xiaoqi/data
        sudo systemctl start xiaoqi
        curl -s http://127.0.0.1:8000/api/health

### 夜间复核（xiaoqi-review.timer，每日 02:30）

- 每天 02:30 由 xiaoqi-review.service 运行 backend/scripts/nightly_review.py，用 REVIEW_MODEL
  （DeepSeek，与 QWEN_BASE_URL / QWEN_API_KEY 同一个服务）复核最近 7 天 AI 补全过的发票账目。
- 只标记不改值：发现问题时把账目设为「待核对」并追加 review_notes（前缀「夜间复核：」）；
  二维码字段可信，不参与复核；提示词里不发送税号与发票号码。
- REVIEW_MODEL 留空（/srv/xiaoqi/config/xiaoqi.env 中 `REVIEW_MODEL=`）时任务直接退出，不调用模型。
  改完配置不用重载 timer，下次触发自动读取；可先手动跑一次验证。
- 首次启用需在服务器上重跑一次 deploy/bootstrap.sh（与备份 timer 一样安装并 enable --now）。
- 手动执行一次（日志见下）：

        sudo systemctl start xiaoqi-review.service
        sudo journalctl -u xiaoqi-review -n 50

## 7. 日志与状态

    journalctl -u xiaoqi -f              # 后端日志（含 LLM 调用与错误）
    journalctl -u xiaoqi-backup -n 50    # 备份任务日志
    journalctl -u xiaoqi-review -n 50    # 夜间复核日志
    journalctl -u nginx -n 50            # nginx 服务日志
    tail -f /var/log/nginx/error.log     # nginx 错误（502/504 等）
    systemctl status xiaoqi nginx
    ps -o user,cmd -C uvicorn            # 确认应用进程用户
    free -h; df -h; ss -ltnp | grep 8000

## 8. 安全组 IP 变更

- 22 端口只对本人 IP 开放：家里/公司网络 IP 变了，root SSH 会超时，需要到云控制台把安全组里 22 的源 IP 改成新 IP。
- WEB_PORT 需要对公网开放（演示用）；若不希望公开，可临时收回，但不影响服务器本机。
- 不要为了图方便把 22 放开到 0.0.0.0/0。
- 演示/试用账号：公网服务器上的 demo 类账号必须使用随机生成的高强度密码（与 DEMO_PASSWORD 同等强度），
  禁止 8 位纯数字等弱口令；如不希望公开，不要使用真实感的企业名称/税号等资料（红队演练 FIX-5）。

## 9. 内存注意事项（服务器 1.8GB）

- xiaoqi.service 设置了 MemoryMax=1G；nginx、系统与备份任务共用剩余内存，并已有 2GB swap 兜底。
- 若出现 OOM：可用 `journalctl -k | tail -50` 查看内核日志，或检查同机其他高内存服务并临时调低并发。

## 10. 旧站点配置的恢复方法

bootstrap 只把旧站点配置改名禁用（nginx 只加载 *.conf），不删除；真实文件名来自 deploy.env 的 LEGACY_NGINX_CONF：

    # 在仓库根目录读取配置（不会打印其他变量）
    source deploy/deploy.env
    ls /etc/nginx/conf.d/"$LEGACY_NGINX_CONF".disabled-*

    # 恢复（把文件名中的 YYYYMMDD 换成实际日期）
    sudo mv /etc/nginx/conf.d/"$LEGACY_NGINX_CONF".disabled-YYYYMMDD /etc/nginx/conf.d/"$LEGACY_NGINX_CONF"
    sudo nginx -t && sudo systemctl reload nginx

旧站点若监听 80、本站在 WEB_PORT，二者可以共存。若不想恢复，保持改名状态即可。

## 11. bootstrap 幂等说明

bootstrap 可安全重复执行：swap 已存在则跳过；dnf/uv/venv 已存在则跳过；venv 目录先用 install -d 建好并 chown、
已有效 venv 不会被删除；uv 镜像文件内容相同则跳过；requirements 同步可重复执行；
代码目录 chmod a+rX、data/backups/venv 的 chown 幂等；nginx 配置每次按模板重写（端口变更后 reload 生效）；
旧站点配置改名当天只做一次；systemd unit 每次按模板重新替换 __DEPLOY_USER__ 安装；
config/xiaoqi.env 已存在则**不会覆盖**（保护 QWEN_API_KEY 等），但仍会校正 owner/600；
首次升级会把旧的 app/backend/.env 迁移到 config/xiaoqi.env 并清理历史版本里的 .env 残留；服务 enable --now 幂等。

## 12. 常见问题

- /api/health 不通：journalctl -u xiaoqi -n 100；确认 /srv/xiaoqi/config/xiaoqi.env 中 JWT_SECRET 非空
  （缺失会拒绝启动）、QWEN_API_KEY 已填；ss -ltnp | grep 8000 看端口是否被占；
  确认 /srv/xiaoqi/data 归属应用服务用户。
- 服务启动报 Permission denied：检查代码目录是否可读（bootstrap/release 会 chmod -R a+rX）、数据目录 owner。
- 首页 502：nginx 正常但后端未起，或重启失败；看 journalctl。
- SSH/rsync 失败：DEPLOY_SSH_USER 必须是 root、DEPLOY_HOST 正确，或安全组 22 未放行当前 IP。
- 依赖下载很慢/卡住：bootstrap 默认使用阿里云 PyPI 镜像（~/.config/uv/uv.toml）；如需关闭，把 bootstrap.sh 顶部
  PYPI_MIRROR 改成空字符串后重跑 bootstrap（或手工删除该文件），release/rollback 不会重新写；lock 文件带 hash，镜像同样校验哈希。
- 首次上传报服务器缺少 rsync：upload.sh 会自动 dnf install -y rsync；若失败，按提示在服务器手工执行
  dnf install -y rsync 后重试（bootstrap 也会安装 rsync）。
- uv pip sync 在服务器失败（Linux 3.15 无 wheel）：按 D11 Part C 回退 Python 3.11 +
  requirements-py311.lock（先在 Mac 上用 3.11 跑全量测试），并在第 13 节记录。
- 上传 10MB 成功、11MB 被拒：Nginx client_max_body_size 12m + 后端 10MB 校验共同保证。
- 端口打不开：确认 WEB_PORT 不是浏览器禁用端口、安全组已放行、nginx 正在监听。
- 上传清单不对：可先运行 bash deploy/upload.sh --list 查看将上传的相对路径（不会打印文件内容）。

## 13. 部署路线记录

- 当前：Python 3.15（uv，requirements.lock）。
- 若回退：在此记录回退原因、使用的 Python 版本与 lock 文件（requirements-py311.lock）。

## 14. 运维清理（admin_ops.py）

`backend/scripts/admin_ops.py` 用于清理演练/测试数据或锁定账号。**所有子命令默认 dry-run（只打印计数和 id，不修改任何数据/文件）；确认输出后再加 `--apply`**。工具不会打印用户名、文件名、发票内容、密码或哈希。

### 先备份（以应用服务用户运行，避免 SQLite 日志文件属主变成 root）

    sudo runuser -u <DEPLOY_USER> -- sqlite3 /srv/xiaoqi/data/app.db ".backup /srv/xiaoqi/backups/app-ops-YYYYMMDD.db"
    sudo chmod 600 /srv/xiaoqi/backups/app-ops-YYYYMMDD.db

### 运行方式（先 dry-run，确认后再 `--apply`）

    sudo runuser -u <DEPLOY_USER> -- /srv/xiaoqi/venv/bin/python /srv/xiaoqi/app/backend/scripts/admin_ops.py \
      --db /srv/xiaoqi/data/app.db --uploads-dir /srv/xiaoqi/data/uploads \
      lock-user <username>

    # 核对 dry-run 输出后，重复同一命令并追加：
    # --apply

子命令：

- `lock-user <username>`：用随机生成、只在内存中存在的密文替换密码哈希，使登录失效；企业、台账、会话等数据全部保留，随机密文不打印/不保存。
- `reset-password <username>`：新密码只从 `NEW_PASSWORD` 环境变量或隐藏提示读取（**不接受命令行参数**）；规则与注册相同（至少 10 位、非纯数字、非单一重复字符、非常见弱密码）。
- `delete-user <username>`：删除用户、其企业和该企业全部数据（消息、会话、台账、体检报告、申报记录、发票行）及发票原件/预览/缩略图。
- `delete-unreferenced-files --company-id <N> [--older-than-days D]`：删除该企业未被任何台账引用的发票行和文件；可按创建天数过滤。
- `delete-conversations --company-id <N> --ids 11,12,13`：删除该企业指定会话及其消息；任一 id 不存在或属于其他企业时整单拒绝、不修改。

如果上传目录或数据库操作失败，工具会回滚本次数据库事务，且文件只在数据库提交成功后才删除。

### 恢复备份（出问题时）

    sudo systemctl stop xiaoqi
    sudo runuser -u <DEPLOY_USER> -- cp /srv/xiaoqi/backups/app-ops-YYYYMMDD.db /srv/xiaoqi/data/app.db
    # 如也需要恢复上传文件：
    sudo runuser -u <DEPLOY_USER> -- tar -xzf /srv/xiaoqi/backups/uploads-YYYYMMDD.tar.gz -C /srv/xiaoqi/data
    sudo systemctl start xiaoqi
