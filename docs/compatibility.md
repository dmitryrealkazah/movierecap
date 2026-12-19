# A02 — совместимость Windows

Целевая среда: Windows x64, RTX 4070 Ti, Python 3.11. Номер реально установленной версии Resolve Studio ещё не подтверждён. Проверки ниже различают заявленную совместимость, запуск инструмента и фактический обмен проектом.

| Область | Основание и решение | Проверка на ПК |
|---|---|---|
| Resolve Studio | Ориентир — [стабильный выпуск Resolve Studio](https://www.blackmagicdesign.com/api/support/latest-stable-version/davinci-resolve-studio), при проработке 21.2.2 build 9. [Матрица кодеков Resolve 21.1 для Windows](https://documents.blackmagicdesign.com/SupportNotes/DaVinci_Resolve_21_Supported_Codec_List.pdf#page=8) описывает DNxHR в MOV/MXF, WAV PCM и ограничения H.264/HEVC. Для несовместимого исходника проверить MOV/DNxHR SQ, звук PCM 16 бит 48 кГц. | Записать версию из Help → About, проверить пробой MKV и MOV, включая выбранную дорожку и смещение `start_time`. A1 передавать отдельными WAV. Для A2 при необходимости извлечь выбранную дорожку в синхронный WAV без ослабления. |
| Монтажный XML | [Руководство Resolve 21.1](https://documents.blackmagicdesign.com/UserManuals/DaVinci_Resolve_21.1_Reference_Manual.pdf#page=506) подтверждает импорт FCP 7 XML. Использовать [xmeml v5](https://developer.apple.com/library/archive/documentation/AppleApplications/Reference/FinalCutPro_XML/VersionsoftheInterchangeFormat/VersionsoftheInterchangeFormat.html). Для `24000/1001`: `timebase=24`, `ntsc=TRUE` ([правила Apple](https://developer.apple.com/library/archive/documentation/AppleApplications/Reference/FinalCutPro_XML/FrameRate/FrameRate.html)). | File → Import Timeline. Сверить первый и последний кадры, дробную частоту, source timecode и локальный `file:` URL с процентным экранированием. Перенести пакет без фильма и проверить повторную привязку. |
| V1/A2 и уровень | [В таблице Resolve](https://documents.blackmagicdesign.com/UserManuals/DaVinci_Resolve_21.1_Reference_Manual.pdf#page=469) для FCP 7 XML указан Linked Clip Audio. Это не гарантирует импорт связи с отдельным WAV и применение уровня. [Спецификация Apple](https://developer.apple.com/library/archive/documentation/AppleApplications/Reference/FinalCutPro_XML/Topics/Topics.html): `linkclipref`, линейный gain для Audio Levels. | В C05 сравнить встроенный звук и отдельный WAV, сдвинуть/подрезать V1, проверить A2 и неизменность A1. Проверить пробный уровень −12 дБ и тишину под заглушкой. Если перенос не работает, документировать Link Clips и уровень A2 в Fairlight Mixer. |
| Кодирование H.264 | [FFmpeg](https://ffmpeg.org/download.html) со сборкой `h264_nvenc` и `libx264`. [NVIDIA, запуск FFmpeg с NVENC](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.0/ffmpeg-with-nvidia-gpu/index.html#basic-testing). Программный запасной вариант: `libx264 -preset medium -crf 20`; звук AAC. | Проверить не только `-encoders`, но и запуск кодирования. Для C03 сверить параметры MP4 через ffprobe и границы с монтажом с допуском в один кадр. |
| faster-whisper | Кандидат: [faster-whisper 1.2.1](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/requirements.txt) + [CTranslate2 4.9.4](https://github.com/OpenNMT/CTranslate2/blob/v4.9.4/python/tools/prepare_build_environment_windows.sh). Скрипт Windows для 4.9.4 указывает CUDA 12.8.1 и `WITH_CUDNN=OFF`; [4.6.1](https://github.com/OpenNMT/CTranslate2/blob/v4.6.1/python/tools/prepare_build_environment_windows.sh) — CUDA 12.4 и cuDNN 9.1 с `WITH_CUDNN=ON`. Проверить фактическую совместимость до фиксации группы зависимостей. | На русском WAV прогнать `large-v3` с `cuda/float16` и `cpu/int8` на одних весах. Проверить текст и метки слов. `nvidia-smi` и DLL в `PATH` не подтверждают рабочий CUDA inference. |
| Отдельный сервер зрения | [CUDA-сборка llama.cpp](https://github.com/ggml-org/llama.cpp/blob/master/docs/build.md#cuda), [параметры llama-server](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md). Qwen3-VL требует GGUF и соответствующий `--mmproj`. | Записать версию, проверить `--list-devices`, подтверждение переноса слоёв на GPU и обработку PNG. Работа Strata этот тест не заменяет. |

## Короткие проверки PowerShell

На Windows с драйвером NVIDIA 610.88 оба кодировщика уже успешно выполнили тест ниже. Использовалась временная Windows-сборка FFmpeg BtbN `N-130314-g0fdbea2f63-20261219`. На этом же бинарнике тестовая конвертация MKV в MOV дала DNxHR SQ 1920×1080 при `24000/1001` и PCM 16 бит 48 кГц, что подтверждено ffprobe. Постоянная установка FFmpeg и импорт в Resolve ещё не проверены.

```powershell
ffmpeg -version
ffprobe -v error -show_format -show_streams -of json "source.mkv"
foreach ($encoder in 'libx264', 'h264_nvenc') {
    ffmpeg -hide_banner -v error -f lavfi -i "testsrc2=size=1920x1080:rate=24000/1001" -t 2 -c:v $encoder -pix_fmt yuv420p -f null -
    "$encoder exit=$LASTEXITCODE"
}
```

Для E01, после установки движка и скачивания `large-v3`, в том же окружении Python:

```powershell
where.exe cublas64_12.dll
where.exe cudnn64_9.dll
$env:MODEL = 'D:\models\faster-whisper-large-v3'
$env:AUDIO = 'D:\pilot\ru-sample.wav'
foreach ($mode in 'cuda,float16', 'cpu,int8') {
    python -c "import os,sys; from faster_whisper import WhisperModel; d,t=sys.argv[1].split(','); m=WhisperModel(os.environ['MODEL'],device=d,compute_type=t,local_files_only=True); s,_=m.transcribe(os.environ['AUDIO'],language='ru',task='transcribe',word_timestamps=True); w=[(x.start,x.end,x.word) for y in s for x in (y.words or [])]; assert w, 'no word timestamps'; print(d,t,w[:8])" $mode
}
```

Версии, фактическое состояние кодировщиков и результаты импорта обоих XML-пакетов записать в `docs/pilot.md` при прохождении C05. Уровень A2 и связь V1/A2 проверять отдельно.

## B04 — предварительная проверка видеоплеера

Qt Multimedia (PySide6 6.12.1) открыл синтетический MKV с H.264 и двумя PCM-дорожками в нативном Windows и WSL: получил видеокадр 640×360 после перехода к третьей секунде и выбрал русскую дорожку с индексом 1 среди аудиодорожек (индекс потока 2 в FFmpeg). Это проверка программного воспроизведения через Qt, а не прослушивание на звуковом устройстве.

На минимальном Debian/WSL для загрузки Qt Multimedia потребовались системные `libva-drm2`, `libva2` и `libpulse0` с их зависимостями. При запуске без GUI эти библиотеки не нужны.

## C02 — проверка пакетов до импорта

Оба `timeline.xml`, созданные на синтетическом проекте (рабочий и переносимый),
проверены по [официальной Apple DTD v5](https://developer.apple.com/library/archive/documentation/AppleApplications/Reference/FinalCutPro_XML/DTD/DTD.html).
Проверены состав дорожек, точки входа и выхода, исходный таймкод, дробная
частота `24000/1001`, кодирование кириллицы и пробелов в путях. Назначение
A1 и A2 определяется порядком дорожек: элемент `name` внутри `track` не
допускается DTD. Имя отдельного дубля сохраняется у клипа.

Для теста переносимости пакет перемещён в другую папку, исходный файл стал
недоступен, все медиа из XML нашлись внутри перемещённого пакета. В самом
Resolve после переноса нужно выполнить перепривязку. Интерпретация связей
V1/A2, регулируемого уровня A2 и UNC-ссылок в Resolve остаётся проверкой C05.
