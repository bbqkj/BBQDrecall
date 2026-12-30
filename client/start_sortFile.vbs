' sortFile windowless launcher (uses client\.venv\Scripts\pythonw.exe)
Option Explicit

Dim fso, sh, here, pyw, mainPy
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

here = fso.GetParentFolderName(WScript.ScriptFullName)
pyw    = fso.BuildPath(here, ".venv\Scripts\pythonw.exe")
mainPy = fso.BuildPath(here, "main.py")

If Not fso.FileExists(pyw) Then
    MsgBox "Virtual environment not found:" & vbCrLf & pyw & vbCrLf & vbCrLf & _
           "Create it first:" & vbCrLf & _
           "  cd /d " & here & vbCrLf & _
           "  python -m venv .venv" & vbCrLf & _
           "  .venv\Scripts\python.exe -m pip install -r " & fso.BuildPath(here, "requirements.txt"), _
           16, "sortFile"
    WScript.Quit 1
End If

sh.CurrentDirectory = here
sh.Run """" & pyw & """ """ & mainPy & """", 0, False
