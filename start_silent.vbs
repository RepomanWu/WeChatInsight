Option Explicit
' Double-click to start WeChatInsight in the background (no window) and open the browser.

Dim fso, sh, dir
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.Run "wscript.exe """ & dir & "\scripts\run_hidden.vbs"" open", 0, False
