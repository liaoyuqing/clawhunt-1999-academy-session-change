# Render a check log into a PNG so the delivery carries a visual capture of the run.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools/render_log_screenshot.ps1 \
#       -Source docs/checks/perf-500.log \
#       -Destination docs/checks/perf-500-screenshot.png \
#       -Title 'python tools/run_perf.py  (PostgreSQL 16 + pgvector)'
#
# The image is a faithful drawing of the file content: no line is edited, added or
# dropped, so the picture and the log cannot disagree.

param(
    [Parameter(Mandatory = $true)][string]$Source,
    [Parameter(Mandatory = $true)][string]$Destination,
    [Parameter(Mandatory = $true)][string]$Title
)

Add-Type -AssemblyName System.Drawing

$lines = Get-Content -Path $Source -Encoding UTF8
$font = New-Object System.Drawing.Font('Consolas', 13, [System.Drawing.FontStyle]::Regular)
$titleFont = New-Object System.Drawing.Font('Consolas', 13, [System.Drawing.FontStyle]::Bold)
$lineHeight = 19
$pad = 16
$width = 1100
$height = $pad * 2 + $lineHeight * ($lines.Count + 3)

$bitmap = New-Object System.Drawing.Bitmap($width, $height)
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$graphics.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::ClearTypeGridFit
$background = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(12, 12, 12))
$foreground = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(220, 220, 220))
$accent = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(120, 200, 120))

$graphics.FillRectangle($background, 0, 0, $width, $height)
$y = $pad
$graphics.DrawString($Title, $titleFont, $accent, $pad, $y)
$y += $lineHeight * 2
foreach ($line in $lines) {
    $graphics.DrawString($line, $font, $foreground, $pad, $y)
    $y += $lineHeight
}

$graphics.Dispose()
$bitmap.Save($Destination, [System.Drawing.Imaging.ImageFormat]::Png)
$bitmap.Dispose()
Write-Output ($Destination + ' ' + (Get-Item $Destination).Length + ' bytes')
