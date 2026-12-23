# Запуск GEPA Prompt Studio — локальное приложение на этом компьютере.
# Слушает ТОЛЬКО 127.0.0.1 (не доступно из сети). Публичный деплой не входит.
#
# Использование (PowerShell):
#   powershell -ExecutionPolicy Bypass -File scripts\start_studio.ps1          # обычный режим
#   powershell -ExecutionPolicy Bypass -File scripts\start_studio.ps1 -Demo    # деморежим (без ключей)
#   powershell -ExecutionPolicy Bypass -File scripts\start_studio.ps1 -Port 9000
param(
    [int]$Port = 8765,
    [switch]$Demo
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectDir

$Python = Join-Path $ProjectDir ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Host "ОШИБКА: не найден Python виртуального окружения:" -ForegroundColor Red
    Write-Host ("  " + $Python)
    Write-Host "Установите окружение по README.md (раздел «Установка для разработки на Windows»):"
    Write-Host '  uv venv .venv --python 3.12'
    Write-Host '  uv pip install --python .venv\Scripts\python.exe -e ".[dev]"'
    exit 1
}

Write-Host ""
Write-Host "GEPA Prompt Studio — локальный запуск" -ForegroundColor Cyan
Write-Host ("Адрес интерфейса: http://127.0.0.1:" + $Port + "/")
if ($Demo) {
    Write-Host "Режим: ДЕМОНСТРАЦИОННЫЙ — модели подменены, ключи и внешние вызовы не нужны." -ForegroundColor Yellow
} else {
    Write-Host "Режим: обычный. Ключи провайдеров не запрашиваются автоматически." -ForegroundColor Gray
    Write-Host "Живые вызовы моделей в этой сборке отключены до отдельного решения владельца." -ForegroundColor Gray
}
Write-Host "Остановка: Ctrl+C в этом окне (или закрыть окно)."
Write-Host ""

$AppArgs = @("-m", "gepa_studio.app", "--port", "$Port")
if ($Demo) { $AppArgs += "--demo" }

& $Python @AppArgs
