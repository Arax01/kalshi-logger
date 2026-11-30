@echo off
REM Connects the server's daily heartbeat and "no data for 2 hours" alerts to your Discord channel.
REM Safe to run again (for example with a new webhook). See SERVER.md, "Discord heartbeat".
cd /d "%~dp0"
call server\_connect.cmd
if errorlevel 1 goto :done
ssh -t %SSH_OPTS% kalshi@%SERVER_IP% "bash ~/kalshi-logger/server/setup_discord.sh"
:done
pause
