@echo off
setlocal DisableDelayedExpansion
set "AETHERNUM_ROOT=%~dp0"
powershell.exe -NoLogo -NoProfile -Command "$ErrorActionPreference='Stop'; $root=$env:AETHERNUM_ROOT; $java=(Join-Path $root 'Java\bin\javaw.exe').Replace('\','/'); $cfg=Join-Path $root 'Data\instances\CodexAethernum\instance.cfg'; if (!(Test-Path -LiteralPath $java)) { throw 'Extract the whole archive first.' }; $lines=[IO.File]::ReadAllLines($cfg); $lines=@($lines | ForEach-Object { if ($_ -match '^JavaPath=') { 'JavaPath='+$java } else { $_ } }); [IO.File]::WriteAllLines($cfg,$lines,(New-Object Text.UTF8Encoding($false)))"
if errorlevel 1 (
  echo Cannot prepare the bundled Java. Extract the entire archive and try again.
  pause
  exit /b 1
)
start "" "%AETHERNUM_ROOT%Prism\prismlauncher.exe" -d "%AETHERNUM_ROOT%Data" -l CodexAethernum -s "@SERVER@"
endlocal
