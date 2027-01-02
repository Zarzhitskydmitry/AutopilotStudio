# SDK плагинов AutoPilot Studio

Plugin API `1.0.0` и нативный ABI `1` версионируются отдельно от приложения. Версия самого плагина задаётся полем `version` в манифесте. Манифест декларирует операции `function`, `capture`, `input`, `vision`, `ocr` или `ai`, справку и панели из ссылок на эти операции. В интерфейсе «Справка» открывает манифест как текстовые метаданные. Просмотр справки не загружает код.

SDK передаёт объект JSON и принимает объект JSON размером до 256 КиБ. Хост выбирает данные для каждого вызова адаптера и проверяет результат перед дальнейшим использованием. `PluginRegistry.adapter()` связывает операцию с объявленной категорией. В версии `1.0.0` плагин получает только данные вызова. В манифесте допускается пустой список `permissions`. Панели декларативны, их содержимое отображается средствами приложения.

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

Установку, обновление и управление установленными плагинами добавляет PLUG-02.
