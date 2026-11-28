Option Explicit
' Stop the WeChatInsight background service.
' Only processes started from this folder's virtualenv (and running app.py) are terminated.

Dim fso, sh, root, needle, svc, procs, p, cl, n

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
needle = LCase(root & "\.venv\Scripts\python")

n = 0
Set svc = GetObject("winmgmts:\\.\root\cimv2")
Set procs = svc.ExecQuery("SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name='python.exe' OR Name='pythonw.exe'")
For Each p In procs
  cl = ""
  If Not IsNull(p.CommandLine) Then cl = LCase(p.CommandLine)
  If InStr(cl, needle) > 0 And InStr(cl, "app.py") > 0 Then
    If p.Terminate() = 0 Then n = n + 1
  End If
Next

If n > 0 Then
  sh.Popup "WeChatInsight stopped (" & n & " process)", 2, "WeChatInsight", 64
Else
  sh.Popup "WeChatInsight is not running", 2, "WeChatInsight", 48
End If

WScript.Quit 0
