// Older name for the Dropfarm After Effects submitter, kept so "Recent Script Files" still works.
// It now opens the Dropfarm panel as a floating window. Better: run install_ae.bat / install_ae.command
// once, restart After Effects and use Window > Dropfarm Submit (a dockable panel).
$.evalFile(File(File($.fileName).parent.fsName + "/Dropfarm.jsx"));
