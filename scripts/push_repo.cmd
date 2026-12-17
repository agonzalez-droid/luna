@echo off
rem Push the Luna repo to GitHub after you have created an EMPTY private repo named "luna" at github.com/new.
rem Git Credential Manager (ships with Git for Windows) opens a browser window to sign in the first time.
rem Result in data\logs\push_repo.txt.
cd /d "%~dp0.."
set LOG=data\logs\push_repo.txt
set REMOTE=https://github.com/agonzalez-droid/luna.git
echo ==== push_repo %date% %time% > %LOG%
rem Belt and braces over .gitignore: nothing from data\ or any .env may ever leave the box.
git status --porcelain | findstr /R /C:" data/" /C:" \.env" >> %LOG% 2>&1 && (echo REFUSING: private files would be committed; fix .gitignore first >> %LOG% & goto :end)
git add -A >> %LOG% 2>&1
git commit -q -m "laptop: local changes before first push" >> %LOG% 2>&1
git remote remove origin >nul 2>&1
git remote add origin %REMOTE% >> %LOG% 2>&1
git push -u origin main >> %LOG% 2>&1
echo rc=%errorlevel% >> %LOG%
git log --oneline -3 >> %LOG% 2>&1
:end
echo ==== done %date% %time% >> %LOG%
exit /b
