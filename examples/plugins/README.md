# SDK плагинов AutoPilot Studio

Plugin API `1.0.0` и нативный ABI `1` версионируются отдельно от приложения. Версия самого плагина задаётся полем `version` в манифесте. Манифест декларирует операции `function`, `capture`, `input`, `vision`, `ocr` или `ai`, справку и панели из ссылок на эти операции. В интерфейсе «Справка» открывает манифест как текстовые метаданные. Просмотр справки не загружает код.

SDK передаёт объект JSON и принимает объект JSON размером до 256 КиБ. Хост выбирает данные для каждого вызова адаптера и проверяет результат перед дальнейшим использованием. `PluginRegistry.adapter()` связывает операцию с объявленной категорией. В версии `1.0.0` плагин получает только данные вызова, а список `permissions` в манифесте должен быть пустым. Завершённый срез `PLUG-01` показывает описания панелей в справке. Подключение панелей к рабочему пространству относится к `PLUG-03`.

## Python

Рядом с `plugin.json` находится один файл `.py`. Экспортируйте `PLUGIN_API_VERSION` и функцию `invoke(operation, payload)`. Рабочий процесс запускается с проверенной сборкой Python и стандартной библиотекой. Настройка рантайма описана в [QA.md](../../QA.md).

```powershell
autopilot plugin check examples/plugins/python/plugin.json
autopilot plugin help examples/plugins/python/plugin.json
autopilot plugin call examples/plugins/python/plugin.json describe --enable
```

В Python регистрация возвращает манифест и SHA-256 снимка. `enable(id, digest)` разрешает тот же снимок, а `disable(id)` прекращает приём новых вызовов и отменяет выполняющийся. Каждый вызов имеет отдельный рабочий процесс. `--enable` в CLI разрешает один локальный вызов.

## Rust

Пример DLL использует библиотеку [autopilot-plugin-sdk](../../rust/plugin-sdk/src/lib.rs). Из каталога репозитория в PowerShell с настроенным `x86_64-pc-windows-gnullvm` и линкером LLVM-MinGW:

```powershell
$env:RUSTFLAGS = '-C target-feature=+crt-static'
cargo build --manifest-path rust/Cargo.toml -p autopilot-plugin-example --target x86_64-pc-windows-gnullvm --release --locked --offline
$example = New-Item -ItemType Directory -Force artifacts/plugin-rust-example
Copy-Item examples/plugins/rust/plugin.json, rust/target/x86_64-pc-windows-gnullvm/release/autopilot_plugin_example.dll $example.FullName
autopilot plugin check artifacts/plugin-rust-example/plugin.json
autopilot plugin call artifacts/plugin-rust-example/plugin.json describe --enable
```

DLL экспортирует `autopilot_plugin_abi() -> u32` и `autopilot_plugin_call(name: *const u8, name_len: usize, payload: *const u8, payload_len: usize, output: *mut u8, capacity: usize) -> i32` с соглашением `extern "C"`. Имя операции и JSON передаются в UTF-8. Хост выделяет выходной буфер, плагин возвращает число записанных байтов или отрицательный код ошибки. Указатели принадлежат хосту и действительны в пределах вызова. Проверка формата Windows x64 DLL выполняется до загрузки. Экспорты проверяются внутри LPAC до вызова операции. [Формат PE](https://learn.microsoft.com/en-us/windows/win32/debug/pe-format/).

## Менеджер плагинов

Откройте «Файл → Плагины…». При установке выберите папку, ZIP или Git, затем проверьте версию, API, ABI, зависимости, разрешения и SHA-256. Менеджер показывает справку из установленного манифеста и позволяет отдельно включить плагин, вызвать объявленную операцию с объектом JSON, отключить, обновить или удалить его.

Папка и Git содержат `plugin.json` и соседний файл расширения в корне. Для Git читается зафиксированное содержимое `HEAD` ветки по умолчанию. Поддерживаются абсолютный локальный путь и HTTPS без учётных данных в URL. Подключение по HTTPS требует подтверждения при каждом обращении. ZIP может содержать пару файлов в корне или в одной вложенной папке. Менеджер сохраняет только манифест и файл расширения. Опциональный массив `dependencies` содержит записи вида `{"id":"example.base","version":"1.0.0"}`. Установите нужные версии вручную и включите их перед запуском зависимого плагина.

Первая команда ниже показывает снимок. Подставьте ровно показанное значение `sha256` в последующие команды.

```powershell
autopilot plugin install --source folder examples/plugins/python
autopilot plugin install --source folder examples/plugins/python --approve <SHA256>
autopilot plugin enable example.python --approve <SHA256>
autopilot plugin run example.python describe
autopilot plugin disable example.python
autopilot plugin remove example.python
```

`plugin list` показывает установленные версии. Для обновления используйте `plugin update ID` с сохранённым источником или добавьте `--source KIND LOCATION`. Просмотрите снимок и повторите команду с его `--approve`. Новая версия должна быть выше текущей, после обновления требуется новое включение. Для разрешённого подключения CLI к HTTPS добавьте `--allow-network`. Для установки и обновления можно выбрать `archive` или `git` вместо `folder`.

Для внешних операций штатный адаптер хоста получает отдельный временный грант на снимок, проект, операцию и ресурс. Вызов SDK проходит в LPAC. Сборки Windows и требования к CPython ZIP перечислены в [матрице допуска](../../QA.md#матрица-допуска-lpac-и-плагинов). Интеграции функций, панелей, адаптеров Windows, зрения и OCR распределены по [`PLUG-03`–`PLUG-05`](../../PLAN.md#8-этап-07--плагины-и-миграция). Категория `ai` подключается в [`AI-04`](../../PLAN.md#9-этап-08--необязательный-ai).
