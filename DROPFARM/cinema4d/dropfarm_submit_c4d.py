"""Dropfarm: submit the open Cinema 4D scene to the farm.

install_c4d.py adds this to Extensions > User Scripts as "Dropfarm Submit" (a small stub that runs
this file from Dropbox, so updates reach every machine). It reads the frame range, take and save
path from the scene, saves it, and opens the Dropfarm submitter in a console window with those
filled in: press Enter to accept each value, or type a new one.
"""
import os
import subprocess
import sys
import tempfile
import time

import c4d
from c4d import gui

try:
    DROPFARM  # set by the installed stub
except NameError:
    DROPFARM = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def frame_range(doc, rd):
    fps = doc.GetFps()
    seq = rd[c4d.RDATA_FRAMESEQUENCE]
    if seq == c4d.RDATA_FRAMESEQUENCE_CURRENTFRAME:
        f = doc.GetTime().GetFrame(fps)
        return f, f
    if seq == c4d.RDATA_FRAMESEQUENCE_ALLFRAMES:
        return doc.GetMinTime().GetFrame(fps), doc.GetMaxTime().GetFrame(fps)
    if seq == c4d.RDATA_FRAMESEQUENCE_PREVIEWRANGE:
        return doc.GetLoopMinTime().GetFrame(fps), doc.GetLoopMaxTime().GetFrame(fps)
    return rd[c4d.RDATA_FRAMEFROM].GetFrame(fps), rd[c4d.RDATA_FRAMETO].GetFrame(fps)


def main():
    doc = c4d.documents.GetActiveDocument()
    folder, name = doc.GetDocumentPath(), doc.GetDocumentName()
    if not folder:
        gui.MessageDialog("Save the scene inside Dropbox (or your farm's shared folder) first, then submit again.")
        return
    scene = os.path.join(folder, name)
    if doc.GetChanged():
        if not gui.QuestionDialog("The scene has unsaved changes. Save it and submit?"):
            return
        c4d.CallCommand(12098)   # File > Save Project, same as pressing Ctrl/Cmd+S
        if doc.GetChanged() and not c4d.documents.SaveDocument(doc, scene, c4d.SAVEDOCUMENTFLAGS_NONE,
                                                               c4d.FORMAT_C4DEXPORT):
            gui.MessageDialog("Couldn't save the scene.")
            return

    rd = doc.GetActiveRenderData()
    start, end = frame_range(doc, rd)
    step = max(1, int(rd[c4d.RDATA_FRAMESTEP] or 1))
    output = rd[c4d.RDATA_PATH] if rd[c4d.RDATA_SAVEIMAGE] else ""
    take = ""
    td = doc.GetTakeData()
    if td is not None:
        cur, main_take = td.GetCurrentTake(), td.GetMainTake()
        if cur is not None and main_take is not None and cur != main_take:
            take = cur.GetName()
    base = os.path.splitext(name)[0]
    if output:
        # The farm renders a snapshot of the scene, so resolve the scene-name token here.
        output = output.replace("$prj", base)
        if take:
            output = output.replace("$take", take)
    lines = {
        "scene": scene, "app": "cinema4d", "app_version": str(c4d.GetC4DVersion() // 1000),
        "target": take, "start": start, "end": end, "step": step, "output": output,
        "name": "%s - %s" % (base, take or "C4D"),
    }
    tmp = os.path.join(tempfile.gettempdir(), "dropfarm_submit_%d.txt" % int(time.time() * 1000))
    with open(tmp, "w", encoding="utf-8") as fh:
        for k, v in lines.items():
            fh.write("%s=%s\n" % (k, str(v).replace("\n", " ")))

    if os.name == "nt":
        bat = os.path.join(DROPFARM, "submit_scene.bat")
        subprocess.Popen(["cmd", "/c", bat, "--args-file", tmp], cwd=DROPFARM,
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
    else:
        def q(s):
            return "'" + s.replace("'", "'\\''") + "'"
        cmd = "cd %s && ./submit_scene.command --args-file %s" % (q(DROPFARM), q(tmp))
        cmd = cmd.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.Popen(["osascript", "-e", 'tell application "Terminal" to do script "%s"' % cmd,
                          "-e", 'tell application "Terminal" to activate'])


if __name__ == "__main__":
    main()
