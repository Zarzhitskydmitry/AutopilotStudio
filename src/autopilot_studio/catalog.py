"""Offline metadata for the versioned scripting API."""

from collections.abc import Callable
from dataclasses import dataclass
from inspect import Parameter, Signature, formatannotation, signature

from . import api


@dataclass(frozen=True, slots=True)
class ParameterInfo:
    name: str
    kind: str
    annotation: str | None
    default: str | None


@dataclass(frozen=True, slots=True)
class OperationInfo:
    name: str
    category: str
    description: str
    signature: str
    parameters: tuple[ParameterInfo, ...]
    returns: str | None
    errors: tuple[str, ...]
    limits: str
    example: str


_GROUPS: dict[
    str, tuple[tuple[str, ...], str, str, tuple[tuple[str, Callable[..., object], str], ...]]
] = {
    "windows": (
        ("WindowError", "ValueError"),
        "Windows. Координаты в физических пикселях. Привязка окна действует в пределах сессии.",
        "python -m autopilot_studio.examples window --title 'Тестовое окно'",
        (
            ("windows.find_processes", api.WindowManager.find_processes, "Поиск процессов."),
            ("windows.select_process", api.WindowManager.select_process, "Выбор процесса по PID."),
            ("windows.find_windows", api.WindowManager.find_windows, "Поиск окон."),
            ("windows.select", api.WindowManager.select, "Привязка найденного окна."),
            (
                "windows.select_at_cursor",
                api.WindowManager.select_at_cursor,
                "Выбор окна под курсором.",
            ),
            ("windows.inspect", api.WindowManager.inspect, "Состояние и геометрия окна."),
            ("windows.convert_point", api.WindowManager.convert_point, "Преобразование точки."),
            ("windows.convert_rect", api.WindowManager.convert_rect, "Преобразование области."),
            ("windows.move_resize", api.WindowManager.move_resize, "Положение и размер окна."),
            ("windows.minimize", api.WindowManager.minimize, "Сворачивание окна."),
            ("windows.restore", api.WindowManager.restore, "Восстановление окна."),
            ("windows.release", api.WindowManager.release, "Освобождение привязки окна."),
            ("select_window", api.Studio.select_window, "Привязка по точному заголовку и PID."),
        ),
    ),
    "input": (
        ("WindowError", "ValueError"),
        "Явное подтверждение и активная цель. Очередь локальной сессии Windows.",
        "autopilot input --title 'Тестовое окно' --key F6 --confirm-input",
        (("send_input", api.Studio.send_input, "Ввод мыши и клавиатуры."),),
    ),
    "capture": (
        ("CaptureError", "ValueError"),
        "Windows. Ссылки на кадры действуют в кеше породившей их сессии.",
        "python -m autopilot_studio.examples window --title 'Тестовое окно'",
        (
            ("capture", api.Studio.capture, "Захват кадра окна, монитора или области."),
            ("frames.monitors", api.CaptureService.monitors, "Границы мониторов."),
            ("frames.compatibility", api.CaptureService.compatibility, "Проверка методов захвата."),
            ("frames.attempts", api.CaptureService.attempts, "Методы, испробованные при захвате."),
            ("frames.describe", api.CaptureService.describe, "Размеры и формат кадра."),
            ("frames.pixels", api.CaptureService.pixels, "Запрос байтов BGRA8."),
            ("frames.changed", api.CaptureService.changed, "Проверка изменения байтов кадра."),
            ("frames.export", api.CaptureService.export, "Экспорт кадра с явным разрешением пути."),
            ("frames.release", api.CaptureService.release, "Освобождение кадра."),
        ),
    ),
    "vision": (
        ("CaptureError", "ValueError"),
        "Кадр из текущей сессии. Шаблоны BMP. Результаты используют координаты кадра.",
        "autopilot vision --title 'Тестовое окно' --color 255 0 0",
        (
            ("vision.find_one", api.TemplateMatcher.find_one, "Один шаблон."),
            ("vision.find_all", api.TemplateMatcher.find_all, "Все совпадения шаблона."),
            ("vision.find_any", api.TemplateMatcher.find_any, "Один из нескольких шаблонов."),
            ("vision.clear_cache", api.TemplateMatcher.clear_cache, "Очистка кеша шаблонов."),
            ("pixels.read_pixel", api.PixelVision.read_pixel, "Чтение пикселя."),
            ("pixels.find_color", api.PixelVision.find_color, "Поиск цвета."),
            ("pixels.find_pattern", api.PixelVision.find_pattern, "Поиск паттерна пикселей."),
            ("pixels.compare", api.PixelVision.compare, "Сравнение кадров."),
            ("pixels.filter_frame", api.PixelVision.filter_frame, "Фильтрация копии кадра."),
            ("watch.wait_for_change", api.FrameWatcher.wait_for_change, "Ожидание изменения."),
            ("watch.wait_for_template", api.FrameWatcher.wait_for_template, "Ожидание шаблона."),
        ),
    ),
    "ocr": (
        ("CaptureError", "ValueError"),
        "Локальный OCR. Для Tesseract нужны установленные модели выбранных языков.",
        "autopilot ocr --title 'Тестовое окно' --language eng",
        (
            ("ocr.recognize", api.OcrService.recognize, "Распознавание текста и цифр."),
            ("ocr.recognize_number", api.OcrService.recognize_number, "Число с учётом локали."),
            ("find_phrase", api.find_phrase, "Поиск фразы в результате OCR."),
            ("extract_number", api.extract_number, "Число из результата OCR."),
            ("parse_number", api.parse_number, "Разбор числа, процента или валюты."),
        ),
    ),
    "runtime": (
        ("RunError", "ValueError"),
        "Управление локальными процессами Windows. Для запуска требуется разрешение доверия.",
        "autopilot run start ./script.py --project <UUID> --trust",
        (
            ("RuntimeClient.call", api.RuntimeClient.call, "Команда диспетчера запуска."),
            ("RunManager.start", api.RunManager.start, "Запуск Python-скрипта."),
            (
                "RunManager.emergency_stop",
                api.RunManager.emergency_stop,
                "Аварийный стоп всех запусков.",
            ),
            (
                "RunManager.allow_launch",
                api.RunManager.allow_launch,
                "Разрешение запусков после очистки.",
            ),
            ("RunManager.pause", api.RunManager.pause, "Пауза скрипта."),
            ("RunManager.resume", api.RunManager.resume, "Продолжение скрипта."),
            ("RunManager.stop", api.RunManager.stop, "Остановка скрипта."),
            ("RunManager.restart", api.RunManager.restart, "Перезапуск скрипта."),
            ("RunManager.snapshot", api.RunManager.snapshot, "Снимок состояния запусков."),
            ("RunManager.info", api.RunManager.info, "Подробности запуска."),
            ("RunManager.events", api.RunManager.events, "События диспетчера."),
            ("RunManager.journal", api.RunManager.journal, "Журнал скрипта."),
            ("RunManager.operation", api.RunManager.operation, "Текущее состояние операции."),
            (
                "RunManager.wait_operation",
                api.RunManager.wait_operation,
                "Ожидание итога операции.",
            ),
            ("RunManager.cancel_operation", api.RunManager.cancel_operation, "Отмена операции."),
        ),
    ),
    "project": (
        ("RunError", "ValueError"),
        "Данные и события с выданными правами проекта. Таймеры используют монотонные часы.",
        "python -m autopilot_studio.examples basics",
        (
            ("ProjectChannel.read", api.ProjectChannel.read, "Чтение общей записи."),
            (
                "ProjectChannel.compare_exchange",
                api.ProjectChannel.compare_exchange,
                "Атомарная запись.",
            ),
            ("ProjectChannel.delete", api.ProjectChannel.delete, "Удаление ревизии."),
            ("ProjectChannel.publish", api.ProjectChannel.publish, "Публикация события."),
            ("ProjectChannel.cursor", api.ProjectChannel.cursor, "Позиция в журнале событий."),
            ("ProjectChannel.wait_event", api.ProjectChannel.wait_event, "Ожидание события."),
            (
                "ProjectChannel.wait_event_async",
                api.ProjectChannel.wait_event_async,
                "Асинхронное ожидание.",
            ),
            ("checkpoint", api.checkpoint, "Кооперативная точка управления."),
            ("sleep", api.sleep, "Отменяемый таймер."),
            ("sleep_async", api.sleep_async, "Асинхронный таймер."),
        ),
    ),
    "desktop": (
        ("RunError", "ValueError"),
        "Управляемый скрипт Windows. Нужны разрешения на заголовки окон, ввод и захват.",
        "autopilot run start ./script.py --project <UUID> --trust --allow-window 'Тестовое окно' --allow-input",
        (
            ("ManagedDesktop.select", api.ManagedDesktop.select, "Привязка разрешённого окна."),
            (
                "ManagedDesktop.send",
                api.ManagedDesktop.send,
                "Ввод через общую очередь диспетчера.",
            ),
            (
                "ManagedDesktop.capture",
                api.ManagedDesktop.capture,
                "Кадр из общего кеша диспетчера.",
            ),
            ("ManagedDesktop.release", api.ManagedDesktop.release, "Освобождение своего кадра."),
            ("ManagedDesktop.export", api.ManagedDesktop.export, "Экспорт кадра по явному гранту."),
        ),
    ),
}


def _type(value: object) -> str | None:
    return None if value is Signature.empty else formatannotation(value)


def operations(query: str = "") -> tuple[OperationInfo, ...]:
    """Search by name, category, or description without opening a desktop session."""
    search = query.strip().casefold()
    result = []
    for category, (errors, limits, example, entries) in _GROUPS.items():
        for name, function, description in entries:
            if search not in f"{category} {name} {description}".casefold():
                continue
            contract = signature(function)
            parameters = tuple(
                ParameterInfo(
                    param.name,
                    param.kind.name,
                    _type(param.annotation),
                    None if param.default is Parameter.empty else repr(param.default),
                )
                for param in contract.parameters.values()
                if param.name != "self"
            )
            result.append(
                OperationInfo(
                    name,
                    category,
                    description,
                    str(contract),
                    parameters,
                    _type(contract.return_annotation),
                    errors,
                    limits,
                    example,
                )
            )
    return tuple(result)
