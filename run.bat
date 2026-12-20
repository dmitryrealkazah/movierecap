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
set "gui=--extra gui"
for %%C in (doctor demo timeline export-resolve render-preview -h --help) do (
    if /i "%~1"=="%%C" set "gui="
)
uv run --frozen %gui% movierecap %*
set "result=%errorlevel%"
popd
exit /b %result%
