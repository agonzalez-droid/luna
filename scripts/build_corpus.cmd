@echo off
cd /d "%~dp0.."
python -m pip install -q python-docx pypdf openpyxl python-pptx >> data\logs\corpus.log 2>&1
echo Building training corpus from Downloads + StudyDesk (a few minutes)...
echo ==== corpus %date% %time% > data\logs\corpus.log
python scripts\build_corpus.py "%USERPROFILE%\Downloads" "%USERPROFILE%\Documents" "%USERPROFILE%\Projects\StudyDesk" >> data\logs\corpus.log 2>&1
echo ==== dupes >> data\logs\corpus.log
python scripts\stage_dupes.py "%USERPROFILE%\Downloads" >> data\logs\corpus.log 2>&1
echo ==== index >> data\logs\corpus.log
set LUNA_HOME=%cd%
python -c "from luna.skills import knowledge; print(knowledge.index())" >> data\logs\corpus.log 2>&1
echo ==== done %date% %time% >> data\logs\corpus.log
exit
