# 构建 Fathom 单文件 exe（需要 pip install pyinstaller）
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# exe 版本信息：从 version.py 读，避免再抄一份（抄了必忘）
$verLine = Select-String -Path (Join-Path $PSScriptRoot "version.py") -Pattern 'VERSION\s*=\s*"([^"]+)"'
$ver = $verLine.Matches[0].Groups[1].Value
$p = $ver.Split(".")
$vfile = @"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($($p[0]),$($p[1]),$($p[2]),0),
                    prodvers=($($p[0]),$($p[1]),$($p[2]),0),
                    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0,0)),
  kids=[StringFileInfo([StringTable('080404b0', [
          StringStruct('FileDescription','Fathom 个人简报'),
          StringStruct('FileVersion','$ver'),
          StringStruct('InternalName','Fathom'),
          StringStruct('OriginalFilename','Fathom.exe'),
          StringStruct('ProductName','Fathom'),
          StringStruct('ProductVersion','$ver')])]),
        VarFileInfo([VarStruct('Translation',[2052,1200])])]
)
"@
Set-Content -Path "$env:TEMP\fathom_version.txt" -Value $vfile -Encoding utf8

python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name Fathom `
  --icon web/icon.ico `
--version-file "$env:TEMP\fathom_version.txt" `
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
