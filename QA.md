# Проверки AutoPilot Studio

Целевая среда `QA-01` — CPython 3.14.11 x64 и Rust 1.99.0. Точные версии в [.python-version](.python-version), [rust-toolchain.toml](rust-toolchain.toml) и [requirements-qa.txt](requirements-qa.txt). [Windows CI](.github/workflows/windows-ci.yml) выполняет проверки отдельными заданиями Python и Rust на Windows Server 2025 x64. Он сохраняет отчёты покрытия XML и LCOV в артефактах запуска.

## Python

Из корня репозитория в PowerShell. Если Python 3.14 установлен отдельно, для создания venv можно вызвать его `python.exe` по полному пути.

```powershell
pymanager install 3.14.11
pymanager exec -V:3.14.11 -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python --version
& $python -m pip install --only-binary=:all: -r requirements-qa.txt
& $python -m pip check
& $python -m ruff format --check src tests
& $python -m ruff check src tests
& $python -m mypy
$env:PYTHONPATH = 'src'
& $python -m coverage run -m unittest discover -s tests -v
& $python -m coverage xml -o artifacts/python-coverage.xml
& $python -m coverage report
& $python -m coverage report --include='*/contracts.py' --fail-under=95
& $python -m coverage report --include='*/ipc.py' --fail-under=95
& $python -m coverage report --include='*/windows.py' --fail-under=95
& $python -m coverage report --include='*/_win32.py' --fail-under=95
Remove-Item Env:PYTHONPATH
```

Для прогона без покрытия используйте `& $python -B -m unittest discover -s tests -v` при `PYTHONPATH=src`. При ненулевом коде выхода остановите последовательность и устраните причину.

Сборка wheel и проверка импорта из установленного пакета в отдельном окружении:

```powershell
& $python -m pip wheel --no-build-isolation --no-deps --wheel-dir dist .
& $python -m venv .venv/wheel-smoke
$wheel = Get-ChildItem dist/autopilot_studio-*.whl
& .\.venv\wheel-smoke\Scripts\python.exe -m pip install --no-deps $wheel.FullName
& .\.venv\wheel-smoke\Scripts\python.exe -I -c "from autopilot_studio import contracts, ipc; print(ipc.VERSION)"
```

## Rust

Для PLUG-01 выполните `cargo fmt --manifest-path rust/Cargo.toml --all -- --check` и `cargo test --manifest-path rust/Cargo.toml --workspace --locked --offline`. Сборка DLL приведена в [документации SDK](examples/plugins/README.md). Для проверки отрицательных сценариев соберите вторую копию примера с `--features isolation-probe`.

Для конфигурации CI установите Rust через [rustup](https://rustup.rs/) для `x86_64-pc-windows-msvc` с линкером и SDK из Visual Studio Build Tools. Версию и компоненты Rust выбирает `rust-toolchain.toml`. Добавьте [cargo-llvm-cov 0.9.4](https://github.com/taiki-e/cargo-llvm-cov/releases/tag/v0.9.4) в PATH. Контрольная сумма Windows x64 архива указана в workflow.

```powershell
Push-Location rust
try {
    cargo fmt --all -- --check
    cargo clippy --locked --all-targets -- -D warnings
    cargo build --locked
    cargo test --locked
    New-Item -ItemType Directory -Force ../artifacts | Out-Null
    cargo llvm-cov --locked --lcov --output-path ../artifacts/rust-coverage.lcov --fail-under-lines 90 --fail-under-file-lines 95
    cargo llvm-cov report --fail-under-lines 90 --fail-under-file-lines 95
} finally {
    Pop-Location
}
```

`autopilot-qa-smoke` — неопубликуемый тестовый crate без сторонних библиотек. Он проверяет сборку и чтение размера IPC-кадра по общей синтетической [фикстуре](tests/fixtures/ipc_hello_v1.hex). Python отдельно разбирает весь кадр через штатный IPC-кодек. Замеры Rust относятся к этому каркасу. Первый нативный компонент продукта входит в `RUST-01`.

## Трассировка и пороги

На обеих Windows запустите `python -B -m unittest discover -s tests -p test_plugins.py -v` при `PYTHONPATH=src`. Для реального LPAC задайте `PLUG01_LIVE=1`, `PLUG01_DLL` с путём к обычному DLL и `PLUG01_PROBE_DLL` с путём к DLL с `isolation-probe`. Настройте проверенный CPython через `AUTOPILOT_RESTRICTED_RUNTIME` и `AUTOPILOT_RESTRICTED_RUNTIME_SHA256`. Набор проверяет версии, режим по умолчанию, отключение, результат примеров, запрет прямых операций с синтетическим файлом и запуском процесса, отказ сети, падение и тайм-аут. Для справки запустите `test_gui_tools.py` с фильтром `-k plugin_reference`.

Этот набор проверяет срез `PLUG-01`. Менеджер, выдача, истечение и отзыв грантов проверяются в `PLUG-02`. Вызов функции через публичный API, работа панелей, захват, ввод, зрение, OCR и AI-провайдеры проверяются по критериям `PLUG-03`–`PLUG-05` и `AI-04` в [PLAN.md](PLAN.md#8-этап-07--плагины-и-миграция).

Для `PLUG-02` запустите `python -B -m unittest discover -s tests -p test_plugin_manager.py -v` и `python -B -m unittest discover -s tests -p test_gui_plugins.py -v` на Windows 10 и 11. Задайте `PYTHONPATH=src`, `PLUG02_LIVE=1`, путь и SHA-256 проверенного CPython, а для нативной проверки интерфейса — `QT_QPA_PLATFORM=windows`. Нужны PySide6 и Git в PATH. Тесты создают временную базу и локальный Git-репозиторий. Реального обращения к HTTPS нет. Проверяются источники, установка и повторное включение после обновления, несовместимость, опасные пути ZIP, отказ сети без согласия, гранты и устойчивость к сбою рабочего процесса.

Windows CI проверяет порог 95% для `plugin_manager.py` и `_plugin_sources.py`. Эти пороги выполняются и при отключённом `PLUG02_LIVE`. Приёмка с реальным LPAC выполняется отдельным прогоном.

Колонки «SPEC» и «Критерии приёмки» в [PLAN.md](PLAN.md) связывают все 75 ID спецификации с запланированными сценариями. По мере реализации добавляйте ссылки на исполняемые проверки соответствующей задачи. Для кода текущего каркаса связь такая:

| Требования и границы текущей реализации | Исполняемые проверки |
|---|---|
| `S-01`, `S-03`, `S-04`, `E-01`–`E-03` — типы, локальный IPC, статус, номера запусков и операций | [IpcTests, PublicContractTests](tests/test_arch_contracts.py) и сценарии ARCH-IPC в [ARCHITECTURE.md](ARCHITECTURE.md) |
| `W-01`, `W-02`, `C-01`–`C-03` — геометрия, границы и данные кадра | `test_coordinate_origins_and_bounds`, `test_frame_copy_and_dimensions` |
| `C-01`–`C-03` — GDI, повторное использование, FPS, отмена и экспорт | [test_capture.py](tests/test_capture.py) проверяет геометрию, бюджет и вытеснение, отказы Win32, экспорт с чтением всех трёх форматов и захват собственного окна. |
| `C-01`–`C-03` — Desktop Duplication, формат, геометрия, тайм-аут и потеря устройства | [test_capture_dxgi.py](tests/test_capture_dxgi.py) проверяет реальные кадры, ориентацию и шаг строки, освобождение ресурсов и отказы HRESULT. |
| `C-01`–`C-03` — Windows Graphics Capture окна и монитора | [test_capture_wgc.py](tests/test_capture_wgc.py) проверяет геометрию, жизненный цикл кадров и отказ при недоступности и защите окна. |
| `C-01`–`C-03` — ручной и автоматический выбор захвата | [test_capture_selection.py](tests/test_capture_selection.py) проверяет совместимость источников, разрешённые переходы, конечные отказы, владение диагностикой и идентичность эталонных пикселей реальных методов. |
| `V-01` — поиск BMP-шаблонов на кадре | [test_vision.py](tests/test_vision.py) проверяет координаты, порог, шум, неоднозначность, маски и альфу, различные BMP, масштаб, поворот, кеш, отмену и отзыв кадра. |
| `V-02`, `V-03` — операции с пикселями и ожидание | [test_pixel_vision.py](tests/test_pixel_vision.py) проверяет диапазоны и маски, сравнение и фильтры, неизменность кадров, появление и исчезновение шаблона, отмену, общий срок, FPS и освобождение кадров. |
| `O-01`, `O-02` — локальное распознавание текста и координат | [test_ocr.py](tests/test_ocr.py) проверяет контракт адаптеров, русский и английский текст, режим цифр, координаты, достоверность и ошибки локальных процессов. |
| `O-01`–`O-03`, `AC-03` — локализованные значения OCR | [test_ocr_numbers.py](tests/test_ocr_numbers.py) проверяет целые и дробные значения, ноль, знаки, проценты, валюты, неоднозначность, точность `Decimal`, порог confidence, предобработку и разрешённый локальный переход. |
| `E-01`, `E-02`, `E-05` — локальный менеджер скриптов и IPC | [test_runtime.py](tests/test_runtime.py), [test_dispatcher.py](tests/test_dispatcher.py), [test_dispatcher_contract.py](tests/test_dispatcher_contract.py) и [test_run_components.py](tests/test_run_components.py) проверяют отдельные процессы, состояния, кооперативную паузу, очистку, восстановление после разрыва, лимиты и фрейминг. |
| `P-01`, `P-02` — модель проекта, запуск и зависимости | [test_projects.py](tests/test_projects.py) проверяет шаблоны, относительные пути, конфликты восстановления, Windows junction, независимые venv, проверку хешей и запуск профиля через диспетчер. |
| `P-02`, `P-03`, `B-04` — перенос, Git и IDE | [test_project_portability.py](tests/test_project_portability.py) проверяет круговой перенос, ограничения архивов, секреты, Git for Windows с одноразовым локальным репозиторием и передачу профиля в IDE. |
| `W-01`, `W-02` — поиск и выбор целей, идентичность, состояние окна | [test_windows.py](tests/test_windows.py) проверяет фильтры, повторное использование идентификаторов, ошибки Win32 и управление собственными тестовыми окнами. |
| `I-03`, `E-02`, `H-03` — конкуренция, отмена, учёт удержаний и аварийная остановка ввода | [test_input_queue.py](tests/test_input_queue.py) проверяет очередь, частичную отправку и очистку, тайм-аут, аварийную команду и хоткей. |
| `H-01`, `H-03` — политики ошибок, остановка, восстановление и безопасность повторов | [test_recovery.py](tests/test_recovery.py) проверяет семь политик, контрольные точки, границы попыток и ожидания, запрет повтора при частичном эффекте и Windows watchdog. |
| `H-02`, `H-03`, `B-04` — отчёты об ошибках и очистка | [test_error_reports.py](tests/test_error_reports.py) проверяет исключение, потерю цели, отказ OCR, watchdog, очистку и маскирование. [test_gui_errors.py](tests/test_gui_errors.py) проверяет панель, уведомление, согласие и локальный PNG. |
| `R-01`, `R-02`, `R-04` — аппаратная диагностика и управление ресурсами | [test_performance.py](tests/test_performance.py) проверяет измерения, профили и Job Objects. [test_gui_performance.py](tests/test_gui_performance.py) проверяет отображение и применение лимитов. |
| `R-03`, `R-04` — оценка выбранной задачи | [test_mini_benchmark.py](tests/test_mini_benchmark.py) проверяет прогрев, медиану, p95, отмену и категории оценки. [test_gui_benchmark.py](tests/test_gui_benchmark.py) проверяет реальный оконный замер и редактируемую рекомендацию. |
| `V-01`, `O-01`, `O-02`, `A-01` — различимость исходов, контракт OCR и локальная работа без необязательных импортов | `test_recognition_outcomes`, `test_contracts_and_local_adapter_work_without_platform_or_ai_imports` |
| `S-02`, `T-01`–`T-03`, `D-05` — стартовая проверка двух стеков, отчёты и сборка | `test_reads_shared_hello_fixture`, [Rust ipc_fixture](rust/tests/ipc_fixture.rs), команды сборки и [Windows CI](.github/workflows/windows-ci.yml) |
| `B-01`–`B-04`, `A-04`, `X-03`, `T-07` — разрешения, изоляция, секреты | [SEC-N-01–SEC-N-09](SECURITY.md) задают план будущих проверок. |

- Общий порог покрытия строк собственного кода составляет 90% в каждом стеке отдельно. Порог для каждого критического модуля составляет 95%. Критические модули Python — `contracts.py` (геометрия и проверки кадров), `ipc.py` (протокол и отказы), `windows.py` и `_win32.py` (выбор окна, проверка привязки и управление). В Rust порог 95% применяется к единственному файлу библиотеки с логикой чтения заголовка.
- При добавлении кода движка, ввода, очередей и аварийной остановки, координат, захвата, зрения и OCR-валидации, разрешений, секретов и критической обработки ошибок обновляйте список и покрытие. Тестовые файлы, сторонние библиотеки и сборочные артефакты учитываются отдельно от собственного кода.
- Для отдельного прогона `WIN-01` из корня репозитория выполните `& $python -B -m unittest discover -s tests -p test_windows.py -v` при `PYTHONPATH=src`. Интеграционный тест создаёт и уничтожает собственные окна Win32. Для проверки выбора он подставляет физическую точку в тестовом окне без перемещения курсора и выполняет Win32-поиск окна по этой точке.
- Для `PROJ-01` выполните `& $python -B -m unittest discover -s tests -p test_projects.py -v` при `PYTHONPATH=src` на Windows x64. Тест создаёт два временных venv и тестовый wheel, проверяет установку и запуск без доступа к индексу Python-пакетов. Windows CI проверяет порог 95% для `projects.py`, `_project_files.py`, `_project_environment.py` и `project_cli.py`.
- Для `PROJ-02` выполните `& $python -B -m unittest discover -s tests -p test_project_portability.py -v` при `PYTHONPATH=src` и доступном `git.exe`. Операции синхронизации выполняются в изолированных каталогах через локальный репозиторий. Для проверки внешней IDE запустите `project ide` на тестовой папке и проверьте, что заголовок окна содержит имя проекта и скрипт выбранного профиля. В VS Code можно передать собственный временный каталог через `--ide-arg=--user-data-dir` и отдельный `--ide-arg=<каталог>`.
- Для прогона `WIN-02` на стенде с двумя дисплеями 100% и 150% установите `$env:WIN02_EXPECT_DPIS='96,144'` и выполните `& $python -B -m unittest discover -s tests -p test_window_coordinates.py -v` при `PYTHONPATH=src`. Тест требует оба значения DPI и отрицательную экранную координату. При обычном прогоне без этой переменной тест использует текущие дисплеи.
- Для реальной проверки `INPUT-01` установите `$env:INPUT01_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_input.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Тест использует собственное окно Tk и проверяет его фокус до подачи ввода. Обычный прогон проверяет маршрутизацию, формирование событий и обработку отказов. Критические пороги покрытия для `input.py` и `_input_win32.py` составляют 95%.
- Для реальной проверки `INPUT-02` установите `$env:INPUT02_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_input_queue.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Если Windows не активировала окно AutoPilot INPUT-02, передайте ему фокус. Два клиента используют общий тестовый контроллер. Комбинация Ctrl+Shift+F10 должна быть свободна для временной регистрации тестом. Критические пороги `input_queue.py` и `_hotkey_win32.py` составляют 95%.
- Для реальной проверки `CAP-01` установите `$env:CAP01_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_capture.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Тест захватывает собственное цветное окно. При наличии монитора слева он проверяет отрицательную экранную координату. Проверка GDI+ на синтетических пикселях выполняется и без интерактивного флага. Критический порог для `capture.py`, `_capture_win32.py` и `_image_win32.py` — 95% для каждого файла.
- Для реальной проверки `CAP-02` установите `$env:CAP02_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_capture_dxgi.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Тест сравнивает GDI и DXGI на области собственного цветного окна и при наличии второго монитора слева проверяет отрицательные координаты. Критический порог для `_dxgi_win32.py` — 95%.
- Для реальной проверки `CAP-03` установите `$env:CAP03_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_capture_wgc.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Тест проверяет пиксели собственного окна и области монитора, перекрытие, отрицательные координаты при наличии второго монитора слева, защиту и потерю окна. Критический порог для `_wgc_win32.py` — 95%.
- Для реальной проверки `CAP-04` установите `$env:CAP04_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_capture_selection.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Тест сравнивает GDI, DXGI, WGC и AUTO на собственном цветном окне, имитирует сбой WGC с получением кадра от реального DXGI и проверяет отказ AUTO для защищённого окна.
- Для реальной проверки `VIS-01` установите `$env:VIS01_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_vision.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Тест проверяет обе позиции повёрнутого и масштабированного BMP-шаблона на кадре собственного окна, полученном через WGC. Критический порог для `vision.py` и `_bmp.py` — 95% для каждого файла.
- Для реальной проверки `VIS-02` установите `$env:VIS02_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_pixel_vision.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Тест использует WGC на синтетическом окне, проверяет цвет и паттерн, фильтр, точное число изменившихся пикселей и ожидание появления и исчезновения шаблона. Критический порог для `pixels.py` и `watch.py` — 95% для каждого файла.
- Для реальной проверки `OCR-01` нужны локальный Tesseract с `eng.traineddata` и `rus.traineddata` и установленные возможности Windows OCR для английского и русского. Установите `$env:OCR01_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_ocr.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе. Для переносимой сборки укажите `OCR01_TESSERACT` и `OCR01_TESSDATA` с путями к исполняемому файлу и каталогу моделей. Тест использует только синтетический текст на кадре WGC. Критический порог для `ocr.py` — 95%. [Установка Tesseract](https://tesseract-ocr.github.io/tessdoc/Installation.html).
- Для реальной проверки `OCR-02` установите `$env:OCR02_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_ocr_numbers.py -v` при `PYTHONPATH=src`. Используются тот же Tesseract и модели `eng/rus`. На тестовом кадре WGC проверяются ноль, отрицательный процент, рубли, доллары, координаты после предобработки и точные вычисления. Критический порог для `ocr_numbers.py` — 95%.
- Для реальной проверки `RUN-01` установите `$env:RUN01_LIVE='1'` и выполните `& $python -B -m unittest discover -s tests -p test_dispatcher.py -v` при `PYTHONPATH=src` под обычной учётной записью Windows. Отдельно запустите `test_runtime.py` той же командой с соответствующим шаблоном. Используются только временные тестовые скрипты. Windows CI включает проверку именованных каналов, поэтому критический порог 95% для `runtime.py`, `dispatcher.py`, `_run_pipe.py`, `_run_job.py` и `_script_worker.py` считается с включённым `RUN01_LIVE`.
- Для `RUN-02` выполните `& $python -B -m unittest discover -s tests -p test_project_runtime.py -v` при `PYTHONPATH=src`. Проверяются рабочие процессы, конкурентные потоки, изоляция данных, отказ без гранта, отмена и стандартные модули Python. `RUN02_LOOPBACK=1` включает тест временного HTTP-сервера на `127.0.0.1` с выключенным прокси. Для проверки CLI с правами включите также `RUN01_LIVE=1` и запустите `test_dispatcher.py`. Для `project.py` и `_project_state.py` действует критический порог 95%.
- Для бенчмарка дополнительно установите `$env:CAP02_BENCH='1'`. Каждый метод выполняет три серии по 60 кадров 320×240 после 10 кадров прогрева на серию. Порядок методов меняется. В замер включены вызовы захвата до получения кадра с ожидаемыми пикселями, а отрисовка, сверка и экспорт находятся вне таймера. Вывод содержит медиану и p95, циклы CPU на совпавший кадр и максимум замеренного рабочего набора общего процесса. Для сравнения задержек запускайте без coverage и параллельной сборки.
- Для `API-01` выполните `& $python -B -m unittest discover -s tests -p test_public_api.py -v` при `PYTHONPATH=src`. `API01_LIVE=1` включает тест собственного временного окна Windows. Нужен интерактивный рабочий стол с возможностью перевести фокус в это окно и локальный Tesseract с английской моделью. Пути можно задать через `OCR01_TESSERACT` и `OCR01_TESSDATA`. При `RUN01_LIVE=1` проверяется запуск доверенного тестового скрипта через `python -m autopilot_studio run`. После сборки wheel проверьте `autopilot --version`, `autopilot help ocr` и `autopilot example basics`. Критические пороги покрытия для `api.py`, `cli.py` и `catalog.py` — 95%.
- Для GUI установите дополнительную зависимость командой `& $python -m pip install ".[gui]"`. Запуск из установленного пакета — `autopilot-gui`, из исходников при `PYTHONPATH=src` — `& $python -m autopilot_studio.gui`.
- `& $python -B -m unittest discover -s tests -p test_gui_workspace.py -v` проверяет GUI-01 с изолированным INI-файлом. По умолчанию используется offscreen. На интерактивном рабочем столе Windows установите `QT_QPA_PLATFORM=windows` и выполните тесты в отдельных процессах с парами `QT_SCALE_FACTOR=1`, `GUI01_DEVICE_SCALE=1` и `QT_SCALE_FACTOR=1.5`, `GUI01_DEVICE_SCALE=1.5` на рабочем столе с базовым масштабом 100%.
- Для GUI-02 при `PYTHONPATH=src` и `RUN01_LIVE=1` выполните `& $python -B -m unittest discover -s tests -p 'test_gui*.py' -v` с теми же парами масштаба. Проверка создаёт проект во временной папке и отдельный Windows-диспетчер, запускает два экземпляра и проверяет управление, аварийный стоп и независимые журналы. Тесты редактора покрывают клавиатурное автодополнение, поиск, диагностику, восстановление черновика и сохранение с конфликтами.
- Для GUI-03 добавлены `test_diagnostics.py` и `test_debug_and_profile_use_independent_windows_instances`. При `RUN01_LIVE=1` проверяются ожидание на точке останова, шаги, очистка остановленного экземпляра, профиль второго экземпляра, стек ошибки и отсутствие тестового секрета в снимках и журнале.
- Для GUI-04 выполните `& $python -B -m unittest discover -s tests -p test_gui_tools.py -v` при `PYTHONPATH=src`. Обычный прогон проверяет преобразование координат, компиляцию сгенерированных команд, вставку в Python и офлайн-поиск. Для интерактивного прогона установите `GUI04_LIVE=1` и `QT_QPA_PLATFORM=windows`. Нужны WGC и установленная английская возможность Windows OCR. Проверка открывает собственное окно Tk, через панель выбирает его и выделяет область, проверяет захват, поиск цвета и BMP, OCR, изменение геометрии и выполнение сгенерированного Python. Повторите в отдельном процессе с `QT_SCALE_FACTOR=1.5`.
- Для SEC-03 выполните `& $python -B -m unittest discover -s tests -p test_gui_permissions.py -v` на Windows 10 и 11 с установленным дополнением `gui`, `PYTHONPATH=src`, `SEC03_LIVE=1` и `QT_QPA_PLATFORM=windows`. Тест открывает временный проект и отдельный Windows-диспетчер. Он проверяет отказ, подсказку, подтверждение и успешную брокерную операцию, истечение, отзыв и повторный отказ. Без `SEC03_LIVE=1` выполняются проверки формы, привязки к экземпляру, подтверждений и уведомлений.
- Для ERR-01 выполните `& $python -B -m unittest discover -s tests -p test_recovery.py -v` и повторите с `-p test_runtime.py` на Windows 10 и 11 при `PYTHONPATH=src`. Дополнительные флаги и GUI не нужны. Тесты используют синтетические эффекты, временный проект, реальные рабочие процессы и Windows Job. Проверяются продолжение и остановка из Pause, отмена и истечение ожидания, watchdog для зависшего шага и восстановление состояния.
- Для ERR-02 выполните `& $python -B -m unittest discover -s tests -p test_error_reports.py -v` на Windows 10 и 11 при `PYTHONPATH=src`. Для проверки реального PNG запустите `test_gui_errors.py` с `ERR02_LIVE=1` и `QT_QPA_PLATFORM=windows` на рабочем столе с WGC. Тест создаёт собственное окно и проверяет отказ пользователя, согласие, содержимое файла и потерю окна.
- Для PERF-01 выполните `& $python -B -m unittest discover -s tests -p test_performance.py -v` и повторите с `-p test_gui_performance.py` на Windows 10 и 11 при `PYTHONPATH=src`. `PERF01_LIVE=1` и `QT_QPA_PLATFORM=windows` проверяют панель с нативным Qt и реальным диспетчером. Команда `autopilot run performance` выводит измерения и действующие лимиты. `autopilot run performance-configure --profile eco --fps 15` применяет выбранный профиль и ручной предел FPS.
- Для PERF-02 выполните `& $python -B -m unittest discover -s tests -p test_mini_benchmark.py -v` при `PYTHONPATH=src`. Для реального замера собственного тестового окна повторите с `-p test_gui_benchmark.py`, `PERF02_WINDOW=1` и `QT_QPA_PLATFORM=windows` на интерактивном рабочем столе Windows 10 и 11. Синтетический сценарий работает без захвата рабочего стола и без внешних данных.
- Для SEC-01 выполните `& $python -B -m unittest discover -s tests -p test_permissions.py -v` при `PYTHONPATH=src`. На Windows проверяется настоящий рабочий процесс. `SEC01_LIVE=1` добавляет запись, чтение и удаление уникальной синтетической записи Credential Manager и проверку архива проекта. `SEC01_DESKTOP=1` на интерактивном рабочем столе проверяет окно Tk, WGC, выданный прямоугольник, отдельное разрешение на экспорт и отказ после отзыва. Регрессия ожидания в очереди ввода покрыта `test_expired_permission_while_waiting_does_not_send_input`. Windows CI включает `SEC01_LIVE=1` и проверяет порог 95% для `_permissions.py`, `_secrets.py`, `_credential_win32.py` и `_security_cli.py`.
- Для Windows-проверки SEC-02 выполните `& $python -B -m unittest discover -s tests -p test_appcontainer.py -v` при `PYTHONPATH=src`. Установите `SEC02_LIVE=1` и укажите в `SEC02_CC` путь к установленному `x86_64-w64-mingw32-clang.exe` для нативной фикстуры. Она использует временные файлы, уникальный ключ HKCU, loopback-порт и назначенные IPC-дескрипторы. Для Python-проверки запустите тот же тестовый файл под обычной учётной записью из подготовленной сборки CPython с `SEC02_PYTHON_LIVE=1` и `-k restricted_cpython`. Тест проверяет доступ к разрешённому файлу, отказ на запрещённый файл, `ctypes`, callback libffi, недоступность рабочего стола и обмен через назначенный канал. Флаг не включает ограниченный режим продукта.
- Диагностическую сборку готовьте из официального исходного архива CPython 3.14.11. В корне распакованных исходников вне репозитория AutoPilot Studio выполните `git apply --no-index --check <путь-к-патчу>`, затем `git apply --no-index <путь-к-патчу>` с [патчем LPAC](patches/cpython-3.14.11-lpac.patch). Соберите `PCbuild\build.bat -p x64 -c Release -e --no-tkinter "/p:IncludeTests=false" "/p:KillPython=false"` с MSVC v143 и Windows SDK. Для запуска теста подготовьте каталог с `python.exe` и DLL из `PCbuild\amd64`, скопируйте туда каталог `Lib` из исходников и поместите `.pyd` из `PCbuild\amd64` в подкаталог `DLLs`. Результаты реальной проверки приведены в [PROGRESS.md](PROGRESS.md).
- Для продуктовой приёмки запакуйте содержимое подготовленного каталога в ZIP с `python.exe`, DLL, `Lib` и `DLLs` в корне архива. До запуска диспетчера задайте `AUTOPILOT_RESTRICTED_RUNTIME` с абсолютным локальным путём к этому архиву, а `AUTOPILOT_RESTRICTED_RUNTIME_SHA256` со значением SHA-256 из доверенной поставки. Диспетчер, который уже запущен, получает конфигурацию при следующем запуске. Проверены и допущены Windows 10 x64 `19044.1288` и Windows 11 x64 `26300.10251`. Без подходящего ZIP или на другой сборке Windows запуск завершается отказом.
- Под обычной учётной записью задайте `PYTHONPATH=src`, `SEC02_PRODUCT_LIVE=1` и запустите `& $python -B -m unittest discover -s tests -p test_restricted_dispatcher.py -v`. Отдельно выполните нативную проверку с `SEC02_LIVE=1`. Для обычного запуска в той же конфигурации используйте `autopilot run start <script.py> --project <UUID> --restricted`, при необходимости добавив явные гранты. Ограниченный запуск использует один входной скрипт, штатную библиотеку подготовленного CPython и явные гранты; захват stdout, проектный venv и переменные проекта не передаются в воркер.
- Локальная потоковая фикстура IPC проверяет кодек. Для проверки Windows-канала, ввода, захвата и изоляции нужны реальные адаптеры и сценарии соответствующих задач.
- Для RUN-03 установите `RUN03_LIVE=1` и запустите `& $python -B -m unittest discover -s tests -p test_run_safety.py -v` при `PYTHONPATH=src` на интерактивном рабочем столе Windows. Проверки создают только собственные окна и временные рабочие процессы. Тесты клавиатуры используют F11 и временный Ctrl+Shift+F10. Если рабочий стол требует ручной активации, нужно перевести фокус в первое окно с заголовком `AutoPilot RUN-03 first`. Проверки насыщения обычного канала, аварийного канала и Job Objects входят в `test_dispatcher.py` при `RUN01_LIVE=1`. Критические пороги покрытия для `desktop.py`, `_desktop_broker.py`, `_desktop_watchdog.py` и `_safety_state.py` — 95%.

## Матрица допуска LPAC и плагинов

Поддержка ядра Windows 10/11 x64 определяется `S-03`. Для ограниченного запуска и для обоих видов плагинов действует отдельный допуск по точным сборкам Windows и среде исполнения.

| Windows x64 | Обязательная среда | Подтверждённые сценарии |
|---|---|---|
| Windows 10 `19044.1288` | Исправленный CPython 3.14.11 в доверенном ZIP, сверка SHA-256 | `SEC-02` продуктовый ограниченный запуск, `PLUG-01` вызовы Python и Rust |
| Windows 11 `26300.10251` | Исправленный CPython 3.14.11 в доверенном ZIP, сверка SHA-256 | `SEC-02` продуктовый ограниченный запуск, `PLUG-01` вызовы Python и Rust |

Без допущенной сборки Windows, доверенного ZIP или совпадения контрольной суммы ограниченный запуск и вызов плагина отклоняются. История испытаний и различия сетевых проб приведены в [PROGRESS.md](PROGRESS.md) и [SECURITY.md](SECURITY.md#изоляция-и-условия-запуска).

В `BUILD-01` нужно воспроизвести ZIP из зафиксированного исходника и патча, указать лицензионные материалы и доверенный источник контрольной суммы. На чистой установке и в portable на каждой заявленной конфигурации проверяются ограниченный скрипт, Python- и Rust-плагины. После обновления Windows результат сверяется с матрицей. При выходе за её пределы ожидается диагностируемый отказ ограниченных возможностей. [Критерии BUILD-01](PLAN.md#10-этап-09--оптимизация-комплексная-проверка-и-упаковка).

## Приёмка согласованных уточнений P1

Ниже приведены запланированные проверки. Их результаты фиксируются после реализации на соответствующих стендах.

| Проверка | Задачи | Что сохранить в отчёте |
|---|---|---|
| Физический ввод и клик по кадру | `RUN-04`, `RUN-05` | Нативный прогон на собственном тестовом окне. Отдельно записать принятое ОС число событий, наблюдаемый ввод в окне и результат очистки. В проверку входят перехват фокуса до отправки, наложение удержаний, частичный пакет, сбой диспетчера и сбой watchdog. Для ввода по кадру проверить координаты подобласти, изменение цели в очереди, чужой или освобождённый кадр и отзыв гранта. |
| Брокерный доступ ограниченного Python | `SEC-04`, `SEC-05`, `QA-04` | На допущенной конфигурации LPAC сохранить состояние синтетических JSON и SQLite и журнал локального тестового HTTP-сервера до и после вызова. Положительные тесты идут с явными грантами. Для той же фикстуры проверить отсутствие, истечение, отзыв до эффекта, выход за границы ресурса и прямой отказ LPAC. |
| Безопасная остановка `AC-08` | `QA-03`, `QA-04` | Два раздельных результата. Сбой одного экземпляра оставляет второй и GUI работоспособными. Глобальный сигнал останавливает оба и их потомков, GUI остаётся отзывчивым. Приложить результат отмены очереди, подтверждение очистки и проверку явного разрешения новых запусков. |
| Захват и передача диагностики | `ERR-03`, `AI-05` | Тестовый маркер управляемого секрета и отдельный маркер произвольного вывода. Проверить журнал, отчёт, архив и данные запроса у тестового AI-провайдера. Сохранить положительный сценарий локального просмотра явно захваченного вывода и отказы без отдельных согласий на экспорт, передачу и снимок окна. |

Проверки дополняют действующие регрессии в [test_run_safety.py](tests/test_run_safety.py), [test_restricted_dispatcher.py](tests/test_restricted_dispatcher.py), [test_error_reports.py](tests/test_error_reports.py) и [test_gui_errors.py](tests/test_gui_errors.py). [Сценарии SPEC](SPEC.md#обязательные-реальные-сценарии-приёмки).
