#!/bin/bash
# ============================================================
# 驿递通 — NUC 一键部署脚本
# 快递站点智能客服助手
# 使用方式：
#   首次部署: sudo bash deploy.sh
#   更新代码: sudo bash deploy.sh update
# ============================================================
set -e

# ── 配置 ──
INSTALL_DIR="/opt/yiditong"
SERVICE_NAME="yiditong"
SERVICE_PORT=8085
NGINX_PORT=80

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m'

log()  { echo -e "${GREEN}[✓]${NC} $1"; }
warn() { echo -e "${YELLOW}[!]${NC} $1"; }
err()  { echo -e "${RED}[✗]${NC} $1"; }
info() { echo -e "${BLUE}[i]${NC} $1"; }

echo ""
echo "=============================================="
echo "  驿递通 v1.0.0 — 一键部署"
echo "  快递站点智能客服助手"
echo "=============================================="
echo ""

# ── 检查 root ──
if [ "$EUID" -ne 0 ]; then
    err "请以 root 身份运行: sudo bash deploy.sh"
    exit 1
fi

# ── 检查网络 ──
info "检查网络连接..."
if ! ping -c 1 -W 3 114.114.114.114 > /dev/null 2>&1; then
    warn "网络不可达，请检查网线连接"
fi

# ── 选择模式 ──
MODE="${1:-install}"

case "$MODE" in
    install)
        # ──────────────────────────────────────
        # Step 1: 系统依赖
        # ──────────────────────────────────────
        info "Step 1/5: 安装系统依赖..."
        apt-get update -qq
        apt-get install -y -qq python3 python3-pip python3-venv nginx curl wget > /dev/null 2>&1
        log "系统依赖安装完成"

        # ──────────────────────────────────────
        # Step 2: 创建项目目录
        # ──────────────────────────────────────
        info "Step 2/5: 部署项目文件..."
        mkdir -p "$INSTALL_DIR"
        mkdir -p "$INSTALL_DIR/data"
        mkdir -p "$INSTALL_DIR/logs"

        # 复制当前目录下的所有文件（安装脚本所在目录）
        SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
        if [ "$SCRIPT_DIR" != "$INSTALL_DIR" ]; then
            cp -r "$SCRIPT_DIR"/main.py "$SCRIPT_DIR"/logistics "$SCRIPT_DIR"/static "$SCRIPT_DIR"/requirements.txt "$INSTALL_DIR/" 2>/dev/null || true
        fi
        log "项目文件已部署到 $INSTALL_DIR"

        # ──────────────────────────────────────
        # Step 3: Python 虚拟环境
        # ──────────────────────────────────────
        info "Step 3/5: 安装 Python 依赖..."
        cd "$INSTALL_DIR"
        python3 -m venv .venv
        source .venv/bin/activate
        pip install -r requirements.txt -q > /dev/null 2>&1
        log "Python 依赖安装完成"

        # ──────────────────────────────────────
        # Step 4: 配置环境变量
        # ──────────────────────────────────────
        info "Step 4/5: 配置环境变量..."
        if [ ! -f "$INSTALL_DIR/.env" ]; then
            if [ -f "$SCRIPT_DIR/.env" ]; then
                cp "$SCRIPT_DIR/.env" "$INSTALL_DIR/.env"
                log "已使用预配置的 .env 文件"
            else
                cp "$INSTALL_DIR/.env.example" "$INSTALL_DIR/.env"
                warn "请编辑 $INSTALL_DIR/.env 填入极兔和飞书凭证"
                warn "然后运行: sudo systemctl restart yiditong"
            fi
        else
            log ".env 文件已存在，跳过"
        fi

        # ──────────────────────────────────────
        # Step 5: systemd 服务 + Nginx
        # ──────────────────────────────────────
        info "Step 5/5: 配置系统服务..."

        # systemd
        cat > /etc/systemd/system/$SERVICE_NAME.service << 'SERVICEFILE'
[Unit]
Description=驿递通 — 快递站点智能客服助手
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=__INSTALL_DIR__
EnvironmentFile=__INSTALL_DIR__/.env
ExecStart=__INSTALL_DIR__/.venv/bin/python3 __INSTALL_DIR__/main.py
Restart=always
RestartSec=5
StandardOutput=append:__INSTALL_DIR__/logs/access.log
StandardError=append:__INSTALL_DIR__/logs/error.log

[Install]
WantedBy=multi-user.target
SERVICEFILE
        sed -i "s|__INSTALL_DIR__|$INSTALL_DIR|g" /etc/systemd/system/$SERVICE_NAME.service

        # Nginx 反向代理（80 → 8085）
        cat > /etc/nginx/sites-available/$SERVICE_NAME << 'NGINXFILE'
server {
    listen 80;
    server_name _;

    client_max_body_size 10M;

    location / {
        proxy_pass http://127.0.0.1:__PORT__;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

        # SSE / 长连接
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_buffering off;
        proxy_cache off;
    }

    location /health {
        proxy_pass http://127.0.0.1:__PORT__;
    }
}
NGINXFILE
        sed -i "s|__PORT__|$SERVICE_PORT|g" /etc/nginx/sites-available/$SERVICE_NAME

        # 启用站点
        ln -sf /etc/nginx/sites-available/$SERVICE_NAME /etc/nginx/sites-enabled/ 2>/dev/null || true
        rm -f /etc/nginx/sites-enabled/default 2>/dev/null || true

        # 测试并重启 Nginx
        nginx -t > /dev/null 2>&1 || true

        # ──────────────────────────────────────
        # 启动服务
        # ──────────────────────────────────────
        systemctl daemon-reload
        systemctl enable $SERVICE_NAME > /dev/null 2>&1
        systemctl restart $SERVICE_NAME
        systemctl restart nginx

        # ──────────────────────────────────────
        # 完成
        # ──────────────────────────────────────
        echo ""
        echo "=============================================="
        echo -e "  ${GREEN}驿递通 部署完成！${NC}"
        echo "=============================================="
        echo ""
        echo -e "  服务状态: $(systemctl is-active $SERVICE_NAME)"
        echo -e "  Nginx状态: $(systemctl is-active nginx)"
        echo ""
        echo -e "  本地访问: http://localhost/health"
        echo -e "  IP访问:   http://$(hostname -I | awk '{print $1}')/health"
        echo ""
        echo -e "  配置编辑: nano $INSTALL_DIR/.env"
        echo -e "  日志查看: journalctl -u $SERVICE_NAME -f"
        echo -e "  重启服务: sudo systemctl restart $SERVICE_NAME"
        echo ""
        echo -e "  ${YELLOW}下一步：${NC}"
        echo -e "  1. 编辑 $INSTALL_DIR/.env 填入极兔和飞书凭证"
        echo -e "  2. sudo systemctl restart $SERVICE_NAME"
        echo -e "  3. 在飞书开放平台配置事件回调地址:"
        echo -e "     http://$(hostname -I | awk '{print $1}')/feishu/event"
        echo -e "  4. 在极兔开放平台配置拦截回传地址:"
        echo -e "     http://$(hostname -I | awk '{print $1}')/callback/intercept-feedback"
        echo ""
        ;;

    update)
        # ──────────────────────────────────────
        # 更新模式
        # ──────────────────────────────────────
        info "更新驿递通..."
        SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

        # 保留 .env
        if [ -f "$INSTALL_DIR/.env" ]; then
            cp "$INSTALL_DIR/.env" /tmp/yiditong_env_backup
        fi

        # 更新代码（不覆盖 data/ 和 logs/）
        cp -r "$SCRIPT_DIR"/main.py "$SCRIPT_DIR"/logistics "$SCRIPT_DIR"/static "$INSTALL_DIR/"
        cp "$SCRIPT_DIR"/requirements.txt "$INSTALL_DIR/"

        # 恢复 .env
        if [ -f /tmp/yiditong_env_backup ]; then
            mv /tmp/yiditong_env_backup "$INSTALL_DIR/.env"
        fi

        # 更新依赖
        source "$INSTALL_DIR/.venv/bin/activate"
        pip install -r "$INSTALL_DIR/requirements.txt" -q > /dev/null 2>&1

        systemctl restart $SERVICE_NAME
        log "驿递通已更新并重启"
        ;;

    status)
        systemctl status $SERVICE_NAME --no-pager -l
        ;;

    *)
        echo "用法: sudo bash deploy.sh [install|update|status]"
        ;;
esac
