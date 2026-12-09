@echo off
rem Same demo, plus a page judges can open on their own phone (same Wi-Fi).
rem Windows may ask to let Python through the firewall: tick BOTH boxes and allow.
call "%~dp0start_demo.bat" --lan %*
