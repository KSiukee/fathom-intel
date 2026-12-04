# 构建 Fathom 单文件 exe（需要 pip install pyinstaller）
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name Fathom `
  --icon web/icon.ico `
  --add-data "web;web" `
  --add-data "sources.json;." `
  --add-data "topics.json;." `
  --add-data "profiles;profiles" `
  --add-data "config.example.json;." `
  --hidden-import intel `
  --hidden-import deepen `
  --hidden-import tts `
  --hidden-import ledger `
  --hidden-import agent `
  gui.py

Copy-Item config.example.json dist\config.example.json -Force
Write-Host ""
Write-Host "构建完成：dist\Fathom.exe"
Write-Host "首次使用：把 config.example.json 复制为 config.json（与 exe 同目录），填 key 或本地模型路径。"
