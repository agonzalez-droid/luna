@echo off
rem Push the Luna repo to GitHub as a PRIVATE repo under your account. Needs: git, and gh (GitHub CLI) signed in.
rem   winget install GitHub.cli   then   gh auth login
rem Flip it public from the repo Settings page when the application is ready. Result in data\logs\publish_repo.txt.
cd /d "%~dp0.."
set LOG=data\logs\publish_repo.txt
echo ==== publish_repo %date% %time% > %LOG%
where gh >> %LOG% 2>&1 || (echo gh not installed: winget install GitHub.cli ^&^& gh auth login >> %LOG% & goto :end)
git status --short >> %LOG% 2>&1
rem Belt and braces over .gitignore: nothing from data\ or any .env may ever leave the box.
git status --porcelain | findstr /R /C:" data/" /C:" \.env" >> %LOG% 2>&1 && (echo REFUSING: private files would be committed; fix .gitignore first >> %LOG% & goto :end)
git add -A >> %LOG% 2>&1
git commit -q -m "laptop: local changes before first push" >> %LOG% 2>&1
gh repo create luna --private --source=. --remote=origin --push >> %LOG% 2>&1
echo rc=%errorlevel% >> %LOG%
gh repo view --web >> %LOG% 2>&1
:end
echo ==== done %date% %time% >> %LOG%
exit /b
