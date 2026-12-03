@echo off
setlocal
if "%~1"=="" (
    if exist "%~dp0.tools\Scripts\python.exe" (
        "%~dp0.tools\Scripts\python.exe" "%~dp0scripts\setup.py"
    ) else (
        py -3.12 -c "import sys" >nul 2>&1
        if errorlevel 1 (
            python -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
            if errorlevel 1 (
                echo Setup needs Python 3.12 or newer to download the verified project runtime.
                exit /b 1
            )
            echo Using Python on PATH to provision the verified project runtime.
            python "%~dp0scripts\setup.py" --managed-python
        ) else (
            py -3.12 "%~dp0scripts\setup.py" --managed-python
        )
    )
) else (
    "%~1" "%~dp0scripts\setup.py"
)
if errorlevel 1 (
    echo Setup failed. Use setup.bat "C:\path\to\Python312\python.exe" with CPython 3.12.16 or a later 3.12 build. See docs\USER_GUIDE.md.
    exit /b 1
)
