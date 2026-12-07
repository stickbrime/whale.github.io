#!/usr/bin/env bash
# One-command production deploy for the WeChat Pay integration.
# Run from the repository root: bash deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

echo "==> 1/5 检查支付配置 (.env)"
touch .env
if ! grep -q '^YUNGOUOS_WX_KEY=.\+' .env 2>/dev/null; then
  read -rsp "微信支付商户号 mch_id: " MCH; echo
  read -rsp "商户密钥 key: " KEY; echo
  # Drop empty or duplicated entries so python-dotenv reads the value we append.
  sed -i '/^YUNGOUOS_WX_MCH_ID=/d;/^YUNGOUOS_WX_KEY=/d;/^YUNGOUOS_NOTIFY_URL=/d' .env
  printf 'YUNGOUOS_WX_MCH_ID=%s\nYUNGOUOS_WX_KEY=%s\nYUNGOUOS_NOTIFY_URL=https://whalecoffeeshop.cloud/api/v1/payments/wechat/notify\n' "$MCH" "$KEY" >> .env
  unset MCH KEY
  chmod 600 .env
fi

echo "==> 2/5 安装 / 更新 Python 依赖"
if [ ! -x .venv/bin/uvicorn ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt

echo "==> 3/5 重启后端"
./start-backend.sh

echo "==> 4/5 构建前端"
if [ -d frontend ]; then
  ( cd frontend && npm install --silent && npm run build )
fi

echo "==> 5/5 重载 nginx"
if command -v nginx >/dev/null 2>&1; then
  if [ "$(id -u)" -eq 0 ]; then
    nginx -t && nginx -s reload
  else
    sudo nginx -t && sudo nginx -s reload
  fi
fi

sleep 2
echo "==> 验证"
curl -s http://127.0.0.1:8002/health; echo
curl -s -o /dev/null -w 'payment route: %{http_code}\n' -X POST http://127.0.0.1:8002/api/v1/payments/wechat/orders/1
echo "部署完成"
