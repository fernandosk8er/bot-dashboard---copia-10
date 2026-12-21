@echo off
REM ============================================================
REM  Lanzador de noesis_dashboard_bot.py (con auto-reinicio)
REM ============================================================
REM  Debe estar en la MISMA carpeta que:
REM    - noesis_dashboard_bot.py
REM    - noesis_integral_v2_experimental.py
REM    - .env  (con IQ_EMAIL / IQ_PASSWORD, y opcionalmente IQ_MODO)
REM
REM  Si el script truena por cualquier error no controlado, este
REM  .bat lo vuelve a arrancar solo despues de 5 segundos, en vez
REM  de quedarse apagado hasta que alguien lo note.
REM ============================================================

cd /d "%~dp0"

:inicio
echo.
echo [%date% %time%] Iniciando noesis_dashboard_bot.py ...
python noesis_dashboard_bot.py

echo.
echo [%date% %time%] El bot se detuvo (codigo de salida: %errorlevel%).
echo Reiniciando en 5 segundos... (Ctrl+C para cancelar)
timeout /t 5 /nobreak > nul
goto inicio
