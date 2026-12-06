@echo off
chcp 65001 >nul
rem Connect Server: let phones and computers of this network connect.
rem Firewall rules for the bundled Python and TCP ports 8000-8010 (all network profiles). Needs administrator rights.
rem "Разрешить доступ в сети.bat /remove" removes the rules.
rem No parenthesised blocks around paths: a folder like "Connect Server (1)" must not break the script.
net session >nul 2>&1
if not errorlevel 1 goto admin
echo Нужны права администратора — Windows сейчас спросит разрешение.
set "ARGS="
if /i "%~1"=="/remove" set "ARGS=-ArgumentList '/remove'"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' %ARGS% -Verb RunAs"
exit /b

:admin
set "PY=%~dp0python\python.exe"
rem earlier answers to the firewall question (including «Отмена» = a blocking rule) are replaced
netsh advfirewall firewall delete rule name=all program="%PY%" >nul 2>&1
netsh advfirewall firewall delete rule name="Connect Server" >nul 2>&1
if /i "%~1"=="/remove" goto removed
netsh advfirewall firewall add rule name="Connect Server" dir=in action=allow program="%PY%" enable=yes profile=any >nul
if errorlevel 1 goto failed
netsh advfirewall firewall add rule name="Connect Server" dir=in action=allow protocol=TCP localport=8000-8010 enable=yes profile=any >nul
if errorlevel 1 goto failed
echo Готово: телефоны и компьютеры в этой сети смогут подключаться к Connect Server.
echo Если сервер уже запущен, перезапускать его не нужно.
pause
exit /b

:failed
echo Не получилось добавить правило брандмауэра. Если стоит другой антивирус с брандмауэром — разрешите Connect Server в нём.
pause
exit /b

:removed
echo Правила Connect Server удалены из брандмауэра Windows.
pause
exit /b
