# MovieRecap Studio

Локальное приложение для подготовки авторских пересказов фильмов и передачи чернового монтажа в DaVinci Resolve Studio. Целевая система — Windows x64. Ядро и автоматические проверки можно запускать в WSL/Linux.

## Linux / WSL

Установите [uv](https://docs.astral.sh/uv/getting-started/installation/). Он подберёт Python 3.11 согласно `.python-version`. Следующие команды не требуют Qt или моделей:

```bash
uv sync --frozen
uv run movierecap doctor
uv run pytest
uv run ruff check
```

Для проверки интерфейса в графическом сеансе: `uv run --extra gui movierecap`.

## Windows

В PowerShell установите `uv` через `winget install --id astral-sh.uv --exact`, затем откройте новый PowerShell в корне репозитория:

```powershell
.\run.bat doctor
.\run.bat
```

`run.bat` использует `.venv-win`, чтобы не затронуть окружение `.venv` в WSL. Для запуска тестов напрямую задайте в PowerShell `$env:UV_PROJECT_ENVIRONMENT = '.venv-win'` и запустите `uv run pytest`.

Установите отдельную сборку [FFmpeg](https://ffmpeg.org/download.html), которая содержит `ffmpeg`, `ffprobe`, фильтр `drawtext` и кодировщик `libx264`. Добавьте её в `PATH` Windows или Linux соответственно. Диагностика показывает доступность компонентов; запуск Qt и ядра их не требует.

## Синтетический проект

```bash
uv run movierecap demo "demo/Проверка склеек"
```

В Windows запустите `.\run.bat demo "D:\MovieRecap\Проверка склеек"`, заменив `D:` на свой локальный диск. Код можно запускать из репозитория в WSL, но папку проекта SQLite для нативного запуска Windows храните на локальном диске Windows: на `\\wsl.localhost\…` запись базы может не работать.

Целевая папка должна быть новой. В ней появятся SQLite-проект, Markdown, 12-секундный фильм с номером кадра и двумя аудиодорожками и три WAV-дубля. В дублях синтетические тоны: они проверяют форматы и время, но не распознавание речи.
