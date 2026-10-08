Set sh = CreateObject("WScript.Shell")
base = "D:\workbuddy工作流\2026-09-28-10-38-57\water_reminder"
py = "C:\Users\LENOVO\AppData\Local\Programs\Python\Python312\python.exe"
sh.CurrentDirectory = base
sh.Run """" & py & """ tray_reminder_v2.py", 0, False
