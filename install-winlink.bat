@echo off
chcp 65001 >nul
title Instalator WinLink (Home Assistant MQTT + Zasobnik)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-winlink.ps1"
pause
