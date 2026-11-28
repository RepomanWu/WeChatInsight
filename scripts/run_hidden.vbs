' Start WeChatInsight in background with no console window (used by Task Scheduler).
Option Explicit
Dim fso, sh, root, py, logDir, logFile, cmd, probe

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
py = root & "\.venv\Scripts\python.exe"

If Not fso.FileExists(py) Then
    MsgBox "Missing " & py & vbCrLf & "Create the venv and install dependencies first.", 48, "WeChatInsight"
    WScript.Quit 1
End If

' Skip if something is already listening on port 8760
Set probe = sh.Exec("cmd /c netstat -ano | findstr LISTENING | findstr :8760")
If Not probe.StdOut.AtEndOfStream Then WScript.Quit 0

logDir = root & "\data"
If Not fso.FolderExists(logDir) Then fso.CreateFolder logDir
logFile = logDir & "\app.log"

cmd = "cmd /c """"" & py & """ app.py >> """ & logFile & """ 2>&1"""
sh.CurrentDirectory = root
sh.Run cmd, 0, False
