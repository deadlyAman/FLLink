@echo off
call "C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat" >nul 2>nul
cd /d "%~dp0"
cl /nologo /LD /O2 /EHsc /MT /std:c++17 fllink_core.cpp user32.lib ws2_32.lib ole32.lib shell32.lib /Fe:%1
