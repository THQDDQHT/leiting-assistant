' Hidden launcher for leiting-assistant MCP Server in Session 1 (no console window).
' Usage: wscript.exe //B //Nologo launch_mcp.vbs [run_mcp_server.py arguments...]
Option Explicit

Function Quote(text)
    Dim s, escaped, i, ch, bsCount
    s = CStr(text)
    escaped = ""
    bsCount = 0
    For i = 1 To Len(s)
        ch = Mid(s, i, 1)
        If ch = "\" Then
            bsCount = bsCount + 1
        ElseIf ch = Chr(34) Then
            escaped = escaped & String(bsCount * 2 + 1, "\") & Chr(34)
            bsCount = 0
        Else
            If bsCount > 0 Then
                escaped = escaped & String(bsCount, "\")
                bsCount = 0
            End If
            escaped = escaped & ch
        End If
    Next
    If bsCount > 0 Then
        escaped = escaped & String(bsCount * 2, "\")
    End If
    Quote = Chr(34) & escaped & Chr(34)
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
