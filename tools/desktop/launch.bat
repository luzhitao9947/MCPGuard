@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1
if not exist "launch.cjs" goto missing
if not exist "node_modules\playwright-core\package.json" goto missing
set "action=open"
if /i "%~1"=="check" set "action=check"
if /i not "%~1"=="menu" goto launch

title MCPGuard - 演示管理
echo.
echo   MCPGuard   演示管理
echo.
echo   1    打开管理员控制台，不重启网关
echo   2    切换到变更定义并打开管理员控制台
echo   3    恢复默认定义并打开管理员控制台
echo   4    停止网关和两个工具服务
echo   0    退出菜单
echo.
echo   切换定义会重启服务，当前调用列表会清空。
echo   审批由你在控制台核对后手动完成。
echo.
choice /c 12340 /n /m "请选择操作 [1/2/3/4/0] "
if errorlevel 5 exit /b 0
if errorlevel 4 goto stop
if errorlevel 3 goto restore
if errorlevel 2 goto changed
if not errorlevel 1 exit /b 0
set "action=admin"
goto launch

:changed
set "action=changed"
goto confirm
:restore
set "action=restore"
goto confirm
:stop
set "action=stop"
:confirm
choice /c YN /n /m "确认本次操作？[Y/N] "
if not "%errorlevel%"=="1" exit /b 0

:launch
echo 正在检查 MCPGuard，请稍候。无需输入令牌。
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; $node=(Get-Command node.exe -CommandType Application | Select-Object -First 1).Source; $options=@{FilePath=$node;WorkingDirectory=(Get-Location).Path;ArgumentList=@('launch.cjs','%action%');WindowStyle='Hidden'}; if ('%action%' -eq 'check') { $log=[IO.Path]::GetTempFileName(); try { $proc=Start-Process @options -PassThru -RedirectStandardOutput $log; $null=$proc.Handle; $proc.WaitForExit(); $line=Get-Content -LiteralPath $log; if ($proc.ExitCode -ne 0 -or $line -notlike 'Verified WSL2*') {exit 1}; Write-Output $line } finally { Remove-Item -LiteralPath $log } } else { Start-Process @options }"
if /i "%action%"=="check" exit /b %errorlevel%
if errorlevel 1 goto missing
exit /b 0

:missing
echo 未找到启动程序或依赖。请检查本机 Node.js 和 tools\desktop 目录。
pause
exit /b 1
