@echo off
chcp 65001 >nul
title Injetor NF-e (55) e NFC-e (65) Extemporanea (COD_SIT=01) - SPED EFD ICMS/IPI
cd /d "%~dp0"

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERRO] Python nao encontrado no PATH do Windows.
    pause
    exit /b 1
)

echo Iniciando painel local do Injetor SPED Extemporaneo...
python app_interface.py
if %errorlevel% neq 0 (
    echo.
    echo O servidor encerrou com erro. Verifique a mensagem acima.
    pause
)
