# Run on Windows under the account that owns the signing key.
[CmdletBinding()]
param([switch]$CreateKey)
$ErrorActionPreference = 'Stop'
if (!$env:ANDROID_HOME) { $env:ANDROID_HOME = Join-Path $env:LOCALAPPDATA 'Android\Sdk' }
if (!$env:JAVA_HOME) { throw 'Set JAVA_HOME to a JDK 17 installation first.' }
$directory = Join-Path $env:LOCALAPPDATA 'PulseFood\signing'
$key = Join-Path $directory 'release.p12'
$secretFile = Join-Path $directory 'release.dpapi'
$keytool = Join-Path $env:JAVA_HOME 'bin\keytool.exe'
$env:PULSE_ANDROID_STORE = $key

Push-Location $PSScriptRoot
try {
    if ($CreateKey) {
        if ((Test-Path $key) -or (Test-Path $secretFile)) { throw 'A signing identity already exists. Omit -CreateKey.' }
        New-Item -ItemType Directory -Force -Path $directory | Out-Null
        $bytes = New-Object byte[] 32
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
        $env:PULSE_ANDROID_STORE_PASS = [Convert]::ToBase64String($bytes)
        $encoded = ConvertTo-SecureString $env:PULSE_ANDROID_STORE_PASS -AsPlainText -Force | ConvertFrom-SecureString
        Set-Content -LiteralPath $secretFile -Value $encoded -Encoding ascii
        & $keytool -genkeypair -keystore $key -storetype PKCS12 -alias pulsefood -keyalg RSA -keysize 3072 -validity 12000 -dname 'CN=Pulse Food, O=Dinastiya' -storepass:env PULSE_ANDROID_STORE_PASS -keypass:env PULSE_ANDROID_STORE_PASS
        if ($LASTEXITCODE) { throw 'Signing key creation failed.' }
    } else {
        if (!(Test-Path $key) -or !(Test-Path $secretFile)) { throw 'Restore the original key, or use -CreateKey only for a new application.' }
        $secret = Get-Content -LiteralPath $secretFile | ConvertTo-SecureString
        $env:PULSE_ANDROID_STORE_PASS = [System.Net.NetworkCredential]::new('', $secret).Password
    }
    & .\gradlew.bat --no-daemon --console=plain assembleRelease
    if ($LASTEXITCODE) { throw 'Gradle build failed.' }
    $apk = Get-Item .\build\outputs\apk\release\PulseFood-release.apk
    $tools = Get-ChildItem (Join-Path $env:ANDROID_HOME 'build-tools') -Directory |
        Where-Object { $_.Name -match '^\d+\.\d+\.\d+$' } |
        Sort-Object { [Version]$_.Name } -Descending | Select-Object -First 1
    & (Join-Path $tools.FullName 'apksigner.bat') verify --verbose --print-certs $apk.FullName
    if ($LASTEXITCODE) { throw 'APK signature verification failed.' }
    Get-FileHash -LiteralPath $apk.FullName -Algorithm SHA256
} finally {
    $env:PULSE_ANDROID_STORE_PASS = $null
    $env:PULSE_ANDROID_STORE = $null
    Pop-Location
}
