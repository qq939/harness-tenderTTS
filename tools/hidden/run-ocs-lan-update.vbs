Option Explicit
Dim sh, cmd
Set sh = CreateObject("WScript.Shell")
cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File ""C:\Users\qq939\Downloads\hermitclaw\tools\ocs-lan-update.ps1"""
sh.Run cmd, 0, False
