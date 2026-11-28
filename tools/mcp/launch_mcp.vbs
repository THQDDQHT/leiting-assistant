' Hidden launcher for leiting-assistant MCP Server in Session 1 (no console window).
' Usage: wscript.exe //B //Nologo launch_mcp.vbs [run_mcp_server.py arguments...]
Option Explicit

Function Quote(text)
    Quote = Chr(34) & text & Chr(34)
End Function

Dim sh, fso, scriptDir, root, pyExe, entryScript, extra, i, cmd, rc
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetParentFolderName(fso.GetParentFolderName(scriptDir))
pyExe = root & "\.venv\Scripts\python.exe"
entryScript = root & "\tools\run_mcp_server.py"

extra = ""
For i = 0 To WScript.Arguments.Count - 1
    extra = extra & " " & Quote(WScript.Arguments(i))
Next

cmd = Quote(pyExe) & " " & Quote(entryScript) & extra
sh.CurrentDirectory = root
' Window style 0 = completely hidden; True = wait for exit so Task Scheduler stays "Running"
rc = sh.Run(cmd, 0, True)
WScript.Quit rc
