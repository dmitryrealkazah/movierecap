@echo off
setlocal
pushd "%~dp0" || exit /b 1
where uv >nul 2>nul
if errorlevel 1 (
    echo uv was not found. See README.md for setup. 1>&2
    popd
    exit /b 1
)
if not defined UV_PROJECT_ENVIRONMENT set "UV_PROJECT_ENVIRONMENT=.venv-win"
if /i "%~1"=="doctor" (
    uv run --frozen movierecap %*
) else if /i "%~1"=="demo" (
    uv run --frozen movierecap %*
) else if /i "%~1"=="timeline" (
    uv run --frozen movierecap %*
) else if /i "%~1"=="export-resolve" (
    uv run --frozen movierecap %*
) else (
    uv run --frozen --extra gui movierecap %*
)
set "result=%errorlevel%"
popd
exit /b %result%
