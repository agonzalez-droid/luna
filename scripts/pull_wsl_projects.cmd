@echo off
cd /d "%~dp0..\.."
echo ==== pull tar %date% %time% >> luna\data\logs\pull_wsl.log
wsl.exe -d OpenClawGateway -- ls -d /mnt/c /mnt/c/Users/agonz/Projects /mnt/c/Users/agonz/Projects/luna/scripts >> luna\data\logs\pull_wsl.log 2>&1
wsl.exe -d OpenClawGateway -- bash -c "cd ~ && tar --exclude=.venv --exclude=venv --exclude=node_modules --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.pyc' -czf - personal-agent projects/Finance-agents" > wsl_agents.tgz
echo tar exit %errorlevel% >> luna\data\logs\pull_wsl.log
dir wsl_agents.tgz >> luna\data\logs\pull_wsl.log
wsl.exe -d OpenClawGateway -- bash -c "cd ~/projects/Finance-agents && git log --oneline -20; echo ---; cd ~/personal-agent && git log --oneline -20" >> luna\data\logs\pull_wsl.log 2>&1
echo ==== pull tar done >> luna\data\logs\pull_wsl.log
exit /b
