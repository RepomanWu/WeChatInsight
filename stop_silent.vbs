Option Explicit
' Double-click to stop the WeChatInsight background service.

Dim fso, sh, dir
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.Run "wscript.exe """ & dir & "\scripts\stop_hidden.vbs""", 0, False
