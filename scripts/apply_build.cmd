@echo off
rem Apply the newest build tarball in data\ to this checkout, then prove it: pytest, offline evals, demo.
rem Keeps .env and config\limits.yaml. Result in data\logs\apply_build.txt. Double-click and wait ~2 min.
cd /d "%~dp0.."
set LUNA_HOME=%cd%
set LOG=data\logs\apply_build.txt
echo ==== apply_build %date% %time% > %LOG%
for /f "delims=" %%f in ('dir /b /o-d data\luna_build*.tgz') do (set TGZ=data\%%f& goto :found)
echo no data\luna_build*.tgz found >> %LOG%
goto :end
:found
echo -- extracting %TGZ% >> %LOG%
tar -xzf %TGZ% --exclude=./.env --exclude=./.env.* --exclude=./config/limits.yaml >> %LOG% 2>&1
echo rc=%errorlevel% >> %LOG%
echo -- pytest >> %LOG%
python -m pytest -q -p no:cacheprovider >> %LOG% 2>&1
echo -- offline evals >> %LOG%
python -m luna.eval --gate >> %LOG% 2>&1
echo -- demo >> %LOG%
python scripts\demo.py >> %LOG% 2>&1
echo -- handoff docs >> %LOG%
python -m luna.skills.handoff >> %LOG% 2>&1
echo ==== done %date% %time% >> %LOG%
:end
exit /b
