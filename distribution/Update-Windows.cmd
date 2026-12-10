@echo off
setlocal DisableDelayedExpansion
set "AETHERNUM_PAYLOAD=%~dp0"
for %%I in ("%~dp0..") do set "AETHERNUM_ROOT=%%~fI"
set "AETHERNUM_JAVA=%AETHERNUM_ROOT%\Java\bin\java.exe"
set "AETHERNUM_GAME=%AETHERNUM_ROOT%\Data\instances\CodexAethernum\minecraft"
if not exist "%AETHERNUM_JAVA%" goto incomplete
if not exist "%AETHERNUM_GAME%\mods\" goto incomplete
if not exist "%AETHERNUM_PAYLOAD%updater.jar" goto incomplete
echo Close Minecraft and the family Prism before continuing.
"%AETHERNUM_JAVA%" -cp "%AETHERNUM_PAYLOAD%updater.jar" InstallUpdater "%AETHERNUM_GAME%" "%AETHERNUM_PAYLOAD%."
if errorlevel 1 (
  echo Update setup did not finish. Read the message above and Update-README.txt.
  echo Keep your existing bundle and personal data. Do not extract a new full bundle over it.
  pause
  exit /b 1
)
echo Update checks are connected. Use your existing game shortcut.
pause
exit /b 0
:incomplete
echo Extract the complete Update-CodexAethernum folder beside Java, Data and Prism.
echo Keep its contents together, then run this script again. See Update-README.txt.
pause
exit /b 1
