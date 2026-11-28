Option Explicit
' WeChatInsight background launcher (no console window).
' Usage: wscript run_hidden.vbs [open]
'   open = also open http://127.0.0.1:8760 in the default browser once the port is ready

Dim fso, sh, root, py, logDir, logFile, logFileOld, cmd, openBrowser, i, ts

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
py = root & "\.venv\Scripts\python.exe"

openBrowser = False
If WScript.Arguments.Count > 0 Then
  If LCase(WScript.Arguments(0)) = "open" Then openBrowser = True
End If

If Not fso.FileExists(py) Then
  MsgBox "Missing: " & py & vbCrLf & "Create the virtualenv first: python -m venv .venv", 48, "WeChatInsight"
  WScript.Quit 1
End If

logDir = root & "\data"
If Not fso.FolderExists(logDir) Then fso.CreateFolder logDir
logFile = logDir & "\app.log"
logFileOld = logDir & "\app.log.1"

' Single instance: reuse the service that is already listening.
If IsListening() Then
  If openBrowser Then sh.Run "http://127.0.0.1:8760", 1, False
  WScript.Quit 0
End If

' Keep the log below about 5 MB.
If fso.FileExists(logFile) Then
  If fso.GetFile(logFile).Size > 5242880 Then
    If fso.FileExists(logFileOld) Then fso.DeleteFile logFileOld, True
    fso.MoveFile logFile, logFileOld
  End If
End If

Set ts = fso.OpenTextFile(logFile, 8, True)
ts.WriteLine "[" & Stamp() & "] ---- start ----"
ts.Close

' Write logs as UTF-8 so Chinese/emoji never crash the app.
sh.Environment("PROCESS")("PYTHONIOENCODING") = "utf-8"
sh.CurrentDirectory = root
cmd = "cmd /c """"" & py & """ app.py >> """ & logFile & """ 2>&1"""
sh.Run cmd, 0, False

If openBrowser Then
  For i = 1 To 30
    WScript.Sleep 1000
    If IsListening() Then
      sh.Run "http://127.0.0.1:8760", 1, False
      Exit For
    End If
  Next
End If

Function IsListening()
  Dim p
  Set p = sh.Exec("cmd /c netstat -ano -p TCP | findstr LISTENING | findstr :8760")
  IsListening = Not p.StdOut.AtEndOfStream
End Function

Function Stamp()
  Stamp = Year(Now) & "-" & P2(Month(Now)) & "-" & P2(Day(Now)) & " " & _
          P2(Hour(Now)) & ":" & P2(Minute(Now)) & ":" & P2(Second(Now))
End Function

Function P2(n)
  P2 = Right("0" & n, 2)
End Function
