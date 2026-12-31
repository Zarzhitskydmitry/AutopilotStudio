"""Fixed Windows PowerShell bridge for the built-in WinRT OCR API."""

from base64 import b64encode

WINDOWS_OCR_SCRIPT = b64encode(
    r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$language = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]::new(
    $env:AUTOPILOT_OCR_LANGUAGE
)
$engine = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]::TryCreateFromLanguage($language)
if ($null -eq $engine) { exit 20 }

$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and
    $_.GetParameters().Length -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Read-WinRtResult($operation, [Type] $type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
    return $task.GetAwaiter().GetResult()
}

$bytes = [System.IO.MemoryStream]::new()
try {
    [Console]::OpenStandardInput().CopyTo($bytes)
    $bytes.Position = 0
    $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($bytes)
    try {
        $decoder = Read-WinRtResult ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $limit = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension
        if ($decoder.PixelWidth -gt $limit -or $decoder.PixelHeight -gt $limit) { exit 21 }
        $bitmap = Read-WinRtResult ($decoder.GetSoftwareBitmapAsync(87, 2)) ([Windows.Graphics.Imaging.SoftwareBitmap])
        try {
            $result = Read-WinRtResult ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            [Console]::WriteLine("level`tpage_num`tblock_num`tpar_num`tline_num`tword_num`tleft`ttop`twidth`theight`tconf`ttext")
            $lineNumber = 0
            foreach ($line in $result.Lines) {
                $lineNumber++
                $wordNumber = 0
                foreach ($word in $line.Words) {
                    $wordNumber++
                    $box = $word.BoundingRect
                    $x = [int][Math]::Floor($box.X)
                    $y = [int][Math]::Floor($box.Y)
                    $right = [int][Math]::Ceiling($box.X + $box.Width)
                    $bottom = [int][Math]::Ceiling($box.Y + $box.Height)
                    $fields = @(5, 1, 1, 1, $lineNumber, $wordNumber, $x, $y, ($right-$x), ($bottom-$y), -1, $word.Text)
                    [Console]::WriteLine(($fields -join "`t"))
                }
            }
        } finally { $bitmap.Dispose() }
    } finally { $stream.Dispose() }
} finally { $bytes.Dispose() }
""".encode("utf-16-le")
).decode("ascii")
