@echo off
rem Apply the newest build tarball in data\ to this checkout, then prove it: pytest, offline evals, demo.
rem Keeps .env and config\limits.yaml. Result in data\logs\apply_build.txt. Double-click and wait ~7 min.
cd /d "%~dp0.."
set LUNA_HOME=%cd%
set PYTHONUTF8=1
set LOG=data\logs\apply_build.txt
echo ==== apply_build %date% %time% > %LOG%
for /f "delims=" %%f in ('dir /b /o-d data\luna_build*.tgz') do (set TGZ=data\%%f& goto :found)
echo no data\luna_build*.tgz found >> %LOG%
goto :end
:found
echo -- clearing read-only flags (files delivered over the desktop link arrive read-only and tar skips them) >> %LOG%
attrib -R /S /D luna\* tests\* scripts\* docs\* deploy\* evals\* config\calibration.md CLAUDE.md README.md SETUP.md SECURITY.md CONTRIBUTING.md LICENSE requirements.txt .gitignore .env.example .github\* >> %LOG% 2>&1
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
echo -- git >> %LOG%
git status --short >> %LOG% 2>&1
echo ==== done %date% %time% >> %LOG%
:end
exit /b
