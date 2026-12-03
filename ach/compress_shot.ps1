$ErrorActionPreference = 'Stop'
# Reuse the pinned capture helper; add a fingerprint without another PowerShell startup.
& ([scriptblock]::Create([IO.File]::ReadAllText($env:APK_ANALYSIS_COMPRESS_HELPER)))
$image = $null
$bits = $null
$hasher = $null
try {
    [int[]]$frame = $env:APK_ANALYSIS_APP_FRAME | ConvertFrom-Json
    $image = [Drawing.Bitmap]::FromFile($env:APK_ANALYSIS_SHOT_INPUT)
    $x, $y, $right, $bottom = $frame
    if ($x -lt 0 -or $y -lt 0 -or $right -gt $image.Width -or $bottom -gt $image.Height -or $right -le $x -or $bottom -le $y) {
        throw 'Invalid device-reported app frame'
    }
    $rect = [Drawing.Rectangle]::new($x, $y, $right-$x, $bottom-$y)
    $bits = $image.LockBits($rect, [Drawing.Imaging.ImageLockMode]::ReadOnly, [Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $rowBytes = $bits.Width * 4
    $pixels = New-Object byte[] ($rowBytes * $bits.Height)
    for ($row = 0; $row -lt $bits.Height; $row++) {
        $pointer = [IntPtr]::new($bits.Scan0.ToInt64() + $row * $bits.Stride)
        [Runtime.InteropServices.Marshal]::Copy($pointer, $pixels, $row * $rowBytes, $rowBytes)
    }
    $hasher = [Security.Cryptography.SHA256]::Create()
    $hash = ([BitConverter]::ToString($hasher.ComputeHash($pixels))).Replace('-', '').ToLowerInvariant()
    @{sha256=$hash; frame=$frame} | ConvertTo-Json -Compress
} catch {
    @{sha256=$null; error=$_.Exception.Message} | ConvertTo-Json -Compress
} finally {
    if ($bits) { $image.UnlockBits($bits) }
    if ($hasher) { $hasher.Dispose() }
    if ($image) { $image.Dispose() }
}
