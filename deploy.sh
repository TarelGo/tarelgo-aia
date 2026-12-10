#!/bin/bash
echo "🚀 Code updating..."
git pull origin main

echo "📦 Requirements updating..."
source .venv/bin/activate
pip install -r requirements.txt

echo "🔄 Service restarting..."
sudo systemctl restart tarelgo-aia

echo "✅ Done!"