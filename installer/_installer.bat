@echo off
rem ======================================================================
rem  KaomojiAssistant 包内安装器（随包分发）
rem
rem  ## 为什么安装逻辑要放在包里，而不是老程序里
rem
rem  原来的替换脚本是由**正在运行的老程序**现场生成的。于是更新逻辑
rem  被冻结在"用户当前装的那个版本"里 —— 想改安装目录结构、想换解压
rem  方式、想在替换前多做一步校验，都必须等用户先升到某个中间版本。
rem
rem  这份脚本随包走：老程序只负责解压、设好环境变量、调用它。
rem  替换逻辑因此可以和程序一起演进，跨大版本更新才有可能。
rem
rem  ## 由谁调用
rem
rem  core/updater_install.py::launch_installer 会优先找这个文件；
rem  找不到才退回老程序内置的 build_script()。所以**老包仍能升级**。
rem
rem  环境变量（全部由调用方注入，脚本不需要猜路径）：
rem      KAOMOJI_INSTALL_DIR   安装目录
rem      KAOMOJI_STAGING_DIR   解压好的新版本目录
rem      KAOMOJI_EXE_NAME      exe 文件名
rem
rem  退出码：0 = 成功；非 0 = 失败（调用方据此判断）
rem ======================================================================

setlocal EnableDelayedExpansion
chcp 65001 >nul 2>&1

set "INS=%KAOMOJI_INSTALL_DIR%"
set "STAGE=%KAOMOJI_STAGING_DIR%"
set "EXE=%KAOMOJI_EXE_NAME%"

rem 交接令牌：更新后的新程序由本脚本拉起。旧进程此时可能还没完全退出，
rem 仍持有单实例互斥体 —— 注入 DLL 会把它当成"用户的重复启动"，
rem 弹窗后直接退出，表现为"更新完程序打不开"。
rem 带令牌则 DLL 认出"这是自己的重启链"，放行。
rem
rem 令牌本身由 core/updater_install.py 写进交接文件（DLL 会读），
rem 这里只负责把它拼进启动命令行。
set "TOKARG="
if not "%KAOMOJI_INSTANCE_TOKEN%"=="" set "TOKARG=--instance-token=%KAOMOJI_INSTANCE_TOKEN%"
set "LOGDIR=%TEMP%\KaomojiUpdate"
set "LOG=%LOGDIR%\update_log.txt"

if not exist "%LOGDIR%" mkdir "%LOGDIR%" >nul 2>&1
echo [%DATE% %TIME%] packaged installer start >> "%LOG%"
echo [%DATE% %TIME%] INS=%INS% STAGE=%STAGE% EXE=%EXE% >> "%LOG%"

rem ---------------- 参数校验 ----------------
if "%INS%"=="" goto bad_args
if "%STAGE%"=="" goto bad_args
if "%EXE%"=="" goto bad_args
if not exist "%STAGE%\%EXE%" goto stage_bad

rem ---------------- 1. 等旧进程退出 ----------------
rem 最多 15 秒。超时后不再等待，直接继续 —— 真锁住了会在后面改名时失败，
rem 那时走回滚并给明确提示，比干等两分钟好得多。
set /a WAITED=0
:wait
tasklist /FI "IMAGENAME eq %EXE%" 2>nul | find /I "%EXE%" >nul
if errorlevel 1 goto wait_done
set /a WAITED+=1
if !WAITED! GEQ 15 goto wait_timeout
ping -n 2 127.0.0.1 >nul 2>&1
goto wait
:wait_timeout
echo [%DATE% %TIME%] old process still running, continue anyway >> "%LOG%"
:wait_done
echo [%DATE% %TIME%] wait finished >> "%LOG%"

rem ---------------- 2. 备份旧文件 ----------------
set HAS_OLD_EXE=0
set HAS_OLD_INT=0
if exist "%INS%\%EXE%" (
  ren "%INS%\%EXE%" "%EXE%.old" >nul 2>&1
  if exist "%INS%\%EXE%.old" set HAS_OLD_EXE=1
)
if exist "%INS%\_internal" (
  ren "%INS%\_internal" "_internal.old" >nul 2>&1
  if exist "%INS%\_internal.old" set HAS_OLD_INT=1
)
if "%HAS_OLD_EXE%"=="0" if not exist "%INS%\%EXE%" goto backup_failed
echo [%DATE% %TIME%] backup done exe=%HAS_OLD_EXE% int=%HAS_OLD_INT% >> "%LOG%"

rem ---------------- 3. 复制新文件 ----------------
xcopy "%STAGE%\*" "%INS%\" /E /I /Y /Q >> "%LOG%" 2>&1
if errorlevel 1 goto copy_failed

rem ---------------- 4. 校验 ----------------
if not exist "%INS%\%EXE%" goto copy_failed
if not exist "%INS%\_internal" goto copy_failed
echo [%DATE% %TIME%] copy verified >> "%LOG%"

rem ---------------- 5. 清理备份并启动 ----------------
rem 包内安装器比老脚本多这一步：**先清备份再启动**。
rem 老脚本是"先启动、再清理"，导致新进程启动后有一小段时间
rem 安装目录里还留着 .old 文件（占空间，且下次更新会撞名）。
if "%HAS_OLD_INT%"=="1" rd /S /Q "%INS%\_internal.old" >nul 2>&1
if "%HAS_OLD_EXE%"=="1" del /F /Q "%INS%\%EXE%.old" >nul 2>&1
start "" "%INS%\%EXE%" %TOKARG%
echo [%DATE% %TIME%] update done >> "%LOG%"
goto cleanup

rem ---------------- 回滚 ----------------
:copy_failed
echo [%DATE% %TIME%] copy failed, rolling back >> "%LOG%"
goto rollback
:stage_bad
echo [%DATE% %TIME%] staging bad >> "%LOG%"
goto rollback
:backup_failed
echo [%DATE% %TIME%] backup failed >> "%LOG%"
goto exit_norestart

:rollback
if "%HAS_OLD_INT%"=="1" (
  if exist "%INS%\_internal" ren "%INS%\_internal" "_internal.new" >nul 2>&1
  ren "%INS%\_internal.old" "_internal" >nul 2>&1
  if exist "%INS%\_internal.new" rd /S /Q "%INS%\_internal.new" >nul 2>&1
)
if "%HAS_OLD_EXE%"=="1" (
  if exist "%INS%\%EXE%" ren "%INS%\%EXE%" "%EXE%.new" >nul 2>&1
  ren "%INS%\%EXE%.old" "%EXE%" >nul 2>&1
  if exist "%INS%\%EXE%.new" del /F /Q "%INS%\%EXE%.new" >nul 2>&1
)
if not exist "%INS%\%EXE%" goto rollback_failed
if "%HAS_OLD_INT%"=="1" if not exist "%INS%\_internal" goto rollback_failed
echo [%DATE% %TIME%] rollback ok >> "%LOG%"
start "" "%INS%\%EXE%" %TOKARG%
goto exit_norestart

:rollback_failed
echo [%DATE% %TIME%] ROLLBACK FAILED >> "%LOG%"
goto exit_norestart

:bad_args
echo [%DATE% %TIME%] missing env vars >> "%LOG%"
goto exit_norestart

:cleanup
if not "%STAGE%"=="" rd /S /Q "%STAGE%" >nul 2>&1

:exit_norestart
endlocal
exit /b 0
