@echo off
call "C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat" >nul 2>nul
cd /d "%~dp0"
cl /nologo /O2 /EHsc /MT /std:c++17 /DUNICODE /D_UNICODE fllink_launcher.cpp user32.lib /link /SUBSYSTEM:WINDOWS /OUT:..\FLLink.exe
