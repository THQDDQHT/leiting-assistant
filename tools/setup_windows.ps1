# Windows 一键初始化脚本（回家后在 PowerShell 运行）
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "=== 1. 初始化 Python 虚拟环境 (.venv) ===" -ForegroundColor Cyan
if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv venv .venv --python 3.12
    uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"
} else {
    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
}

Write-Host "=== 2. 下载中文 PaddleOCR 模型（MaaCommonAssets） ===" -ForegroundColor Cyan
$OcrDir = Join-Path $Root "assets\resource\model\ocr"
$HasModel = Test-Path (Join-Path $OcrDir "rec.onnx")
if (-not $HasModel) {
    $TempAssets = Join-Path $env:TEMP "MaaCommonAssets_ocr_tmp"
    if (Test-Path $TempAssets) { Remove-Item -Recurse -Force $TempAssets }
    git clone --depth 1 --filter=blob:none --sparse https://github.com/MaaXYZ/MaaCommonAssets.git $TempAssets
    Push-Location $TempAssets
    git sparse-checkout set OCR/ppocr_v5/zh_cn
    Pop-Location
    $SrcDir = Join-Path $TempAssets "OCR\ppocr_v5\zh_cn"
    if (-not (Test-Path $SrcDir)) {
        Push-Location $TempAssets
        git sparse-checkout set OCR/ppocr_v4/zh_cn
        Pop-Location
        $SrcDir = Join-Path $TempAssets "OCR\ppocr_v4\zh_cn"
    }
    if (Test-Path $SrcDir) {
        New-Item -ItemType Directory -Force -Path $OcrDir | Out-Null
        Copy-Item -Path (Join-Path $SrcDir "*") -Destination $OcrDir -Recurse -Force
        Write-Host "OCR 模型已安装到 $OcrDir" -ForegroundColor Green
    } else {
        Write-Warning "未能自动定位 OCR 模型目录，请手动从 MaaXYZ/MaaCommonAssets 复制到 $OcrDir"
    }
    Remove-Item -Recurse -Force $TempAssets -ErrorAction SilentlyContinue
} else {
    Write-Host "检测到已有 OCR 模型，跳过下载。" -ForegroundColor Green
}

Write-Host "=== 3. 运行项目 Schema 校验与单元测试 ===" -ForegroundColor Cyan
.\.venv\Scripts\python.exe tools\check_project.py
.\.venv\Scripts\python.exe -m pytest -q

Write-Host "`n初始化完成！下一步请打开 MuMu 12（竖屏 720x1280, DPI 240）并执行：" -ForegroundColor Green
Write-Host "  .\.venv\Scripts\python.exe tools\mumu_probe.py"
